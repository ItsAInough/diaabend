import os
import re
import time
import queue
import threading
import subprocess
import configparser
from dataclasses import dataclass
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

APP_TITLE = "Diaabend – Bilderordner → MKV (FFmpeg)"
CONFIG_FILE = "config.ini"

CONFIG_FFMPEG_SECTION = "ffmpeg"
CONFIG_FFMPEG_KEY_DIR = "ffmpeg_dir"

CONFIG_THEME_SECTION = "theme"
CONFIG_THEME_KEY_CSS = "css_path"

SUPPORTED_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}

PRESETS = {
    "Benutzerdefiniert": None,
    "Full HD (1920×1080)": (1920, 1080),
    "4K UHD (3840×2160)": (3840, 2160),
    "720p (1280×720)": (1280, 720),
    "1440p (2560×1440)": (2560, 1440),
    "4:3 VGA (640×480)": (640, 480),
    "4:3 SVGA (800×600)": (800, 600),
    "4:3 XGA (1024×768)": (1024, 768),
    "4:3 UXGA (1600×1200)": (1600, 1200),
    "4:3 QXGA (2048×1536)": (2048, 1536),
}

UNITS = {
    "Millisekunden": 0.001,
    "Sekunden": 1.0,
    "Minuten": 60.0,
    "Stunden": 3600.0,
}


# ---------------- Helpers ----------------

def is_windows() -> bool:
    return os.name == "nt"


def ffmpeg_exe_name() -> str:
    return "ffmpeg.exe" if is_windows() else "ffmpeg"


def normalize_for_ffconcat(p: Path) -> str:
    s = str(p.resolve()).replace("\\", "/")
    s = s.replace("'", "\\'")
    return s


def ensure_config_exists(cfg_path: Path):
    if not cfg_path.exists():
        cfg = configparser.ConfigParser()
        cfg[CONFIG_FFMPEG_SECTION] = {}
        cfg[CONFIG_THEME_SECTION] = {}
        with cfg_path.open("w", encoding="utf-8") as f:
            cfg.write(f)


def read_config(cfg_path: Path) -> configparser.ConfigParser:
    ensure_config_exists(cfg_path)
    cfg = configparser.ConfigParser()
    cfg.read(cfg_path, encoding="utf-8")
    return cfg


def write_config(cfg_path: Path, cfg: configparser.ConfigParser):
    with cfg_path.open("w", encoding="utf-8") as f:
        cfg.write(f)


def load_ffmpeg_dir(cfg_path: Path) -> str | None:
    cfg = read_config(cfg_path)
    return cfg.get(CONFIG_FFMPEG_SECTION, CONFIG_FFMPEG_KEY_DIR, fallback=None)


def save_ffmpeg_dir(cfg_path: Path, ffdir: str | None):
    cfg = read_config(cfg_path)
    if CONFIG_FFMPEG_SECTION not in cfg:
        cfg[CONFIG_FFMPEG_SECTION] = {}
    if ffdir:
        cfg[CONFIG_FFMPEG_SECTION][CONFIG_FFMPEG_KEY_DIR] = ffdir
    else:
        cfg[CONFIG_FFMPEG_SECTION].pop(CONFIG_FFMPEG_KEY_DIR, None)
    write_config(cfg_path, cfg)


def load_css_path(cfg_path: Path) -> str | None:
    cfg = read_config(cfg_path)
    return cfg.get(CONFIG_THEME_SECTION, CONFIG_THEME_KEY_CSS, fallback=None)


def save_css_path(cfg_path: Path, css_path: str | None):
    cfg = read_config(cfg_path)
    if CONFIG_THEME_SECTION not in cfg:
        cfg[CONFIG_THEME_SECTION] = {}
    if css_path:
        cfg[CONFIG_THEME_SECTION][CONFIG_THEME_KEY_CSS] = css_path
    else:
        cfg[CONFIG_THEME_SECTION].pop(CONFIG_THEME_KEY_CSS, None)
    write_config(cfg_path, cfg)


def validate_ffmpeg_dir(ffdir: str | None) -> tuple[bool, str]:
    if not ffdir:
        return False, "Kein FFmpeg-Ordner gesetzt."
    p = Path(ffdir)
    if not p.exists() or not p.is_dir():
        return False, "FFmpeg-Ordner existiert nicht."
    exe = p / ffmpeg_exe_name()
    if not exe.exists():
        return False, f"{ffmpeg_exe_name()} wurde in diesem Ordner nicht gefunden."
    return True, "OK"


def try_read_first_image_size(folder: Path):
    images = sorted([p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS])
    if not images:
        return None, None, "Keine Bilddateien im Ordner gefunden."

    first = images[0]
    try:
        from PIL import Image  # type: ignore
    except Exception:
        return None, None, "Pillow fehlt. Installiere es mit: pip install pillow"

    try:
        with Image.open(first) as im:
            w, h = im.size
        return w, h, None
    except Exception as e:
        return None, None, f"Konnte Bildgröße nicht lesen: {e}"


def build_concat_file(folder: Path, duration_seconds: float, temp_dir: Path) -> Path:
    images = sorted([p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS])
    if not images:
        raise RuntimeError("Keine unterstützten Bilddateien gefunden (jpg/png/bmp/tif/webp).")

    concat_path = temp_dir / f"ffconcat_{int(time.time())}.txt"
    d = max(duration_seconds, 0.001)

    lines: list[str] = []
    for img in images:
        lines.append(f"file '{normalize_for_ffconcat(img)}'\n")
        lines.append(f"duration {d}\n")
    lines.append(f"file '{normalize_for_ffconcat(images[-1])}'\n")

    concat_path.write_text("".join(lines), encoding="utf-8")
    return concat_path


# ---------------- CSS → Tkinter theme ----------------

def _parse_css_root_vars(css_text: str) -> dict[str, str]:
    """
    Extracts CSS custom properties from :root { --x: y; } blocks.
    Best-effort and tolerant.
    """
    vars_: dict[str, str] = {}
    # find all :root blocks
    for m in re.finditer(r":root\s*\{([^}]*)\}", css_text, flags=re.DOTALL | re.IGNORECASE):
        block = m.group(1)
        for line in block.split(";"):
            line = line.strip()
            if not line:
                continue
            mm = re.match(r"(--[A-Za-z0-9\-_]+)\s*:\s*(.+)$", line)
            if mm:
                key = mm.group(1).strip()
                val = mm.group(2).strip()
                vars_[key] = val
    return vars_


def load_css_vars(css_path: Path) -> dict[str, str]:
    txt = css_path.read_text(encoding="utf-8", errors="ignore")
    return _parse_css_root_vars(txt)


def pick_var(vars_: dict[str, str], candidates: list[str], default: str | None = None) -> str | None:
    for c in candidates:
        if c in vars_:
            return vars_[c]
    return default


def _clean_color(v: str | None) -> str | None:
    if not v:
        return None
    v = v.strip()
    # accept #rgb/#rrggbb
    if re.fullmatch(r"#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})", v):
        return v
    # accept rgb(...) / rgba(...)
    if v.lower().startswith("rgb"):
        return v
    # allow named colors (Tk supports some)
    return v


def apply_theme_from_css(app: tk.Tk, style: ttk.Style, css_vars: dict[str, str]):
    """
    Best-effort mapping typical CSS vars to ttk widgets.
    """
    bg = _clean_color(pick_var(css_vars, ["--bg", "--background", "--color-bg", "--app-bg"], None))
    surface = _clean_color(pick_var(css_vars, ["--surface", "--panel", "--card", "--color-surface"], None))
    text = _clean_color(pick_var(css_vars, ["--text", "--fg", "--color-text", "--foreground"], None))
    muted = _clean_color(pick_var(css_vars, ["--muted", "--text-muted", "--subtle", "--color-muted"], None))
    primary = _clean_color(pick_var(css_vars, ["--primary", "--accent", "--brand", "--color-primary"], None))
    border = _clean_color(pick_var(css_vars, ["--border", "--line", "--stroke", "--color-border"], None))

    # reasonable fallbacks so theme still works if only some vars exist
    if not surface and bg:
        surface = bg
    if not text and muted:
        text = muted

    # Apply to root background (non-ttk widgets use this)
    if bg:
        try:
            app.configure(background=bg)
        except Exception:
            pass

    # ttk base
    # Note: Many ttk elements ignore some options depending on platform/theme.
    if bg:
        style.configure("TFrame", background=bg)
        style.configure("TLabelframe", background=bg)
        style.configure("TLabelframe.Label", background=bg)

    if text:
        style.configure("TLabel", foreground=text)
        if bg:
            style.configure("TLabel", background=bg)
        style.configure("TLabelframe.Label", foreground=text)

    # Inputs
    if surface:
        style.configure("TEntry", fieldbackground=surface)
        style.configure("TCombobox", fieldbackground=surface)
    if text:
        style.configure("TEntry", foreground=text)
        style.configure("TCombobox", foreground=text)

    # Buttons
    if primary:
        # some themes ignore background; still helps in clam
        style.configure("TButton", padding=6)
        try:
            style.map(
                "TButton",
                background=[("active", primary), ("!disabled", primary)],
                foreground=[("!disabled", "white")],
            )
        except Exception:
            pass

    # Borders (limited in ttk)
    if border:
        try:
            style.configure("TLabelframe", bordercolor=border)
        except Exception:
            pass

    # Text widget used for log (not ttk)
    # We patch it later in App after creation using these vars.


# ---------------- Data ----------------

@dataclass
class JobParams:
    input_folder: Path
    output_file: Path
    width: int
    height: int
    delay_value: int
    delay_unit: str
    ffmpeg_dir: Path

    @property
    def delay_seconds(self) -> float:
        return float(self.delay_value) * UNITS[self.delay_unit]


# ---------------- App ----------------

class App(tk.Tk):
    def __init__(self):
        super().__init__()

        self.title(APP_TITLE)
        self.geometry("600x800")
        self.minsize(600, 800)

        self.cfg_path = Path(__file__).with_name(CONFIG_FILE)

        # Runtime state
        self.log_queue: queue.Queue[str] = queue.Queue()
        self.proc: subprocess.Popen | None = None

        # Tk Vars (MÜSSEN vor UI existieren)
        self.input_dir_var = tk.StringVar()
        self.output_file_var = tk.StringVar()

        self.preset_var = tk.StringVar(value="Full HD (1920×1080)")
        self.width_var = tk.StringVar(value="1920")
        self.height_var = tk.StringVar(value="1080")

        self.autosize_var = tk.BooleanVar(value=False)

        self.delay_val_var = tk.StringVar(value="100")
        self.delay_unit_var = tk.StringVar(value="Millisekunden")

        self.ffmpeg_dir_var = tk.StringVar(value="(nicht gesetzt)")
        self.theme_css_var = tk.StringVar(value="(kein Theme)")

        self.status_var = tk.StringVar(value="Bereit.")

        # ttk style/theme
        self.style = ttk.Style()
        try:
            if "clam" in self.style.theme_names():
                self.style.theme_use("clam")
        except Exception:
            pass

        # Menu + UI
        self._build_menu()
        self._build_ui()

        # Apply CSS theme if configured
        self._startup_apply_css_theme()

        # validate ffmpeg
        self._startup_check_ffmpeg()

        # log pump
        self.after(80, self._pump_logs)

    # -------- Menu --------

    def _build_menu(self):
        menubar = tk.Menu(self)

        settings_menu = tk.Menu(menubar, tearoff=0)
        settings_menu.add_command(label="FFmpeg-Ordner setzen…", command=self._pick_ffmpeg_dir)

        settings_menu.add_separator()
        settings_menu.add_command(label="CSS Theme laden…", command=self._pick_css_theme)
        settings_menu.add_command(label="CSS Theme zurücksetzen", command=self._reset_css_theme)

        settings_menu.add_separator()
        settings_menu.add_command(label="Beenden", command=self.destroy)

        menubar.add_cascade(label="Einstellungen", menu=settings_menu)
        self.config(menu=menubar)

    # -------- UI --------

    def _build_ui(self):
        pad = 10

        root = ttk.Frame(self, padding=pad)
        root.pack(fill="both", expand=True)

        top = ttk.Frame(root)
        top.pack(fill="x")

        self._input_frame(top).pack(fill="x", expand=False, pady=(0, pad))
        self._output_frame(top).pack(fill="x", expand=False, pady=(0, pad))
        self._resolution_frame(top).pack(fill="x", expand=False, pady=(0, pad))
        self._timing_frame(top).pack(fill="x", expand=False, pady=(0, pad))

        actions = ttk.Frame(root)
        actions.pack(fill="x", pady=(pad, 0))

        self.btn_run = ttk.Button(actions, text="MKV erstellen", command=self._on_run)
        self.btn_run.pack(side="left")

        self.btn_stop = ttk.Button(actions, text="Abbrechen", command=self._on_stop, state="disabled")
        self.btn_stop.pack(side="left", padx=(8, 0))

        ttk.Label(actions, textvariable=self.status_var).pack(side="right")

        log_frame = ttk.LabelFrame(root, text="Log")
        log_frame.pack(fill="both", expand=True, pady=(pad, 0))

        self.log_text = tk.Text(log_frame, height=14, wrap="word")
        self.log_text.pack(side="left", fill="both", expand=True)
        self.log_text.configure(state="disabled")

        scroll = ttk.Scrollbar(log_frame, command=self.log_text.yview)
        scroll.pack(side="right", fill="y")
        self.log_text.configure(yscrollcommand=scroll.set)

    def _input_frame(self, parent):
        lf = ttk.LabelFrame(parent, text="Eingabe")
        inner = ttk.Frame(lf, padding=10)
        inner.pack(fill="x", expand=True)

        ttk.Label(inner, text="Bilderordner:").grid(row=0, column=0, sticky="w")

        ent = ttk.Entry(inner, textvariable=self.input_dir_var)
        ent.grid(row=1, column=0, sticky="ew", padx=(0, 8))
        ttk.Button(inner, text="Auswählen…", command=self._pick_input_folder).grid(row=1, column=1, sticky="e")

        chk = ttk.Checkbutton(
            inner,
            text="Auflösung aus erstem Bild übernehmen (Vorbelegung)",
            variable=self.autosize_var,
            command=self._maybe_autofill_resolution,
        )
        chk.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))

        ttk.Label(inner, text="FFmpeg-Ordner:").grid(row=3, column=0, sticky="w", pady=(10, 0))
        ttk.Label(inner, textvariable=self.ffmpeg_dir_var).grid(row=4, column=0, columnspan=2, sticky="w")

        ttk.Label(inner, text="CSS Theme:").grid(row=5, column=0, sticky="w", pady=(10, 0))
        ttk.Label(inner, textvariable=self.theme_css_var).grid(row=6, column=0, columnspan=2, sticky="w")

        inner.columnconfigure(0, weight=1)
        return lf

    def _output_frame(self, parent):
        lf = ttk.LabelFrame(parent, text="Ausgabe")
        inner = ttk.Frame(lf, padding=10)
        inner.pack(fill="x", expand=True)

        ttk.Label(inner, text="Zieldatei (.mkv):").grid(row=0, column=0, sticky="w")

        ent = ttk.Entry(inner, textvariable=self.output_file_var)
        ent.grid(row=1, column=0, sticky="ew", padx=(0, 8))
        ttk.Button(inner, text="Speichern als…", command=self._pick_output_file).grid(row=1, column=1, sticky="e")

        inner.columnconfigure(0, weight=1)
        return lf

    def _resolution_frame(self, parent):
        lf = ttk.LabelFrame(parent, text="Auflösung")
        inner = ttk.Frame(lf, padding=10)
        inner.pack(fill="x", expand=True)

        ttk.Label(inner, text="Preset:").grid(row=0, column=0, sticky="w")

        cb = ttk.Combobox(inner, textvariable=self.preset_var, values=list(PRESETS.keys()), state="readonly")
        cb.grid(row=1, column=0, columnspan=3, sticky="ew")
        cb.bind("<<ComboboxSelected>>", lambda e: self._apply_preset())

        ttk.Label(inner, text="Breite (X):").grid(row=2, column=0, sticky="w", pady=(10, 0))
        ttk.Entry(inner, textvariable=self.width_var, width=10).grid(row=3, column=0, sticky="w")

        ttk.Label(inner, text="Höhe (Y):").grid(row=2, column=1, sticky="w", pady=(10, 0), padx=(10, 0))
        ttk.Entry(inner, textvariable=self.height_var, width=10).grid(row=3, column=1, sticky="w", padx=(10, 0))

        ttk.Button(inner, text="Aus erstem Bild lesen", command=self._autofill_resolution_from_first).grid(
            row=3, column=2, sticky="e"
        )

        inner.columnconfigure(2, weight=1)
        return lf

    def _timing_frame(self, parent):
        lf = ttk.LabelFrame(parent, text="Timing")
        inner = ttk.Frame(lf, padding=10)
        inner.pack(fill="x", expand=True)

        ttk.Label(inner, text="Verzögerung pro Bild:").grid(row=0, column=0, sticky="w")

        row = ttk.Frame(inner)
        row.grid(row=1, column=0, sticky="w")

        ttk.Entry(row, textvariable=self.delay_val_var, width=10).pack(side="left")
        ttk.Combobox(
            row,
            textvariable=self.delay_unit_var,
            values=list(UNITS.keys()),
            state="readonly",
            width=16,
        ).pack(side="left", padx=(8, 0))

        ttk.Label(
            inner,
            text="Tipp: Zeitraffer z.B. 100 ms. Stop-Motion eher Sekunden/Minuten.",
            wraplength=360,
        ).grid(row=2, column=0, sticky="w", pady=(8, 0))

        return lf

    # -------- Theme handling --------

    def _startup_apply_css_theme(self):
        css = load_css_path(self.cfg_path)
        if not css:
            self.theme_css_var.set("(kein Theme)")
            return

        css_path = Path(css)
        if not css_path.exists():
            save_css_path(self.cfg_path, None)
            self.theme_css_var.set("(kein Theme)")
            self._log(f"CSS Theme nicht gefunden, Eintrag entfernt: {css_path}")
            return

        try:
            vars_ = load_css_vars(css_path)
            apply_theme_from_css(self, self.style, vars_)

            # Patch Text log widget colors if possible
            bg = _clean_color(pick_var(vars_, ["--bg", "--background", "--color-bg", "--app-bg"], None))
            fg = _clean_color(pick_var(vars_, ["--text", "--fg", "--color-text", "--foreground"], None))
            surface = _clean_color(pick_var(vars_, ["--surface", "--panel", "--card", "--color-surface"], None))
            muted = _clean_color(pick_var(vars_, ["--muted", "--text-muted", "--subtle", "--color-muted"], None))

            if surface:
                self.log_text.configure(bg=surface)
            elif bg:
                self.log_text.configure(bg=bg)

            if fg:
                self.log_text.configure(fg=fg, insertbackground=fg)
            elif muted:
                self.log_text.configure(fg=muted, insertbackground=muted)

            self.theme_css_var.set(css_path.name)
            self._log(f"CSS Theme angewendet: {css_path}")
        except Exception as e:
            self._log(f"CSS Theme konnte nicht angewendet werden: {e}")
            messagebox.showwarning("Theme-Fehler", f"CSS Theme konnte nicht geladen werden:\n{e}")

    def _pick_css_theme(self):
        file_ = filedialog.askopenfilename(
            title="CSS Theme auswählen",
            filetypes=[("CSS", "*.css"), ("Alle Dateien", "*.*")],
        )
        if not file_:
            return
        save_css_path(self.cfg_path, file_)
        self._log(f"CSS Theme gesetzt: {file_}")
        self._startup_apply_css_theme()

    def _reset_css_theme(self):
        save_css_path(self.cfg_path, None)
        messagebox.showinfo("Theme zurückgesetzt", "CSS Theme wurde aus der config.ini entfernt.\nNeustart stellt Default-Look wieder her.")
        self.theme_css_var.set("(kein Theme)")

    # -------- FFmpeg settings --------

    def _startup_check_ffmpeg(self):
        ffdir = load_ffmpeg_dir(self.cfg_path)
        ok, msg = validate_ffmpeg_dir(ffdir)
        if ok and ffdir is not None:
            self.ffmpeg_dir_var.set(ffdir)
            self._log(f"FFmpeg gefunden: {Path(ffdir) / ffmpeg_exe_name()}")
            return

        save_ffmpeg_dir(self.cfg_path, None)
        self.ffmpeg_dir_var.set("(nicht gesetzt)")
        self._log(f"FFmpeg-Konfiguration ungültig: {msg}")

        messagebox.showwarning(
            "FFmpeg nicht gefunden",
            f"{msg}\n\nBitte setze in 'Einstellungen' den Ordner, der {ffmpeg_exe_name()} enthält.",
        )

    def _pick_ffmpeg_dir(self):
        folder = filedialog.askdirectory(title=f"FFmpeg-Ordner auswählen (enthält {ffmpeg_exe_name()})")
        if not folder:
            return
        ok, msg = validate_ffmpeg_dir(folder)
        if not ok:
            messagebox.showerror("Ungültiger Ordner", msg)
            save_ffmpeg_dir(self.cfg_path, None)
            self.ffmpeg_dir_var.set("(nicht gesetzt)")
            self._log(f"FFmpeg-Ordner abgelehnt: {folder} ({msg})")
            return

        save_ffmpeg_dir(self.cfg_path, folder)
        self.ffmpeg_dir_var.set(folder)
        self._log(f"FFmpeg-Ordner gesetzt: {folder}")

    # -------- Pickers --------

    def _pick_input_folder(self):
        folder = filedialog.askdirectory(title="Ordner mit Einzelbildern auswählen")
        if not folder:
            return
        self.input_dir_var.set(folder)
        self._log(f"Eingabeordner: {folder}")

        if not self.output_file_var.get().strip():
            out = Path(folder).resolve()
            default_name = out.name if out.name else "output"
            self.output_file_var.set(str(out / f"{default_name}.mkv"))

        self._maybe_autofill_resolution()

    def _pick_output_file(self):
        initial = self.output_file_var.get().strip() or "output.mkv"
        file_ = filedialog.asksaveasfilename(
            title="Ziel-MKV speichern",
            defaultextension=".mkv",
            filetypes=[("Matroska Video", "*.mkv")],
            initialfile=os.path.basename(initial),
        )
        if not file_:
            return
        self.output_file_var.set(file_)
        self._log(f"Ausgabedatei: {file_}")

    # -------- Resolution logic --------

    def _apply_preset(self):
        preset = self.preset_var.get()
        wh = PRESETS.get(preset)
        if wh:
            w, h = wh
            self.width_var.set(str(w))
            self.height_var.set(str(h))
            self._log(f"Preset: {preset} → {w}×{h}")

    def _maybe_autofill_resolution(self):
        if self.autosize_var.get():
            self._autofill_resolution_from_first()

    def _autofill_resolution_from_first(self):
        folder = self.input_dir_var.get().strip()
        if not folder:
            messagebox.showinfo("Hinweis", "Bitte zuerst einen Bilderordner auswählen.")
            return

        w, h, err = try_read_first_image_size(Path(folder))
        if err:
            messagebox.showwarning("Konnte Auflösung nicht lesen", err)
            self._log(f"Autofill fehlgeschlagen: {err}")
            return

        self.preset_var.set("Benutzerdefiniert")
        self.width_var.set(str(w))
        self.height_var.set(str(h))
        self._log(f"Auflösung aus erstem Bild: {w}×{h}")

    # -------- Run / Stop --------

    def _on_run(self):
        if self.proc is not None:
            messagebox.showinfo("Läuft bereits", "Es läuft schon ein Export.")
            return

        try:
            params = self._collect_params()
        except Exception as e:
            messagebox.showerror("Eingabefehler", str(e))
            return

        self._log("\n--- START ---")
        self._log(f"Input:  {params.input_folder}")
        self._log(f"Output: {params.output_file}")
        self._log(f"Size:   {params.width}×{params.height}")
        self._log(f"Delay:  {params.delay_value} {params.delay_unit} ({params.delay_seconds:.3f}s)")
        self._log(f"FFmpeg: {params.ffmpeg_dir / ffmpeg_exe_name()}")

        self.btn_run.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.status_var.set("Export läuft…")

        threading.Thread(target=self._run_ffmpeg_job, args=(params,), daemon=True).start()

    def _on_stop(self):
        if self.proc is None:
            return
        try:
            self.proc.terminate()
            self._log("Abbruch angefordert.")
        except Exception as e:
            self._log(f"Abbruch fehlgeschlagen: {e}")

    def _collect_params(self) -> JobParams:
        in_dir = self.input_dir_var.get().strip()
        if not in_dir:
            raise ValueError("Bitte einen Bilderordner auswählen.")
        in_path = Path(in_dir)
        if not in_path.exists() or not in_path.is_dir():
            raise ValueError("Bilderordner existiert nicht.")

        out = self.output_file_var.get().strip()
        if not out:
            raise ValueError("Bitte eine Ausgabedatei wählen.")
        out_path = Path(out)
        if out_path.suffix.lower() != ".mkv":
            out_path = out_path.with_suffix(".mkv")

        try:
            w = int(self.width_var.get().strip())
            h = int(self.height_var.get().strip())
        except Exception:
            raise ValueError("Auflösung (X/Y) muss aus ganzen Zahlen bestehen.")
        if w <= 0 or h <= 0:
            raise ValueError("Auflösung (X/Y) muss > 0 sein.")

        try:
            dv = int(self.delay_val_var.get().strip())
        except Exception:
            raise ValueError("Verzögerung muss ein Integer sein.")
        if dv < 0:
            raise ValueError("Verzögerung darf nicht negativ sein.")

        unit = self.delay_unit_var.get().strip()
        if unit not in UNITS:
            raise ValueError("Ungültige Einheit für Verzögerung.")

        ffdir = load_ffmpeg_dir(self.cfg_path)
        ok, msg = validate_ffmpeg_dir(ffdir)
        if not ok or ffdir is None:
            save_ffmpeg_dir(self.cfg_path, None)
            self.ffmpeg_dir_var.set("(nicht gesetzt)")
            raise ValueError(f"FFmpeg ist nicht korrekt konfiguriert: {msg}\nBitte unter Einstellungen setzen.")

        imgs = [p for p in in_path.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS]
        if not imgs:
            raise ValueError("Keine unterstützten Bilddateien gefunden (jpg/png/bmp/tif/webp).")

        return JobParams(
            input_folder=in_path,
            output_file=out_path,
            width=w,
            height=h,
            delay_value=dv,
            delay_unit=unit,
            ffmpeg_dir=Path(ffdir),
        )

    def _run_ffmpeg_job(self, params: JobParams):
        temp_dir = Path.cwd() / ".tmp_ffconcat"
        temp_dir.mkdir(parents=True, exist_ok=True)

        concat_path = None
        try:
            concat_path = build_concat_file(params.input_folder, params.delay_seconds, temp_dir)
            ffmpeg_exe = params.ffmpeg_dir / ffmpeg_exe_name()

            vf = f"scale={params.width}:{params.height}:flags=lanczos"

            cmd = [
                str(ffmpeg_exe),
                "-hide_banner",
                "-y",
                "-f", "concat",
                "-safe", "0",
                "-i", str(concat_path),
                "-vsync", "vfr",
                "-vf", vf,
                "-pix_fmt", "yuv420p",
                "-c:v", "libx264",
                "-crf", "18",
                "-preset", "medium",
                str(params.output_file),
            ]

            self._log("FFmpeg Kommando:")
            self._log(" ".join(cmd))

            self.proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                universal_newlines=True,
            )

            assert self.proc.stdout is not None
            for line in self.proc.stdout:
                self.log_queue.put(line.rstrip("\n"))

            rc = self.proc.wait()
            if rc == 0:
                self.log_queue.put("--- FERTIG ---")
                self.after(0, lambda: self.status_var.set("Fertig."))
                self.after(0, lambda: messagebox.showinfo("Erfolg", f"MKV erstellt:\n{params.output_file}"))
            else:
                self.log_queue.put(f"--- FEHLER (Exit Code {rc}) ---")
                self.after(0, lambda: self.status_var.set("Fehler."))
                self.after(0, lambda: messagebox.showerror("FFmpeg Fehler", "FFmpeg ist mit einem Fehler abgebrochen. Siehe Log."))
        except Exception as e:
            self.log_queue.put(f"--- FEHLER: {e} ---")
            self.after(0, lambda: self.status_var.set("Fehler."))
            self.after(0, lambda: messagebox.showerror("Fehler", str(e)))
        finally:
            self.proc = None
            if concat_path and concat_path.exists():
                try:
                    concat_path.unlink()
                except Exception:
                    pass
            self.after(0, self._reset_buttons)

    def _reset_buttons(self):
        self.btn_run.configure(state="normal")
        self.btn_stop.configure(state="disabled")

    # -------- Logging --------

    def _log(self, msg: str):
        self.log_queue.put(msg)

    def _pump_logs(self):
        try:
            while True:
                msg = self.log_queue.get_nowait()
                self.log_text.configure(state="normal")
                self.log_text.insert("end", msg + "\n")
                self.log_text.see("end")
                self.log_text.configure(state="disabled")
        except queue.Empty:
            pass
        self.after(80, self._pump_logs)


def main():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
