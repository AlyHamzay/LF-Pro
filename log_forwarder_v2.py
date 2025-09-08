"""
Integrated Log Forwarder V2 (FINAL PACKED)
- Forwarder + tray; Viewer runs in a separate process (no Tk in worker threads)
- Live pattern editor (regex + max_join) via IPC
- Idle-flush for multiline blocks (prevents N-1 delay)
- Static files visible immediately and catch up after pause
- Pause flag colocated next to config.json; heartbeat syncs every row
- Blank/CR-only lines ignored; BOM/zero-width stripped before matching
- Auto-learn: ISO8601, RFC3164, LEEF (fallback month-name header too)
- Rotation "smart": considers BOTH filename date and file mtime
- Daily rotating internal log (keep 7 days)
- Single-instance mutex; EXE-aware Live launcher; proper folder/static "rotated" init
"""

import os, sys, re, json, time, glob, shutil, signal, ctypes, atexit, tempfile, threading, subprocess
from pathlib import Path
from datetime import datetime
from tempfile import NamedTemporaryFile

# --- Windows Event Log (pywin32)
import win32evtlogutil, win32evtlog

# --- Tray (no Tk used here)
import pystray
from PIL import Image, ImageDraw

# --- Logging (daily rotation)
import logging
from logging.handlers import TimedRotatingFileHandler

# ───────── Paths / files ─────────
BASE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
CONFIG_FILE = BASE / "config.json"
OFFSET_FILE = BASE / "offsets.json"
STATUS_FILE = BASE / "status.json"
PAUSE_FLAG  = CONFIG_FILE.parent / "pause.flag"  # keep tray + viewer in sync
IPC_DIR     = BASE / "ipc"
IPC_DIR.mkdir(exist_ok=True)

# ───────── Internal log ─────────
LOG_FILE = BASE / "forwarder.log"
logger = logging.getLogger("forwarder")
logger.setLevel(logging.INFO)
handler = TimedRotatingFileHandler(LOG_FILE, when="midnight", interval=1, backupCount=7, encoding="utf-8")
handler.suffix = "%Y-%m-%d"
formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(threadName)s %(message)s", "%Y-%m-%d %H:%M:%S")
handler.setFormatter(formatter)
logger.addHandler(handler)
logger.propagate = False

def flog(msg, level="info"):
    if level == "error":
        logger.error(msg)
    elif level == "warn":
        logger.warning(msg)
    else:
        logger.info(msg)
    # set VERBOSE=True to also print
    if VERBOSE:
        print(msg)

offsets = {}
patterns = {}       # per source_id: {"start_regex": str, "max_join": int}
PATTERN_STATE = {}  # per source: "Learning"|"Detected"|"Unable to Learn"|"Provided"
COUNTERS = {}       # per source: {"lines_session","bytes_session","lines_total","bytes_total","rotated"}
VERBOSE = False

# ───────── Single-instance mutex (EXE/py both) ─────────
try:
    import win32event, win32api, win32con
    _mutex = win32event.CreateMutex(None, False, "Global\\LogForwarderV2_Mutex")
    if win32api.GetLastError() == win32con.ERROR_ALREADY_EXISTS:
        sys.exit(0)
except Exception:
    pass

# ───────── Singleton lock (best effort file lock) ─────────
LOCK_PATH = Path(tempfile.gettempdir()) / "log_forwarder.lock"
try:
    import msvcrt
    lock = open(LOCK_PATH, "w")
    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    atexit.register(lambda: lock.close())
except Exception:
    pass

# ───────── Admin check (non-fatal dev mode) ─────────
try:
    ctypes.windll.shell32.IsUserAnAdmin()
except Exception:
    pass

# ───────── Status helpers ─────────
def read_status():
    try:
        return json.loads(STATUS_FILE.read_text("utf-8")) if STATUS_FILE.exists() else {}
    except Exception:
        return {}

def write_status(data):
    try:
        with NamedTemporaryFile("w", delete=False, dir=BASE, encoding="utf-8") as tmp:
            json.dump(data, tmp, indent=2)
            tmp_path = Path(tmp.name)
        for _ in range(5):
            try:
                shutil.move(tmp_path, STATUS_FILE); break
            except PermissionError:
                time.sleep(0.2)
    except Exception as e:
        flog(f"[STATUS_WRITE] {e}", "warn")

def set_state(value: str):
    data = read_status()
    data["_state"] = value
    write_status(data)

def push_status(src, *, path=None, line=None, extra=None):
    """Update status.json for a single source."""
    if line is not None:
        line = line.rstrip("\r\n")
    data = read_status()
    entry = data.get(src, {})
    if path:
        entry["file_name"] = os.path.basename(path)
        entry["directory"] = os.path.dirname(path)
    if line is not None:
        entry["last_sent_preview"] = line[:200]
        entry["last_sent_at"] = datetime.now().isoformat(timespec="seconds")
    # counters
    c = COUNTERS.get(src, {"lines_session":0,"bytes_session":0,"lines_total":0,"bytes_total":0,"rotated":"static"})
    entry["lines_sent_session"] = c["lines_session"]
    entry["bytes_sent_session"] = c["bytes_session"]
    entry["lines_sent_total"]   = c["lines_total"]
    entry["bytes_sent_total"]   = c["bytes_total"]
    entry["status"] = "paused" if PAUSE_FLAG.exists() else "running"
    entry["start_mode"] = entry.get("start_mode","start")
    entry["rotated"] = c.get("rotated","static")
    if extra:
        entry.update(extra)
    data[src] = entry
    if "_state" not in data:
        data["_state"] = "Paused" if PAUSE_FLAG.exists() else "Running"
    write_status(data)

# ───────── Emit to Event Viewer ─────────
def emit(src, msg):
    try:
        win32evtlogutil.ReportEvent(
            src, 1000, 0, win32evtlog.EVENTLOG_INFORMATION_TYPE, [msg.rstrip()]
        )
    except Exception as e:
        flog(f"[EVENT_ERROR] {e}", "warn")

# ───────── Pattern cache (live updates) ─────────
_COMPILED = {}  # src_id -> {"regex": str, "rx": compiled, "max_join": int}

def get_compiled_pattern(src_id: str):
    cfg = patterns.get(src_id) or {}
    regex = cfg.get("start_regex") or ""
    max_join = cfg.get("max_join", 200)
    try:
        max_join = int(max_join)
    except Exception:
        max_join = 200
    if max_join < 2:
        max_join = 2

    cur = _COMPILED.get(src_id)
    if not cur or cur.get("regex") != regex or cur.get("max_join") != max_join:
        if regex:
            try:
                rx = re.compile(regex)
            except re.error:
                rx = None
        else:
            rx = None
        cur = {"regex": regex, "rx": rx, "max_join": max_join}
        _COMPILED[src_id] = cur
    return cur

# ───────── Rotation helpers ─────────
def latest_mtime(folder, pattern):
    files = glob.glob(str(Path(folder) / pattern))
    return max(files, key=os.path.getmtime) if files else None

def latest_smart(folder, pattern, date_rx=None, date_fmt=None):
    """Choose latest considering BOTH name date (if parsed) and mtime."""
    files = glob.glob(str(Path(folder) / pattern))
    if not files:
        return None
    parsed = []
    rx = None
    if date_rx and date_fmt:
        try:
            rx = re.compile(date_rx)
        except re.error:
            rx = None
    for f in files:
        name_score = None
        if rx:
            m = rx.match(os.path.basename(f))
            if m and m.groups():
                ds = m.group(1)
                try:
                    dt = datetime.strptime(ds, date_fmt)
                    name_score = dt.timestamp()
                except Exception:
                    name_score = None
        mtime_score = os.path.getmtime(f)
        combined = max(mtime_score, name_score) if name_score else mtime_score
        parsed.append((combined, mtime_score, f))
    parsed.sort()
    return parsed[-1][2]  # best candidate

# ───────── Auto-learn start patterns ─────────
def detect_multiline_pattern(sample_path, max_probe_lines=120):
    try:
        with open(sample_path, "r", encoding="utf-8", errors="ignore") as f:
            lines = []
            for _ in range(max_probe_lines):
                s = f.readline()
                if not s:
                    break
                s = s.rstrip("\r\n")
                if s:
                    lines.append(s)
    except Exception:
        return None
    if len(lines) < 5:
        return None

    candidates = [
        (r'^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[,\.]\d+)?(?:Z|[+-]\d{2}:\d{2})?', "ISO8601"),
        (r'^[A-Z][a-z]{3}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}\s', "SYSLOG"),
        (r'^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:[,\.]\d+)?\]', "BRACKETED_TS"),
        (r'^LEEF:\d+(?:\.\d+)?\|', "LEEF"),
        (r'^\[(TRACE|DEBUG|INFO|WARN|ERROR|FATAL)\]\s', "LEVEL_BRACKET"),
    ]

    best = None; best_score = -1; total = len(lines)
    for pat, _ in candidates:
        try:
            rx = re.compile(pat)
        except re.error:
            continue
        matches = [i for i, s in enumerate(lines) if rx.match(s)]
        m = len(matches)
        if m < 3:
            continue
        non_every = (m/total) < 0.7
        has_body = any((idx+1<total) and (not rx.match(lines[idx+1])) for idx in matches)
        gaps = [b-a for a,b in zip(matches, matches[1:])]
        score = m + (2 if non_every else 0) + (2 if has_body else 0) + min(len(set(gaps)),3)
        if score > best_score:
            best_score, best = score, (pat, matches[0])
        if score >= 10:
            break

    if not best:
        return None
    pat, _ = best
    return {"start_regex": pat, "max_join": 200}

# ───────── IPC watcher (pattern updates) ─────────
def request_update_pattern(source_id, pattern_id, regex, max_join=None):
    try:
        IPC_DIR.mkdir(exist_ok=True)
        req = {"action":"update_pattern","source_id":source_id,"pattern_id":pattern_id,"regex":regex,"max_join":max_join}
        path = IPC_DIR / f"update_pattern_{source_id}.json"
        path.write_text(json.dumps(req, indent=2), encoding="utf-8")
        return True
    except Exception:
        return False

def watch_ipc():
    while True:
        try:
            for p in IPC_DIR.glob("update_pattern_*.json"):
                data = json.loads(p.read_text("utf-8"))
                src = data.get("source_id")
                regex = data.get("regex")
                if src is not None and regex is not None:
                    patterns[src] = patterns.get(src, {})
                    patterns[src]["start_regex"] = regex
                    if "max_join" in data and data["max_join"] is not None:
                        try:
                            patterns[src]["max_join"] = max(2, int(data["max_join"]))
                        except Exception:
                            patterns[src]["max_join"] = patterns[src].get("max_join", 200)
                    else:
                        patterns[src]["max_join"] = patterns[src].get("max_join", 200)
                    _COMPILED.pop(src, None)  # recompile on demand
                    PATTERN_STATE[src] = "Provided"
                    push_status(src, extra={"pattern": {
                        "state":"provided",
                        "id": data.get("pattern_id",""),
                        "regex": patterns[src].get("start_regex",""),
                        "max_join": patterns[src].get("max_join",200)
                    }})
                p.unlink(missing_ok=True)
        except Exception:
            pass
        time.sleep(0.8)

# ───────── Emit / Learn / Tail ─────────
def load_offsets():
    try:
        return json.loads(OFFSET_FILE.read_text("utf-8"))
    except Exception:
        return {}
def save_offsets():
    OFFSET_FILE.write_text(json.dumps(offsets, indent=2), "utf-8")

def emit_block(src, block, path_for_status, from_start):
    emit(src, block)
    COUNTERS[src]["lines_session"] += 1
    COUNTERS[src]["lines_total"]  += 1
    enc = block.encode("utf-8","ignore")
    COUNTERS[src]["bytes_session"] += len(enc)
    COUNTERS[src]["bytes_total"]  += len(enc)
    cp = get_compiled_pattern(src)
    push_status(src, path=path_for_status, line=block, extra={
        "pattern": {"state": "provided" if cp.get("rx") else PATTERN_STATE.get(src,"none"),
                    "id": f"PAT_{src}",
                    "regex": patterns.get(src,{}).get("start_regex",""),
                    "max_join": cp.get("max_join",200)},
        "start_mode": "start" if from_start else "end"
    })
    try:
        flog(f"[{src}] Sent block of {len(block.splitlines())} line(s) from {os.path.basename(path_for_status)}")
    except Exception:
        flog(f"[{src}] Sent block (lines=?), status updated")

# BOM/ZW chars stripper and month-fallback header
def strip_bom_zw(s: str) -> str:
    if s and s[0] == "\ufeff":
        s = s[1:]
    return s.lstrip("\u200b\u200c\u200d")

MONTH_HEADER = re.compile(r'^(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}\s')

def tail_rotating(folder, pattern_glob, src, from_start=False, multiline=None, rotate_cfg=None):
    buffer = []
    last_append = 0.0
    IDLE_FLUSH_SEC = 0.6
    current, fp = None, None

    def flush(path_for_status):
        nonlocal buffer
        if not buffer: return
        block = "\n".join(buffer); buffer = []
        emit_block(src, block, path_for_status, from_start)

    while True:
        if PAUSE_FLAG.exists():
            if buffer and (time.time() - last_append) >= IDLE_FLUSH_SEC:
                flush(current if current else folder)
            time.sleep(0.5); continue
        try:
            nf = None
            if rotate_cfg and rotate_cfg.get("rotate_strategy") == "smart":
                nf = latest_smart(folder, pattern_glob, rotate_cfg.get("filename_date_regex"), rotate_cfg.get("filename_date_fmt"))
            if not nf:
                nf = latest_mtime(folder, pattern_glob)
            if nf != current:
                if fp:
                    offsets[current] = fp.tell(); save_offsets()
                    flush(current)
                    fp.close()
                    COUNTERS[src]["rotated"] = COUNTERS[src].get("rotated",0) + 1
                current = nf
                if not current:
                    time.sleep(0.5); continue
                fp = open(current, "r", encoding="utf-8", errors="ignore")
                if current in offsets:
                    fp.seek(offsets[current])
                else:
                    if from_start:
                        fp.seek(0); offsets[current] = 0; save_offsets()
                    else:
                        fp.seek(0, os.SEEK_END); offsets[current] = fp.tell(); save_offsets()
                push_status(src, path=current)  # visible immediately
                flog(f"[{src}] Now following {os.path.basename(current)} (rotated={COUNTERS.get(src,{}).get('rotated',0)})")

            line = fp.readline()
            if not line:
                if buffer and (time.time() - last_append) >= IDLE_FLUSH_SEC:
                    flush(current)
                time.sleep(0.2); continue

            s = strip_bom_zw(line.rstrip("\r\n"))
            if not s:
                continue
            offsets[current] = fp.tell(); save_offsets()

            comp = get_compiled_pattern(src)
            rx = comp.get("rx")
            mj = comp.get("max_join", 200)
            if rx is None:
                emit_block(src, s, current, from_start)
            else:
                if not buffer:
                    buffer.append(s); last_append = time.time()
                else:
                    if rx.match(s) or MONTH_HEADER.match(s):
                        flush(current)
                        buffer.append(s); last_append = time.time()
                    else:
                        buffer.append(s); last_append = time.time()
                if len(buffer) >= mj:
                    flush(current)

        except Exception as e:
            flog(f"[{src}] {e}", "warn")
            time.sleep(0.8)

def tail_static(path, src, from_start=False, multiline=None):
    if not Path(path).exists():
        flog(f"[{src}] File not found: {path}", "warn")
        return
    fp = open(path, "r", encoding="utf-8", errors="ignore")

    if path in offsets:
        fp.seek(offsets[path])
    else:
        if from_start:
            fp.seek(0); offsets[path] = 0; save_offsets()
        else:
            fp.seek(os.path.getsize(path)); offsets[path] = fp.tell(); save_offsets()

    cp0 = get_compiled_pattern(src)
    push_status(src, path=path, extra={
        "pattern": {"state": PATTERN_STATE.get(src,"none"), "id": f"PAT_{src}",
                    "regex": patterns.get(src,{}).get("start_regex",""),
                    "max_join": cp0.get("max_join",200)},
        "start_mode": "start" if from_start else "end"
    })

    buffer = []
    last_append = 0.0
    IDLE_FLUSH_SEC = 0.6

    while True:
        if PAUSE_FLAG.exists():
            if buffer and (time.time() - last_append) >= IDLE_FLUSH_SEC:
                block = "\n".join(buffer); buffer = []
                emit_block(src, block, path, from_start)
            time.sleep(0.5); continue

        line = fp.readline()
        if not line:
            if buffer and (time.time() - last_append) >= IDLE_FLUSH_SEC:
                block = "\n".join(buffer); buffer = []
                emit_block(src, block, path, from_start)
            time.sleep(0.2); continue

        s = strip_bom_zw(line.rstrip("\r\n"))
        if not s:
            continue
        offsets[path] = fp.tell(); save_offsets()

        comp = get_compiled_pattern(src)
        rx = comp.get("rx")
        mj = comp.get("max_join", 200)
        if rx is None:
            emit_block(src, s, path, from_start)
        else:
            if not buffer:
                buffer.append(s); last_append = time.time()
            else:
                if rx.match(s) or MONTH_HEADER.match(s):
                    block = "\n".join(buffer); buffer = []
                    emit_block(src, block, path, from_start)
                    buffer = [s]; last_append = time.time()
                else:
                    buffer.append(s); last_append = time.time()
            if len(buffer) >= mj:
                block = "\n".join(buffer); buffer = []
                emit_block(src, block, path, from_start)

# ───────── Auto-run Configuration UI if missing ─────────
def run_configuration_ui():
    try:
        import tkinter as _tk
        from tkinter import messagebox as _mb
    except Exception:
        return False
    cfg_mod = None
    try:
        import configuration_v2 as _cfg
        _cfg.CONFIG_FILE = str(CONFIG_FILE)
        cfg_mod = _cfg
    except Exception:
        try:
            import configuration as _cfg
            _cfg.CONFIG_FILE = str(CONFIG_FILE)
            cfg_mod = _cfg
        except Exception:
            cfg_mod = None
    if not cfg_mod:
        try: _mb.showerror("Config UI not found", "Neither configuration_v2.py nor configuration.py is available.")
        except Exception: pass
        return False
    try:
        root = _tk.Tk()
        app = cfg_mod.LogForwarderConfig(root)
        root.mainloop()
    except Exception as e:
        try: _mb.showerror("Config error", f"Failed to launch configuration UI:\n{e}")
        except Exception: pass
        return False
    return CONFIG_FILE.exists() and CONFIG_FILE.stat().st_size > 0

def ensure_config():
    if not CONFIG_FILE.exists() or CONFIG_FILE.stat().st_size == 0:
        ok = run_configuration_ui()
        if not ok:
            sys.exit("Config missing and configuration UI could not complete.")

# ───────── Heartbeat: keep all rows' Status in sync ─────────
def heartbeat_status_loop():
    while True:
        try:
            data = read_status() or {}
            current = "paused" if PAUSE_FLAG.exists() else "running"
            changed = False
            for k, v in list(data.items()):
                if k == "_state" or not isinstance(v, dict):
                    continue
                if v.get("status") != current:
                    v["status"] = current
                    changed = True
            desired = "Paused" if PAUSE_FLAG.exists() else "Running"
            if data.get("_state") != desired:
                data["_state"] = desired
                changed = True
            if changed:
                write_status(data)
        except Exception:
            pass
        time.sleep(1)

# ───────── Tray icon ─────────
def gen_icon(color):
    img = Image.new("RGBA", (32, 32), (0,0,0,0))
    d = ImageDraw.Draw(img)
    d.ellipse((4,4,28,28), fill=color, outline=(0,0,0,120))
    return img

ICON_GREEN = gen_icon((0,180,0,255))
ICON_RED   = gen_icon((200,0,0,255))

tray_state = {"paused": PAUSE_FLAG.exists(), "icon": None}

def toggle_pause(icon, item):
    tray_state["paused"] = not tray_state["paused"]
    if tray_state["paused"]:
        PAUSE_FLAG.touch()
        icon.icon = ICON_RED
        flog("Paused via tray")
    else:
        try: PAUSE_FLAG.unlink()
        except FileNotFoundError: 
            pass
        icon.icon = ICON_GREEN
        flog("Resumed via tray")
    try:
        data = read_status() or {}
        current = "paused" if PAUSE_FLAG.exists() else "running"
        for k, v in list(data.items()):
            if k == "_state" or not isinstance(v, dict): continue
            v["status"] = current
        data["_state"] = "Paused" if PAUSE_FLAG.exists() else "Running"
        write_status(data)
    except Exception:
        pass

def show_live(icon=None, item=None):
    try:
        if getattr(sys, "frozen", False):
            subprocess.Popen([sys.executable, "--live"], close_fds=True)
        else:
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--live"], close_fds=True)
    except Exception as e:
        flog(f"Failed to launch viewer: {e}", "warn")

def quit_app(icon, item):
    icon.stop()
    set_state("Stopped")
    flog("Forwarder quitting from tray", "warn")
    os._exit(0)

def run_tray():
    menu = pystray.Menu(
        pystray.MenuItem(lambda item: "Resume" if tray_state["paused"] else "Pause", toggle_pause),
        pystray.MenuItem("Live", show_live),
        pystray.MenuItem("Exit", quit_app)
    )
    icon = pystray.Icon("Log Forwarder", ICON_RED if tray_state["paused"] else ICON_GREEN, "Log Forwarder", menu)
    tray_state["icon"] = icon
    icon.run()

# ───────── Standalone viewer entrypoint (isolated Tk process) ─────────
def run_live_viewer_process():
    import tkinter as tk
    from tkinter import ttk, messagebox

    class LiveViewer(tk.Tk):
        def __init__(self, status_path):
            super().__init__()
            self.title("Rewterz Log-Forwarder – Live")
            self.geometry("1100x420")
            self.status_path = status_path
            cols = ("file_name","directory","mode","last_sent","total","status","rotated","pattern")
            self.tree = ttk.Treeview(self, columns=cols, show="headings", height=14)
            for c, w in [
                ("file_name",160),("directory",220),("mode",70),
                ("last_sent",120),("total",120),("status",80),
                ("rotated",80),("pattern",130)
            ]:
                self.tree.heading(c, text=c.replace("_"," ").title())
                self.tree.column(c, width=w, stretch=False)
            self.tree.pack(fill="both", expand=True, padx=10, pady=10)
            self.row_cache = {}
            self.tree.bind("<Double-1>", self.on_double_click)
            self.after(1000, self.refresh)

        def refresh(self):
            try:
                data = json.loads(Path(self.status_path).read_text("utf-8"))
            except Exception:
                data = {}
            for i in self.tree.get_children():
                self.tree.delete(i)
            self.row_cache.clear()
            for src_id, s in data.items():
                if src_id == "_state" or not isinstance(s, dict):
                    continue
                file_name = s.get("file_name","")
                directory = s.get("directory","")
                mode = s.get("start_mode","")
                last_sent = "(details :x)"
                total = s.get("lines_sent_total", s.get("total_logs_sent", 0))
                st = s.get("status","running")
                rotated = s.get("rotated","static")
                pattern = "(details :xx)"
                self.row_cache[src_id] = s
                self.tree.insert("", "end", iid=src_id, values=(
                    file_name, directory, mode, last_sent, total, st, rotated, pattern
                ))
            self.after(1000, self.refresh)

        def on_double_click(self, event):
            item = self.tree.identify_row(event.y)
            if not item: return
            col = self.tree.identify_column(event.x)
            col_index = int(col.replace("#","")) - 1
            s = self.row_cache.get(item, {})
            if col_index == 3:
                self.open_last_sent_modal(s)
            elif col_index == 7:
                self.open_pattern_modal(item, s)

        def open_last_sent_modal(self, s):
            w = tk.Toplevel(self)
            w.title("Last sent (details :x)")
            w.geometry("720x300")
            txt = tk.Text(w, wrap="none")
            txt.pack(fill="both", expand=True)
            txt.insert("1.0", s.get("last_sent_preview",""))

        def open_pattern_modal(self, src_id, s):
            w = tk.Toplevel(self)
            w.title("Pattern (details :xx)")
            w.geometry("800x360")
            frm = ttk.Frame(w); frm.pack(fill="both", expand=True, padx=10, pady=10)

            pat = s.get("pattern", {})
            state = pat.get("state","none")
            regex = pat.get("regex","")
            pat_id = pat.get("id","")
            max_join = str(pat.get("max_join", 200))

            ttk.Label(frm, text=f"Source: {src_id}").grid(row=0, column=0, sticky="w")
            ttk.Label(frm, text=f"State: {state}").grid(row=0, column=1, sticky="w", padx=10)
            ttk.Label(frm, text=f"Pattern ID: {pat_id}").grid(row=0, column=2, sticky="w", padx=10)

            ttk.Label(frm, text="Multiline start regex (editable):").grid(row=1, column=0, columnspan=3, sticky="w", pady=(10,2))
            txt = tk.Text(frm, height=10)
            txt.grid(row=2, column=0, columnspan=3, sticky="nsew")
            frm.grid_rowconfigure(2, weight=1)
            frm.grid_columnconfigure(2, weight=1)
            txt.insert("1.0", regex)

            ttk.Label(frm, text="Max lines to join:").grid(row=3, column=0, sticky="w", pady=(8,2))
            mj_var = tk.StringVar(value=max_join)
            mj_ent = ttk.Entry(frm, textvariable=mj_var, width=10)
            mj_ent.grid(row=3, column=1, sticky="w")

            btns = ttk.Frame(frm); btns.grid(row=4, column=0, columnspan=3, sticky="e", pady=(8,0))
            def save():
                new_regex = txt.get("1.0","end-1c")
                try:
                    mj = int(mj_var.get())
                except Exception:
                    mj = 200
                ok = request_update_pattern(src_id, pat_id or f"PAT_{src_id}", new_regex, max_join=mj)
                if ok:
                    messagebox.showinfo("Saved","Pattern update requested. Will apply live if valid.")
                    w.destroy()
                else:
                    messagebox.showerror("Error","Failed to write update request.")
            ttk.Button(btns, text="Save", command=save).pack(side="right", padx=6)
            ttk.Button(btns, text="Cancel", command=w.destroy).pack(side="right")

    app = LiveViewer(STATUS_FILE)
    app.mainloop()

# ───────── Main / startup ─────────
if len(sys.argv) > 1 and sys.argv[1] == "--live":
    run_live_viewer_process()
    sys.exit(0)

def ping_loop():
    while True:
        set_state("Paused" if PAUSE_FLAG.exists() else "Running")
        time.sleep(1)

def shutdown_handler(sig, frame):
    try:
        set_state("Stopped")
        flog("Forwarder shutting down", "warn")
        print("\n▶ Forwarder stopped. status.json updated.")
    finally:
        os._exit(0)

signal.signal(signal.SIGINT,  shutdown_handler)
signal.signal(signal.SIGTERM, shutdown_handler)

def ensure_counters_init(rtype, src):
    if src not in COUNTERS:
        if rtype == "folder":
            COUNTERS[src] = {"lines_session":0,"bytes_session":0,"lines_total":0,"bytes_total":0,"rotated":0}
        else:
            COUNTERS[src] = {"lines_session":0,"bytes_session":0,"lines_total":0,"bytes_total":0,"rotated":"static"}

def main():
    ensure_config()
    CONFIG_RAW = json.loads(CONFIG_FILE.read_text("utf-8"))
    INPUTS = CONFIG_RAW if isinstance(CONFIG_RAW, list) else CONFIG_RAW.get("inputs", [])
    if not INPUTS:
        ok = run_configuration_ui()
        if not ok:
            sys.exit("Config has no inputs. Exiting.")
        CONFIG_RAW = json.loads(CONFIG_FILE.read_text("utf-8"))
        INPUTS = CONFIG_RAW if isinstance(CONFIG_RAW, list) else CONFIG_RAW.get("inputs", [])
        if not INPUTS:
            sys.exit("Config still has no inputs. Exiting.")

    offsets.update(load_offsets())

    for r in INPUTS:
        try:
            win32evtlogutil.AddSourceToRegistry(r["source"], "Application")
        except Exception:
            pass

    threads = []
    for r in INPUTS:
        rtype      = (r.get("type","") or "").lower()
        from_start = bool(r.get("from_start", False))
        multiline  = r.get("multiline")
        src        = r["source"]

        rotate_cfg = None
        if rtype == "folder":
            rotate_cfg = {
                "rotate_strategy": r.get("rotate_strategy", None),  # "smart"
                "filename_date_regex": r.get("filename_date_regex", None),
                "filename_date_fmt": r.get("filename_date_fmt", None),
            }

        if not multiline:
            PATTERN_STATE[src] = "Learning"
            push_status(src, extra={"pattern":{"state":"learning","id":f"PAT_{src}","regex":""},
                                    "start_mode": "start" if from_start else "end"})
            sample = None
            if rtype == "folder":
                sample = latest_mtime(r["path"], r.get("pattern",""))
            else:
                if Path(r["path"]).exists():
                    sample = r["path"]
            if sample:
                ml = detect_multiline_pattern(sample)
                if ml:
                    multiline = ml
                    patterns[src] = ml
                    PATTERN_STATE[src] = "Detected"
                    push_status(src, path=sample, extra={"pattern":{"state":"learned","id":f"PAT_{src}","regex": ml.get('start_regex','')}})
                else:
                    PATTERN_STATE[src] = "Unable to Learn"
                    push_status(src, path=sample, extra={"pattern":{"state":"none","id":f"PAT_{src}","regex": ""}})
        else:
            patterns[src] = multiline
            PATTERN_STATE[src] = "Provided"
            push_status(src, extra={"pattern":{"state":"provided","id":f"PAT_{src}","regex": multiline.get('start_regex','')}})

        # Init counters BEFORE first status push to avoid "static" for folders
        ensure_counters_init(rtype, src)

        if rtype == "folder":
            t = threading.Thread(
                target=tail_rotating,
                args=(r["path"], r.get("pattern",""), src, from_start, multiline, rotate_cfg),
                daemon=True
            )
        else:
            t = threading.Thread(
                target=tail_static,
                args=(r["path"], src, from_start, multiline),
                daemon=True
            )

        push_status(src, extra={"start_mode": "start" if from_start else "end"})
        t.start(); threads.append(t)

    flog(f"Started {len(threads)} watchers: " + ", ".join([r['source'] for r in INPUTS]))
    print(f"▶ Forwarder running with {len(threads)} watchers.")

    set_state("Running")
    threading.Thread(target=ping_loop, daemon=True).start()
    threading.Thread(target=heartbeat_status_loop, daemon=True).start()
    threading.Thread(target=watch_ipc, daemon=True).start()
    threading.Thread(target=run_tray, daemon=True).start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        shutdown_handler(None, None)

if __name__ == "__main__":
    main()
