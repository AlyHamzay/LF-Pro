# configuration_v2.py
# Rewterz Log Forwarder – Config UI (final)
# - Centered, true modals
# - Pattern Library (scrollable), Detect/Test on sample
# - Editable glob + start-regex + max_join BEFORE first run (prevents truncation)
# - Folder picker shows files, auto-suggests glob/regex, then lets you edit
# - Saves "multiline" block into config.json so forwarder uses it immediately

import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import json, os, re
from pathlib import Path

CONFIG_FILE = "config.json"   # will be overridden by forwarder if imported there

# ───────────────────────── UI helpers ─────────────────────────
def center_window(win, parent=None, w=None, h=None):
    win.update_idletasks()
    if w and h:
        win.geometry(f"{w}x{h}")
    sw = win.winfo_screenwidth(); sh = win.winfo_screenheight()
    ww = win.winfo_reqwidth();    hh = win.winfo_reqheight()
    if w: ww = w
    if h: hh = h
    x = (sw // 2) - (ww // 2)
    y = (sh // 2) - (hh // 2)
    win.geometry(f"{ww}x{hh}+{x}+{y}")
    if parent:
        win.transient(parent)
    win.grab_set()
    win.focus_force()

# ───────────────────────── Suggestors ─────────────────────────
def suggest_glob_from_filename(name: str) -> str:
    # Replace ISO-ish dates & long digit runs with *
    s = re.sub(r"\d{4}[-_]?(\d{2})[-_]?(\d{2})", "*", name)   # 2025-09-07 or 20250907
    s = re.sub(r"\d{6,}", "*", s)  # any long numeric tail
    return s

def suggest_regex_from_filename(name: str) -> str:
    if not name:
        return ""
    esc = re.escape(name)
    # 2025-09-07 or 20250907 → generalized
    esc = re.sub(r"202\d\\-?\\d{2}\\-?\\d{2}", r"\\d{4}-?\\d{2}-?\\d{2}", esc)
    esc = re.sub(r"\\d{8}", r"\\d{8}", esc)
    # rotation suffix like .1, .2 → optional
    esc = re.sub(r"\\\.\\d+", r"(?:\\.\\d+)?", esc)
    return f"^{esc}$"

# ───────────────────────── Pattern inference ─────────────────────────
RFC3164_MONTHS = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"

def infer_pattern(sample: str):
    s = (sample or "").lstrip("\ufeff").lstrip("\u200b\u200c\u200d")
    s = s.splitlines()[0] if "\n" in s else s

    # Known headers (ordered)
    if re.match(r"^[A-Z]{2}\s+\d+\s+\d+\s+\d{2}:\d{2}:\d{2}\.\d{3}\s", s):
        return {"name":"PMX-Universal", "start_regex": r"^[A-Z]{2}\s+\d+\s+\d+\s+\d{2}:\d{2}:\d{2}\.\d{3}\s", "max_join": 5000}
    if re.match(r"^LEEF:\d+(?:\.\d+)?\|", s):
        return {"name":"LEEF", "start_regex": r"^LEEF:\d+(?:\.\d+)?\|", "max_join": 5000}
    if re.match(r"^CEF:\d+\|", s):
        return {"name":"CEF", "start_regex": r"^CEF:\d+\|", "max_join": 5000}
    if re.match(rf"^{RFC3164_MONTHS}\s+\d{{1,2}}\s+\d{{2}}:\d{{2}}:\d{{2}}\s", s):
        return {"name":"RFC3164", "start_regex": rf"^{RFC3164_MONTHS}\s+\d{{1,2}}\s+\d{{2}}:\d{{2}}:\d{{2}}\s+\S+\s+\S+(?:\[\d+\])?:\s", "max_join": 5000}
    if re.match(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}\s+\|\s+[A-Z]+\s+\|\s+[^|]+\s+\|", s):
        return {"name":"ISO8601+pipes", "start_regex": r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[,\.]\d+)?\s+\|\s+[A-Z]+\s+\|\s+[^|]+\s+\|", "max_join": 5000}
    if re.match(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}", s):
        return {"name":"ISO8601", "start_regex": r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}", "max_join": 2000}
    return None

PATTERN_PRESETS = [
    {"name":"PMX-Universal",   "start_regex": r"^[A-Z]{2}\s+\d+\s+\d+\s+\d{2}:\d{2}:\d{2}\.\d{3}\s",   "max_join": 5000},
    {"name":"LEEF", "start_regex": r"^LEEF:\d+(?:\.\d+)?\|", "max_join": 5000},
    {"name":"CEF",  "start_regex": r"^CEF:\d+\|",             "max_join": 5000},
    {"name":"RFC3164", "start_regex": rf"^{RFC3164_MONTHS}\s+\d{{1,2}}\s+\d{{2}}:\d{{2}}:\d{{2}}\s+\S+\s+\S+(?:\[\d+\])?:\s", "max_join": 5000},
    {"name":"ISO8601+pipes", "start_regex": r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[,\.]\d+)?\s+\|\s+[A-Z]+\s+\|\s+[^|]+\s+\|", "max_join": 5000},
    {"name":"ISO8601", "start_regex": r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}", "max_join": 2000},
]

# ───────────────────────── Pattern Library ─────────────────────────
class PatternLibrary(tk.Toplevel):
    def __init__(self, parent, current_regex="", current_mj="5000"):
        super().__init__(parent)
        self.title("Pattern Library")
        self.resizable(True, True)
        self.result = None
        self._data = [dict(x) for x in PATTERN_PRESETS]

        frm = tk.Frame(self); frm.pack(fill="both", expand=True, padx=10, pady=10)

        listfrm = tk.Frame(frm); listfrm.grid(row=0, column=0, sticky="nsew")
        self.tree = ttk.Treeview(listfrm, columns=("name","regex","mj"), show="headings", height=10)
        self.tree.heading("name", text="Name");  self.tree.column("name", width=140, anchor="w")
        self.tree.heading("regex", text="Start regex"); self.tree.column("regex", width=460, anchor="w")
        self.tree.heading("mj", text="Max join"); self.tree.column("mj", width=80, anchor="center")
        vsb = ttk.Scrollbar(listfrm, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscroll=vsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew"); vsb.grid(row=0, column=1, sticky="ns")
        listfrm.grid_rowconfigure(0, weight=1); listfrm.grid_columnconfigure(0, weight=1)

        for p in self._data:
            self.tree.insert("", "end", values=(p["name"], p["start_regex"], p["max_join"]))

        ed = tk.LabelFrame(frm, text="Edit / Add"); ed.grid(row=1, column=0, sticky="nsew", pady=(10,0))
        tk.Label(ed, text="Name").grid(row=0, column=0, sticky="w")
        self.nm = tk.Entry(ed, width=24); self.nm.grid(row=0, column=1, sticky="w", padx=6)
        tk.Label(ed, text="Start regex").grid(row=1, column=0, sticky="w")
        self.rx = tk.Entry(ed, width=72); self.rx.grid(row=1, column=1, sticky="we", padx=6)
        tk.Label(ed, text="Max join").grid(row=2, column=0, sticky="w")
        self.mj = tk.Entry(ed, width=12); self.mj.grid(row=2, column=1, sticky="w", padx=6)
        ed.grid_columnconfigure(1, weight=1)

        btns = tk.Frame(frm); btns.grid(row=2, column=0, sticky="e", pady=(10,0))
        tk.Button(btns, text="Select", command=self._select).pack(side="right", padx=6)
        tk.Button(btns, text="Test/Detect…", command=self._test_detect).pack(side="right", padx=6)
        tk.Button(btns, text="Add/Update", command=self._add_update).pack(side="left", padx=6)
        tk.Button(btns, text="Close", command=self.destroy).pack(side="left", padx=6)

        self.tree.bind("<<TreeviewSelect>>", self._on_pick)
        if current_regex:
            self.rx.insert(0, current_regex)
        if current_mj:
            self.mj.insert(0, str(current_mj))

        center_window(self, parent, 900, 560)

    def _on_pick(self, _evt):
        item = self.tree.selection()
        if not item: return
        vals = self.tree.item(item[0])["values"]
        self.nm.delete(0, "end"); self.nm.insert(0, vals[0])
        self.rx.delete(0, "end"); self.rx.insert(0, vals[1])
        self.mj.delete(0, "end"); self.mj.insert(0, vals[2])

    def _add_update(self):
        name = self.nm.get().strip() or "Custom"
        regex = self.rx.get().strip()
        try: mj = int(self.mj.get().strip() or "5000")
        except: mj = 5000
        if not regex:
            messagebox.showerror("Error","Start regex cannot be empty."); return
        for i, p in enumerate(self._data):
            if p["name"] == name:
                self._data[i] = {"name":name,"start_regex":regex,"max_join":mj}
                break
        else:
            self._data.append({"name":name,"start_regex":regex,"max_join":mj})
        for i in self.tree.get_children(): self.tree.delete(i)
        for p in self._data:
            self.tree.insert("", "end", values=(p["name"], p["start_regex"], p["max_join"]))

    def _test_detect(self):
        tw = tk.Toplevel(self); tw.title("Test / Detect pattern")
        tk.Label(tw, text="Paste ONE event header line (or full record; first line will be used):").pack(pady=6, padx=10)
        txt = tk.Text(tw, height=8, wrap="word"); txt.pack(fill="both", expand=True, padx=10)
        info = tk.Label(tw, text="", fg="green"); info.pack(pady=4)
        def do_detect():
            res = infer_pattern(txt.get("1.0","end-1c"))
            if res:
                self.nm.delete(0,"end"); self.nm.insert(0, res["name"])
                self.rx.delete(0,"end"); self.rx.insert(0, res["start_regex"])
                self.mj.delete(0,"end"); self.mj.insert(0, str(res["max_join"]))
                info.config(text=f"Detected: {res['name']} ✓", fg="green")
            else:
                info.config(text="Could not detect pattern from sample.", fg="red")
        def do_test():
            _rx = self.rx.get().strip()
            sample = txt.get("1.0","end-1c").splitlines()[0].lstrip("\ufeff").lstrip("\u200b\u200c\u200d")
            try:
                ok = bool(re.compile(_rx).match(sample))
            except re.error as e:
                info.config(text=f"Invalid regex: {e}", fg="red"); return
            info.config(text=("Matches ✓" if ok else "Does NOT match ✗"), fg=("green" if ok else "red"))
        bb = tk.Frame(tw); bb.pack(pady=6)
        tk.Button(bb, text="Detect", command=do_detect).pack(side="left", padx=6)
        tk.Button(bb, text="Test current regex", command=do_test).pack(side="left", padx=6)
        tk.Button(bb, text="Close", command=tw.destroy).pack(side="left", padx=6)
        center_window(tw, self, 860, 380)

    def _select(self):
        name = self.nm.get().strip() or "Custom"
        regex = self.rx.get().strip()
        try: mj = int(self.mj.get().strip() or "5000")
        except: mj = 5000
        if not regex:
            messagebox.showerror("Error","Start regex cannot be empty."); return
        self.result = {"name":name, "start_regex":regex, "max_join":mj}
        self.destroy()

# ───────────────────────── Simple prompts ─────────────────────────
def simple_input(parent, prompt):
    w = tk.Toplevel(parent); w.title("Input Required")
    tk.Label(w, text=prompt, wraplength=420).pack(pady=10, padx=10)
    var = tk.StringVar(); e = tk.Entry(w, textvariable=var, width=60); e.pack(pady=6, padx=10)
    out = []
    def ok(): out.append(var.get()); w.destroy()
    tk.Button(w, text="OK", command=ok).pack(pady=8)
    center_window(w, parent, 520, 160)
    e.focus_set()
    w.wait_window()
    return out[0] if out else None

def simple_input_bool(parent, prompt):
    w = tk.Toplevel(parent); w.title("Confirm")
    tk.Label(w, text=prompt, wraplength=420).pack(pady=14, padx=10)
    out = []
    def choose(val): out.append(val); w.destroy()
    b = tk.Frame(w); b.pack(pady=8)
    tk.Button(b, text="Yes", width=12, command=lambda: choose(True)).pack(side="left", padx=6)
    tk.Button(b, text="No",  width=12, command=lambda: choose(False)).pack(side="left", padx=6)
    center_window(w, parent, 420, 160)
    w.wait_window()
    return out[0] if out else None

# ───────────────────────── Pattern Editor ─────────────────────────
def edit_pattern_modal(parent, filename, glob_default, regex_default):
    w = tk.Toplevel(parent)
    w.title(f"Pattern for: {filename}")
    w.resizable(True, True)

    tk.Label(w, text="Pick from the pattern library, detect from a sample, or edit manually.").pack(pady=(10,6), padx=10)
    frm = tk.Frame(w); frm.pack(fill="both", expand=True, padx=10, pady=10)

    tk.Label(frm, text="Glob pattern (* wildcards):").grid(row=0, column=0, sticky="w")
    glob_var = tk.StringVar(value=glob_default or "")
    tk.Entry(frm, textvariable=glob_var, width=64).grid(row=0, column=1, sticky="we", padx=8, pady=4)

    tk.Label(frm, text="Start regex (multiline header):").grid(row=1, column=0, sticky="w")
    regex_var = tk.StringVar(value=regex_default or "")
    tk.Entry(frm, textvariable=regex_var, width=64).grid(row=1, column=1, sticky="we", padx=8, pady=4)

    tk.Label(frm, text="Max lines to join:").grid(row=2, column=0, sticky="w")
    mj_var = tk.StringVar(value="5000")
    tk.Entry(frm, textvariable=mj_var, width=12).grid(row=2, column=1, sticky="w", padx=8, pady=4)

    def open_lib():
        lib = PatternLibrary(parent, current_regex=regex_var.get(), current_mj=mj_var.get())
        lib.wait_window()
        if lib.result:
            regex_var.set(lib.result["start_regex"])
            mj_var.set(str(lib.result["max_join"]))
    tk.Button(frm, text="Pattern Library…", command=open_lib).grid(row=3, column=1, sticky="w", padx=8, pady=(8,2))

    def learn_from_sample():
        lw = tk.Toplevel(w); lw.title("Detect from sample")
        tk.Label(lw, text="Paste ONE header line (or full record; first line will be used):").pack(pady=6, padx=10)
        txt = tk.Text(lw, height=7, wrap="word"); txt.pack(fill="both", expand=True, padx=10)
        msg = tk.Label(lw, text=""); msg.pack(pady=6)
        def do_detect():
            res = infer_pattern(txt.get("1.0","end-1c"))
            if res:
                regex_var.set(res["start_regex"]); mj_var.set(str(res["max_join"]))
                msg.config(text=f"Detected: {res['name']} ✓", fg="green")
            else:
                msg.config(text="Could not detect pattern.", fg="red")
        bb = tk.Frame(lw); bb.pack(pady=6)
        tk.Button(bb, text="Detect", command=do_detect).pack(side="left", padx=6)
        tk.Button(bb, text="Close", command=lw.destroy).pack(side="left", padx=6)
        center_window(lw, w, 860, 360)
    tk.Button(frm, text="Detect from sample…", command=learn_from_sample).grid(row=4, column=1, sticky="w", padx=8, pady=(2,8))

    frm.grid_columnconfigure(1, weight=1)

    btns = tk.Frame(w); btns.pack(pady=10)
    out = []
    def ok():
        out.append((glob_var.get().strip(), regex_var.get().strip(), mj_var.get().strip()))
        w.destroy()
    tk.Button(btns, text="Save", width=12, command=ok).pack(side="left", padx=6)
    tk.Button(btns, text="Cancel", width=12, command=w.destroy).pack(side="left", padx=6)

    center_window(w, parent, 900, 380)
    w.wait_window()
    return out[0] if out else None

# ───────────────────────── Main Config UI ─────────────────────────
class LogForwarderConfig:
    def __init__(self, root):
        self.root = root
        self.root.title("Log Forwarder Config (V2)")
        self.root.geometry("1100x560")

        tk.Label(root, text="Rewterz Log - Forwarder Setup", font=("Segoe UI", 14, "bold")).pack(pady=10)

        self.tree = ttk.Treeview(
            root,
            columns=("type", "path", "pattern", "source", "from_start"),
            show="headings",
            height=14
        )
        for col, title, width in [
            ("type","Type",90),
            ("path","Folder/File Path",520),
            ("pattern","Pattern (folders only)",260),
            ("source","Event Source",150),
            ("from_start","From Start",100),
        ]:
            self.tree.heading(col, text=title)
            self.tree.column(col, width=width, anchor="w" if col!="from_start" else "center")
        self.tree.pack(fill=tk.BOTH, expand=True, padx=10)

        self._load_existing_config()

        btn_frame = tk.Frame(root)
        btn_frame.pack(pady=10)
        tk.Button(btn_frame, text="Add Folder", command=self.add_folder).pack(side=tk.LEFT, padx=5)
        tk.Button(btn_frame, text="Add File", command=self.add_file).pack(side=tk.LEFT, padx=5)
        tk.Button(btn_frame, text="Toggle From Start", command=self.toggle_from_start).pack(side=tk.LEFT, padx=5)
        tk.Button(btn_frame, text="Remove Selected", command=self.remove_selected).pack(side=tk.LEFT, padx=5)
        tk.Button(btn_frame, text="Save & Exit", bg="green", fg="white", command=self.save_and_exit).pack(side=tk.LEFT, padx=5)

    # ───── utilities ─────
    def _fmt_type(self, t): return "Folder" if str(t).lower() == "folder" else "File"

    def _load_existing_config(self):
        if not os.path.exists(CONFIG_FILE): return
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            return
        inputs = cfg if isinstance(cfg, list) else cfg.get("inputs", [])
        for entry in inputs:
            t   = entry.get("type", "")
            pth = entry.get("path", "")
            patt= entry.get("pattern", "")
            src = entry.get("source", "")
            fs  = entry.get("from_start", False)
            row_id = self.tree.insert("", "end", values=(self._fmt_type(t), pth, patt, src, "Yes" if fs else "No"))
            ml = entry.get("multiline")
            if ml and isinstance(ml, dict):
                rx = ml.get("start_regex",""); mj = ml.get("max_join", 5000)
                self.tree.item(row_id, tags=(f"ML::{rx}::{mj}",))

    def _pick_file_modal(self, folder, files):
        w = tk.Toplevel(self.root)
        w.title("Pick a file to derive pattern")
        lb = tk.Listbox(w, selectmode="browse")
        for f in files[:1200]:
            lb.insert("end", f)
        lb.pack(fill="both", expand=True, padx=10, pady=10)
        result = []
        def ok():
            if not lb.curselection():
                messagebox.showinfo("Info","Select a file or Cancel.")
                return
            result.append(lb.get(lb.curselection()[0]))
            w.destroy()
        tk.Button(w, text="OK", command=ok).pack(pady=6)
        center_window(w, self.root, 680, 420)
        w.wait_window()
        return result[0] if result else None

    # ───── actions ─────
    def add_folder(self):
        folder = filedialog.askdirectory()
        if not folder: return

        # list files newest first
        files = []
        try:
            files = sorted(
                [f for f in os.listdir(folder) if os.path.isfile(os.path.join(folder,f))],
                key=lambda x: os.path.getmtime(os.path.join(folder,x)),
                reverse=True
            )
        except Exception:
            pass

        pick = None
        if files:
            pick = self._pick_file_modal(folder, files)

        if pick:
            default_pattern = suggest_glob_from_filename(pick)
            regex_hint = suggest_regex_from_filename(pick)
        else:
            default_pattern = "*.log"
            regex_hint = ""

        # pattern editor (with library / detect / max_join)
        edit = edit_pattern_modal(self.root, pick or default_pattern, default_pattern, regex_hint)
        if not edit: return
        default_pattern, regex_hint, mj = edit

        source = simple_input(self.root, "Enter Event Source for this folder:")
        if not source: return
        from_start = simple_input_bool(self.root, "Read from beginning on first run?")
        if from_start is None: return

        pattern_cell = default_pattern + (f"||REGEX:{regex_hint}" if regex_hint else "")
        row_id = self.tree.insert("", "end", values=("Folder", folder, pattern_cell, source, "Yes" if from_start else "No"))
        # attach multiline so forwarder can use immediately (no learning)
        self.tree.item(row_id, tags=(f"ML::{regex_hint}::{mj}",))

    def add_file(self):
        file_path = filedialog.askopenfilename()
        if not file_path: return
        source = simple_input(self.root, "Enter Event Source for this file:")
        if not source: return
        from_start = simple_input_bool(self.root, "Read from beginning on first run?")
        if from_start is None: return
        self.tree.insert("", "end", values=("File", file_path, "", source, "Yes" if from_start else "No"))

    def toggle_from_start(self):
        rows = self.tree.selection()
        if not rows:
            messagebox.showinfo("Info", "Select at least one row to toggle.")
            return
        for item in rows:
            vals = list(self.tree.item(item)['values'])
            current = str(vals[4]).strip().lower() == "yes"
            vals[4] = "No" if current else "Yes"
            self.tree.item(item, values=vals)

    def remove_selected(self):
        for item in self.tree.selection():
            self.tree.delete(item)

    def save_and_exit(self):
        entries = []
        for row in self.tree.get_children():
            t, path, pattern, source, from_start_txt = self.tree.item(row)['values']
            tags = self.tree.item(row).get("tags", [])
            ml = None
            if tags and isinstance(tags, (list, tuple)) and tags[0].startswith("ML::"):
                # ML::<regex>::<mj>
                try:
                    _, rx, mj = tags[0].split("::", 2)
                except ValueError:
                    rx, mj = "", "5000"
                if rx:
                    try: mj = int(mj)
                    except: mj = 5000
                    ml = {"start_regex": rx, "max_join": mj}

            entries.append({
                "type": "folder" if str(t).lower() == "folder" else "file",
                "path": path,
                "pattern": (pattern.split("||REGEX:")[0] if isinstance(pattern, str) else pattern),
                "regex_hint": (pattern.split("||REGEX:",1)[1] if isinstance(pattern, str) and "||REGEX:" in pattern else ""),
                "source": source,
                "from_start": True if str(from_start_txt).lower() == "yes" else False,
                "multiline": ml
            })

        if not entries:
            messagebox.showerror("Error", "You must configure at least one folder or file.")
            return

        payload = {"inputs": entries}
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
        except Exception as e:
            messagebox.showerror("Error", f"Failed to save {CONFIG_FILE}\n\n{e}")
            return

        self.root.destroy()

# ───────────────────────── Entrypoint ─────────────────────────
if __name__ == "__main__":
    root = tk.Tk()
    app = LogForwarderConfig(root)
    center_window(root, None, 1100, 560)
    root.mainloop()
