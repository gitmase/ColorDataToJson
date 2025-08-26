from __future__ import annotations

import json
import logging
import os
import re
import sys
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Dict, Iterable, List, Tuple
import argparse

import tkinter as tk
from tkinter import ttk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox

# Converts a CGATS Color Data file to JSON format
# With GUI
# The GUI will allow users to select the CGATS file and specify options
# NOGUI option allows GUI to be disabled
# When run in batch mode, the CGATS file must be specified as a command-line argument
# Other arguments are optional flags for processing
# JSON file will be used to load data into Postgres database
#
# Version 2.4.2 - 24 Aug 2025
#   - Persists GUI option: "Exit program after pressing Process button"
#   - Ensures the option exits immediately after a successful Process
#   - Shared helpers to avoid duplication (DRY)
#   - Flags (cmyk/rgb/xyz/lab/spectral) inserted AFTER MEASUREMENT_DATE and BEFORE DESCRIPTION

# ----------------------------
# Parsing / Conversion Logic
# ----------------------------

CGATS_KV_RE = re.compile(r"^\s*([A-Za-z0-9_./-]+)\s*[:=]\s*(.*?)\s*$")
COMMENT_RE = re.compile(r"^\s*(?:#|//|;|\*)")
WS_ONLY_RE = re.compile(r"^\s*$")


@dataclass(frozen=True)
class ParseResult:
    descriptive: Dict[str, str]
    keys: List[str]
    rows: List[Dict[str, str]]


# --- Value family detection and flag insertion helpers ---
from collections import OrderedDict

def detect_value_types_from_keys(keys: List[str]) -> Dict[str, bool]:
    """Detect which value families are present based on BEGIN_DATA_FORMAT keys."""
    up = [k.upper() for k in keys]
    has_cmyk = any(k.startswith("CMYK_") or k == "CMYK" for k in up)
    has_rgb  = any(k.startswith("RGB_")  or k == "RGB"  for k in up)
    has_xyz  = any(k.startswith("XYZ_")  or k == "XYZ"  for k in up)
    has_lab  = any(k.startswith("LAB_")  or k == "LAB"  for k in up)
    has_spec = any(k.startswith("SPECTRAL") for k in up)
    return {"cmyk": has_cmyk, "rgb": has_rgb, "xyz": has_xyz, "lab": has_lab, "spectral": has_spec}


def insert_flags_after_mdate_before_description(descriptive: Dict[str, str], flags: Dict[str, bool]) -> Dict[str, str]:
    """
    Insert flags in the exact order cmyk, rgb, xyz, lab, spectral:
      - immediately AFTER MEASUREMENT_DATE when present
      - otherwise BEFORE DESCRIPTION when present
      - otherwise appended at the END

    Any existing cmyk/rgb/xyz/lab/spectral keys are removed first to avoid duplicates.
    """
    order = ["cmyk", "rgb", "xyz", "lab", "spectral"]
    filtered_items = [(k, v) for k, v in descriptive.items() if k.lower() not in order]

    new = OrderedDict()
    inserted = False

    # Try to insert right after MEASUREMENT_DATE
    for k, v in filtered_items:
        new[k] = v
        if k.upper() == "MEASUREMENT_DATE" and not inserted:
            for fk in order:
                new[fk] = bool(flags.get(fk, False))
            inserted = True

    if not inserted:
        # Insert before DESCRIPTION if present
        desc_key = next((k for k, _ in filtered_items if k.upper() == "DESCRIPTION"), None)
        if desc_key is not None:
            rebuilt = OrderedDict()
            for k, v in filtered_items:
                if k == desc_key and not inserted:
                    for fk in order:
                        rebuilt[fk] = bool(flags.get(fk, False))
                    inserted = True
                rebuilt[k] = v
            return dict(rebuilt)

        # Otherwise append at the end
        for fk in order:
            new[fk] = bool(flags.get(fk, False))

    return dict(new)


def iter_nonempty_lines(text: Iterable[str]) -> Iterable[str]:
    for raw in text:
        line = raw.rstrip("\r\n")
        yield line if line else ""


def parse_descriptive_and_formats(
    lines: Iterable[str], logger: logging.Logger
) -> Tuple[Dict[str, str], List[str], List[str]]:
    descriptive: Dict[str, str] = {}
    keys: List[str] = []
    buffer_after_begin_data: List[str] = []

    in_df = False
    in_data = False

    for line in iter_nonempty_lines(lines):
        u = line.strip()

        if not in_df and not in_data and (COMMENT_RE.match(u) or WS_ONLY_RE.match(u)):
            continue

        if not in_df and not in_data:
            if u.upper().startswith("BEGIN_DATA_FORMAT"):
                in_df = True
                continue
            if u.upper().startswith("BEGIN_DATA"):
                in_data = True
                continue

            m = CGATS_KV_RE.match(line)
            if m:
                k, v = m.group(1), m.group(2)
                descriptive[k.strip().upper()] = v.strip()
            else:
                logger.debug("Ignoring header line: %r", line)
            continue

        if in_df and not in_data:
            if u.upper().startswith("END_DATA_FORMAT"):
                in_df = False
                continue
            if u.upper().startswith("BEGIN_DATA"):
                in_df = False
                in_data = True
                continue

            if u and not COMMENT_RE.match(u):
                parts = u.split()
                keys.extend([p.strip().upper() for p in parts if p.strip()])
            continue

        if in_data:
            buffer_after_begin_data.append(line)

    return descriptive, keys, buffer_after_begin_data


def parse_rows(
    after_begin_data_lines: List[str], keys: List[str], logger: logging.Logger
) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    for line in after_begin_data_lines:
        u = line.strip()
        if not u:
            continue
        up = u.upper()
        if up.startswith("END_DATA"):
            break
        if COMMENT_RE.match(u):
            continue

        cols = u.split()
        if len(cols) != len(keys):
            logger.warning("Row has %d cols but %d keys. Row: %r", len(cols), len(keys), u)
        if len(cols) < len(keys):
            cols.extend([""] * (len(keys) - len(cols)))
        elif len(cols) > len(keys):
            cols = cols[: len(keys)]

        row = {k: v for k, v in zip(keys, cols)}
        rows.append(row)
    return rows


def parse_cgats_text(text: str, logger: logging.Logger) -> ParseResult:
    descriptive, keys, after_begin_data = parse_descriptive_and_formats(
        text.splitlines(), logger
    )

    if not keys:
        logger.debug("No keys found; attempting to infer from first data line.")
        for line in after_begin_data:
            s = line.strip()
            if s and not COMMENT_RE.match(s) and not s.upper().startswith("END_DATA"):
                n = len(s.split())
                keys = [f"C{i+1}" for i in range(n)]
                logger.debug("Inferred %d columns: %s", n, keys)
                break

    rows = parse_rows(after_begin_data, keys, logger)
    return ParseResult(descriptive=descriptive, keys=keys, rows=rows)


def to_json(descriptive: Dict[str, str], rows: List[Dict[str, str]], measurement_uuid: str) -> Dict[str, object]:
    enriched_rows: List[Dict[str, str]] = []
    for r in rows:
        rr = {"MEASUREMENT_ID": measurement_uuid, **r}
        enriched_rows.append(rr)

    return {"descriptive_data": descriptive, "measurement_data": enriched_rows}


# ----------------------------
# Shared assembly & IO helpers (DRY)
# ----------------------------

INVALID_CHARS = r'<>:"/\\|?*'
RESERVED_BASENAMES = {
    "CON", "PRN", "AUX", "NUL",
    *{f"COM{i}" for i in range(1, 10)},
    *{f"LPT{i}" for i in range(1, 10)},
}

def sanitize_filename(name: str) -> tuple[str, bool, str]:
    modified = False
    reason_parts = []
    if not name:
        name = "Measurement.json"
        modified = True
        reason_parts.append("empty filename")

    basename = name
    invalid_re = re.compile(f"[{re.escape(INVALID_CHARS)}]")
    if invalid_re.search(basename):
        basename = invalid_re.sub("_", basename)
        modified = True
        reason_parts.append("removed invalid characters")

    cleaned = basename.strip(" .")
    if cleaned != basename:
        basename = cleaned
        modified = True
        reason_parts.append("trimmed leading/trailing dots/spaces")

    if not basename:
        basename = "Measurement"
        modified = True
        reason_parts.append("empty after cleaning")

    stem, dot2, ext2 = basename.rpartition(".")
    if dot2 and ext2.lower() == "json":
        final_stem = stem
        final_ext = ".json"
    else:
        final_stem = basename
        final_ext = ".json"

    check_stem = final_stem.upper()
    if check_stem in RESERVED_BASENAMES:
        final_stem = final_stem + "_1"
        modified = True
        reason_parts.append("avoided reserved name")

    clean_name = f"{final_stem}{final_ext}"
    reason = ", ".join(reason_parts) if modified else ""
    return clean_name, modified, reason


def next_available_path(path: Path) -> Path:
    """Return a new Path with _1, _2, ... before the extension until it doesn't exist."""
    parent = path.parent
    stem = path.stem
    suffix = path.suffix
    i = 1
    while True:
        candidate = parent / f"{stem}_{i}{suffix}"
        if not candidate.exists():
            return candidate
        i += 1


def assemble_descriptive(
    base_desc: Dict[str, str],
    keys: List[str],
    project: str,
    template: str,
    measurement: str,
    mdate: str,
    description: str | None,
) -> Dict[str, str]:
    """
    Build the descriptive_data dict in a consistent order for both GUI and headless:
      1) Start with the file's existing headers (base_desc)
      2) Ensure PROJECT/TEMPLATE/MEASUREMENT exist
      3) Set MEASUREMENT_DATE
      4) Insert flags (cmyk/rgb/xyz/lab/spectral) AFTER MEASUREMENT_DATE
      5) Ensure DESCRIPTION (either from file, UI/CLI, or 'NONE') comes after flags
    """
    desc = dict(base_desc)
    desc.setdefault("PROJECT", (project or "NONE").strip() or "NONE")
    desc.setdefault("TEMPLATE", (template or "NONE").strip() or "NONE")
    desc.setdefault("MEASUREMENT", (measurement or "NONE").strip() or "NONE")
    desc["MEASUREMENT_DATE"] = mdate

    flags = detect_value_types_from_keys(keys)
    desc = insert_flags_after_mdate_before_description(desc, flags)

    desc_incoming = (description or "").strip() if description is not None else ""
    if desc_incoming:
        desc["DESCRIPTION"] = desc_incoming
    else:
        desc.setdefault("DESCRIPTION", "NONE")

    return desc


def make_payload(result: ParseResult, descriptive: Dict[str, str]) -> Dict[str, object]:
    """Attach IDs and construct the final JSON payload (shared)."""
    measurement_uuid = str(uuid.uuid4())
    descriptive = dict(descriptive)
    descriptive.setdefault("MEASUREMENT_ID", measurement_uuid)
    descriptive.setdefault("PARSED_DATE", date.today().isoformat())
    return to_json(descriptive, result.rows, measurement_uuid)


def write_output(
    payload: Dict[str, object],
    out_dir: Path,
    base_name: str,
    compact: bool,
    replace: bool,
) -> Path:
    """Shared file writing (sanitize name, auto-increment, honor compact/replace)."""
    clean_name, _modified, _reason = sanitize_filename(base_name)
    out_path = out_dir / clean_name

    if out_path.exists() and not replace:
        out_path = next_available_path(out_path)

    indent = None if compact else 2
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=indent, ensure_ascii=False), encoding="utf-8")
    return out_path


# ----------------------------
# CLI (headless) argument parsing and runner
# ----------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="CGATS → JSON converter with optional GUI (--nogui for headless)"
    )
    parser.add_argument("--nogui", action="store_true", help="Run in headless mode (no Tk GUI)")
    parser.add_argument("-i", "--input", help="Path to CGATS input file")
    parser.add_argument("-o", "--output-dir", default="", help="Directory to write JSON (default: alongside input)")
    parser.add_argument("--project", default="", help="Project name")
    parser.add_argument("--template", default="", help="Template name")
    parser.add_argument("--measurement", default="", help="Measurement name")
    parser.add_argument("--measurement-date", default="", help="YYYY-MM-DD; default=today")
    parser.add_argument("--description", default="", help="Optional description")
    parser.add_argument("--compact", action="store_true", help="Write compact JSON (no spaces)")
    parser.add_argument("--save-as", default="", help="Optional output filename (sanitized); if omitted, derived from input")
    parser.add_argument("--replace", action="store_true", help="Overwrite existing files without auto-incrementing")
    return parser


def run_headless(args: argparse.Namespace) -> int:
    """Perform CGATS→JSON conversion without launching the GUI."""
    if not args.input:
        print("--input is required when using --nogui", file=sys.stderr)
        return 2
    inp = Path(args.input).expanduser().resolve()
    if not inp.exists():
        print(f"Input file not found: {inp}", file=sys.stderr)
        return 2

    out_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else inp.parent
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        print(f"Could not create output directory: {e}", file=sys.stderr)
        return 1

    try:
        text = inp.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        print(f"Could not read input file: {e}", file=sys.stderr)
        return 1

    logger = logging.getLogger("cgats2json.nogui")
    logger.setLevel(logging.INFO)

    try:
        result = parse_cgats_text(text, logger=logger)
    except Exception as e:
        print(f"Failed to parse CGATS file: {e}", file=sys.stderr)
        return 1

    mdate = (args.measurement_date or "").strip() or date.today().isoformat()
    try:
        datetime.strptime(mdate, "%Y-%m-%d")
    except ValueError:
        print("Invalid --measurement-date, expected YYYY-MM-DD", file=sys.stderr)
        return 2

    desc = assemble_descriptive(
        base_desc=result.descriptive,
        keys=result.keys,
        project=args.project or "NONE",
        template=args.template or "NONE",
        measurement=args.measurement or "NONE",
        mdate=mdate,
        description=(args.description or ""),
    )

    payload = make_payload(result, desc)

    if (args.save_as or "").strip():
        base_name = args.save_as.strip()
    else:
        today_str = date.today().isoformat()
        base_name = f"{inp.stem}_{today_str}.json"

    try:
        out_path = write_output(
            payload=payload,
            out_dir=out_dir,
            base_name=base_name,
            compact=bool(args.compact),
            replace=bool(args.replace),
        )
    except Exception as e:
        print(f"Could not write output file: {e}", file=sys.stderr)
        return 1

    print(str(out_path))
    return 0


# ----------------------------
# GUI Application
# ----------------------------

def get_config_dir(app_name: str = "ColorDataMeasurement") -> Path:
    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / app_name
    elif sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / app_name
    else:
        base = os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))
        return Path(base) / app_name


def load_prefs_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_prefs_json(path: Path, prefs: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(prefs, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        print(f"Warning: could not save prefs: {e}", file=sys.stderr)


def init_cross_platform_styles(root: tk.Misc) -> None:
    """Select a theme that respects colors on each OS and define styled buttons + labels."""
    style = ttk.Style(root)

    plat = sys.platform
    if plat.startswith("win"):
        for th in ("vista", "xpnative", "clam", style.theme_use()):
            if th in style.theme_names():
                style.theme_use(th)
                break
    elif plat == "darwin":
        if "clam" in style.theme_names():
            style.theme_use("clam")
    else:
        if "clam" in style.theme_names():
            style.theme_use("clam")

    # Primary (Blue)
    style.configure("Blue.TButton", foreground="white", background="#0074D9", borderwidth=1, focusthickness=0, padding=(10, 6))
    style.map("Blue.TButton", background=[("active", "#005fa3"), ("pressed", "#005fa3"), ("disabled", "#d0d0d0")])

    # Danger (Red)
    style.configure("Red.TButton", foreground="white", background="#DC143C", borderwidth=1, focusthickness=0, padding=(10, 6))
    style.map("Red.TButton", background=[("active", "#B22222"), ("pressed", "#A61B1B"), ("disabled", "#d0d0d0")])

    # Secondary (Yellow)
    try:
        base_font = tkfont.nametofont("TkDefaultFont").copy()
        base_font.configure(weight="bold", size=11)
    except Exception:
        base_font = ("Segoe UI", 11, "bold")
    style.configure("Secondary.TButton", foreground="#000000", background="#FFF066", font=base_font, borderwidth=1, padding=(10, 6))
    style.map("Secondary.TButton", background=[("active", "#FFE440"), ("pressed", "#FFD933"), ("disabled", "#e6e6e6")])

    # Labels
    try:
        base_lbl_font = tkfont.nametofont("TkDefaultFont").copy()
        base_lbl_font.configure(weight="bold")
    except Exception:
        base_lbl_font = ("Segoe UI", 10, "bold")
    NAVY = "#003366"
    style.configure("BoldNavy.TLabel", foreground=NAVY, font=base_lbl_font)
    style.configure("TLabelframe.Label", foreground=NAVY, font=base_lbl_font)
    try:
        header_font = tkfont.nametofont("TkDefaultFont").copy()
        header_font.configure(size=18, weight="bold")
    except Exception:
        header_font = ("Segoe UI", 18, "bold")
    style.configure("HeaderNavy.TLabel", foreground=NAVY, font=header_font)


# ----------------------------
# Button helpers
# ----------------------------

def make_button(parent, text: str, command=None, variant: str = "primary", **pack_kwargs):
    """
    Styled ttk.Button factory.
      variant: "primary" (blue), "danger" (red), "secondary" (yellow)
    Any extra kwargs are passed to .pack().
    """
    style_map = {
        "primary": "Blue.TButton",
        "danger": "Red.TButton",
        "secondary": "Secondary.TButton",
    }
    style = style_map.get(variant.lower(), "Blue.TButton")
    btn = ttk.Button(parent, text=text, command=command, style=style)
    if pack_kwargs:
        btn.pack(**pack_kwargs)
    return btn


def make_primary_button(parent, text: str, command=None, **pack_kwargs):
    """Convenience wrapper for primary (blue) buttons."""
    return make_button(parent, text, command, variant="primary", **pack_kwargs)


def make_danger_button(parent, text: str, command=None, **pack_kwargs):
    """Convenience wrapper for danger (red) buttons."""
    return make_button(parent, text, command, variant="danger", **pack_kwargs)


def make_secondary_button(parent, text: str, command=None, **pack_kwargs):
    """Convenience wrapper for secondary (yellow) buttons."""
    return make_button(parent, text, command, variant="secondary", **pack_kwargs)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Color Data Measurement Processor")
        self.geometry("820x640")
        self.minsize(820, 640)

        # Paths / prefs
        self.startup_dir = Path.cwd()
        self.config_dir = get_config_dir()
        self.prefs_path = self.config_dir / "prefs.json"

        today_str = date.today().isoformat()
        default_output_name = f"Measurement_{today_str}.json"

        # Load prefs
        self._prefs_loaded = load_prefs_json(self.prefs_path)

        # Defaults with prefs overrides
        self.input_path: Path | None = Path(self._prefs_loaded["last_input_path"]) if self._prefs_loaded.get("last_input_path") else None
        self.output_folder: Path = Path(self._prefs_loaded["output_folder"]) if self._prefs_loaded.get("output_folder") else self.startup_dir
        self.output_filename: str = self._prefs_loaded.get("output_filename", default_output_name)
        self.default_output_name: str = default_output_name

        # Logger
        self.logger = logging.getLogger("gui")
        if not self.logger.handlers:
            h = logging.StreamHandler(sys.stdout)
            h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
            self.logger.addHandler(h)
            self.logger.setLevel(logging.INFO)

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    @property
    def output_path(self) -> Path:
        name = self.output_filename.strip() or self.default_output_name
        clean, modified, _ = sanitize_filename(name)
        if modified:
            self.output_filename = clean
            self.filename_var.set(clean)
        return self.output_folder / self.output_filename

    def _build_ui(self):
        outer = ttk.Frame(self, padding=16)
        outer.pack(fill="both", expand=True)

        # Header
        header = ttk.Label(outer, text="Color Data Measurement Processor", style="HeaderNavy.TLabel")
        header.pack(anchor="w", pady=(0, 12))

        # Form grid
        form = ttk.Frame(outer)
        form.pack(fill="x", pady=(0, 12))

        ttk.Label(form, text="Project:", style="BoldNavy.TLabel").grid(row=0, column=0, sticky="e", padx=(0, 8), pady=6)
        self.project_var = tk.StringVar(value=self._prefs_loaded.get("project", ""))
        ttk.Entry(form, textvariable=self.project_var, width=50).grid(row=0, column=1, sticky="we", padx=(0, 8), pady=6)

        ttk.Label(form, text="Template:", style="BoldNavy.TLabel").grid(row=1, column=0, sticky="e", padx=(0, 8), pady=6)
        self.template_var = tk.StringVar(value=self._prefs_loaded.get("template", ""))
        ttk.Entry(form, textvariable=self.template_var, width=50).grid(row=1, column=1, sticky="we", padx=(0, 8), pady=6)

        ttk.Label(form, text="Measurement:", style="BoldNavy.TLabel").grid(row=2, column=0, sticky="e", padx=(0, 8), pady=6)
        self.measurement_var = tk.StringVar(value=self._prefs_loaded.get("measurement", ""))
        ttk.Entry(form, textvariable=self.measurement_var, width=50).grid(row=2, column=1, sticky="we", padx=(0, 8), pady=6)

        ttk.Label(form, text="Measurement Date (YYYY-MM-DD):", style="BoldNavy.TLabel").grid(row=3, column=0, sticky="e", padx=(0, 8), pady=6)
        self.mdate_var = tk.StringVar(value=self._prefs_loaded.get("measurement_date", date.today().isoformat()))
        ttk.Entry(form, textvariable=self.mdate_var, width=20).grid(row=3, column=1, sticky="w", padx=(0, 8), pady=6)

        # Description
        ttk.Label(form, text="Description:", style="BoldNavy.TLabel").grid(row=4, column=0, sticky="e", padx=(0, 8), pady=6)
        self.remember_desc_start = bool(self._prefs_loaded.get("remember_description", False))
        self.desc_var = tk.StringVar(value=(self._prefs_loaded.get("description", "") if self.remember_desc_start else ""))
        ttk.Entry(form, textvariable=self.desc_var, width=50).grid(row=4, column=1, sticky="we", padx=(0, 8), pady=6)
        self.desc_status = ttk.Label(form, text="", style="Note.TLabel")
        self.desc_status.grid(row=4, column=1, sticky="w", padx=(0, 8), pady=(0, 6))
        form.columnconfigure(1, weight=1)

        # Reusable bold italic Navy note style
        try:
            self.note_font = tkfont.nametofont("TkDefaultFont").copy()
            self.note_font.configure(weight="bold", slant="italic")
            self.note_style = ttk.Style(self)
            self.note_style.configure("Note.TLabel", foreground="#001f3f", font=self.note_font)
        except Exception:
            self.note_style = ttk.Style(self)
            try:
                self.note_font = tkfont.nametofont("TkDefaultFont").copy()
                self.note_font.configure(weight="bold", slant="italic")
                self.note_style.configure("Note.TLabel", foreground="#001f3f", font=self.note_font)
            except Exception:
                self.note_style.configure("Note.TLabel", foreground="#001f3f")

        # File selectors
        filebox = ttk.LabelFrame(outer, text="Files", padding=12)
        filebox.pack(fill="x", pady=(0, 12))

        in_row = ttk.Frame(filebox); in_row.pack(fill="x", pady=6)
        ttk.Label(in_row, text="Input CGATS file:", style="BoldNavy.TLabel").pack(side="left")
        self.input_var = tk.StringVar(value=str(self.input_path) if self.input_path else "(none)")
        self.input_label = ttk.Label(in_row, textvariable=self.input_var, justify="left", style="BoldNavy.TLabel")
        self.input_label.pack(side="left", padx=8, fill="x", expand=True)
        make_button(in_row, "Choose...", self.choose_input, variant="secondary", side="right")

        folder_row = ttk.Frame(filebox); folder_row.pack(fill="x", pady=6)
        ttk.Label(folder_row, text="Output folder:", style="BoldNavy.TLabel").pack(side="left")
        self.folder_var = tk.StringVar(value=str(self.output_folder))
        self.folder_label = ttk.Label(folder_row, textvariable=self.folder_var, justify="left", style="BoldNavy.TLabel")
        self.folder_label.pack(side="left", padx=8, fill="x", expand=True)
        make_button(folder_row, "Choose folder...", self.choose_output_folder, variant="secondary", side="right")

        fname_row = ttk.Frame(filebox); fname_row.pack(fill="x", pady=6)
        ttk.Label(fname_row, text="Output filename (.json):", style="BoldNavy.TLabel").pack(side="left")
        self.filename_var = tk.StringVar(value=self.output_filename)
        ttk.Entry(fname_row, textvariable=self.filename_var, width=50).pack(side="left", padx=8, fill="x", expand=True)

        eff_row = ttk.Frame(filebox); eff_row.pack(fill="x", pady=6)
        ttk.Label(eff_row, text="Will save to:", style="BoldNavy.TLabel").pack(side="left")
        self.eff_path_var = tk.StringVar(value=str(self.output_path))
        self.eff_label = ttk.Label(eff_row, textvariable=self.eff_path_var, justify="left", style="BoldNavy.TLabel")
        self.eff_label.pack(side="left", padx=8, fill="x", expand=True)

        def update_wraplength(event=None):
            pad = 24
            for row, label in [(in_row, self.input_label), (folder_row, self.folder_label), (eff_row, self.eff_label)]:
                try:
                    w = max(100, row.winfo_width() - pad)
                    label.configure(wraplength=w)
                except Exception:
                    pass
            self.eff_path_var.set(str(self.output_path))

        in_row.bind("<Configure>", update_wraplength)
        folder_row.bind("<Configure>", update_wraplength)
        eff_row.bind("<Configure>", update_wraplength)
        self.bind("<Configure>", update_wraplength)

        # Options
        opts = ttk.LabelFrame(outer, text="Options", padding=12)
        opts.pack(fill="x", pady=(0, 12))
        self.compact_var = tk.BooleanVar(value=bool(self._prefs_loaded.get("compact", False)))
        ttk.Checkbutton(opts, text="Compact JSON", variable=self.compact_var).pack(anchor="w")

        self.compact_note = ttk.Label(opts, text="Compact JSON removes extra spaces to reduce file size.", style="Note.TLabel")
        def _update_compact_note(*_args):
            try:
                if bool(self.compact_var.get()):
                    try: self.compact_note.pack_forget()
                    except Exception: pass
                    self.compact_note.pack(anchor="w", padx=(24, 0))
                else:
                    self.compact_note.pack_forget()
            except Exception:
                pass
        _update_compact_note()
        try:
            self.compact_var.trace_add("write", lambda *_: _update_compact_note())
        except Exception:
            pass

        self.replace_all_var = tk.BooleanVar(value=False)  # session-only
        ttk.Checkbutton(opts, text="Replace existing files without prompting (this session)", variable=self.replace_all_var).pack(anchor="w")

        self.remember_desc_var = tk.BooleanVar(value=bool(self._prefs_loaded.get("remember_description", False)))
        ttk.Checkbutton(opts, text="Remember the description", variable=self.remember_desc_var).pack(anchor="w")

        # Exit after process option (PERSISTED)
        self.exit_after_process_var = tk.BooleanVar(value=bool(self._prefs_loaded.get("exit_after_process", False)))
        ttk.Checkbutton(
            opts,
            text="Exit program after pressing Process button",
            variable=self.exit_after_process_var
        ).pack(anchor="w")

        # Actions
        actions = ttk.Frame(outer); actions.pack(fill="x", pady=(8, 0))
        init_cross_platform_styles(self)
        self.quit_btn    = make_button(actions, "Quit",    self._on_close, variant="danger",  side="right", padx=(0, 8))
        self.process_btn = make_button(actions, "Process", self.process,   variant="primary", side="right")

        def on_filename_change(*args):
            self.output_filename = self.filename_var.get().strip()
            clean, modified, reason = sanitize_filename(self.output_filename)
            if modified:
                self.output_filename = clean
                self.filename_var.set(clean)
            self.eff_path_var.set(str(self.output_path))
        self.filename_var.trace_add("write", lambda *a: on_filename_change())

        # Shortcuts
        try:
            self.bind_all("<Return>", lambda e: self.process())
            self.bind_all("<Escape>", lambda e: self._on_close())
            self.bind_all("<Command-q>", lambda e: self._on_close())
            self.bind_all("<Control-q>", lambda e: self._on_close())
        except Exception:
            pass

    # File dialogs
    def choose_input(self):
        initial = self.output_folder if self.output_folder.exists() else self.startup_dir
        path = filedialog.askopenfilename(
            title="Select CGATS File",
            initialdir=str(initial),
            filetypes=[("CGATS / Text", "*.txt *.cgats *.cie *.cxf *.txf *.it8 *.itx *.sp"), ("All files", "*.*")]
        )
        if path:
            self.input_path = Path(path)
            self.input_var.set(str(self.input_path))
            today_str = date.today().isoformat()
            suggested = f"{self.input_path.stem}_{today_str}.json"
            clean, modified, _ = sanitize_filename(suggested)
            self.output_filename = clean
            self.filename_var.set(clean)
            if str(self.output_folder) == str(self.startup_dir):
                self.output_folder = self.input_path.parent
                self.folder_var.set(str(self.output_folder))
            self.eff_path_var.set(str(self.output_path))

    def choose_output_folder(self):
        initial = self.output_folder if self.output_folder.exists() else self.startup_dir
        path = filedialog.askdirectory(
            title="Choose Output Folder", initialdir=str(initial), mustexist=True
        )
        if path:
            self.output_folder = Path(path)
            self.folder_var.set(str(self.output_folder))
            self.eff_path_var.set(str(self.output_path))

    # Processing
    def process(self):
        if not self.input_path or not self.input_path.exists():
            messagebox.showerror("Missing input", "Please choose a valid CGATS input file.")
            return

        mdate = self.mdate_var.get().strip()
        if mdate:
            try:
                datetime.strptime(mdate, "%Y-%m-%d")
            except ValueError:
                messagebox.showerror("Invalid date", "Please enter Measurement Date as YYYY-MM-DD.")
                return
        else:
            mdate = date.today().isoformat()

        name = self.filename_var.get().strip()
        clean, modified, reason = sanitize_filename(name)
        if modified:
            self.filename_var.set(clean)
            self.output_filename = clean
            messagebox.showinfo("Filename adjusted", f"Your filename was adjusted to:\n{clean}\n\nReason: {reason}")

        target_path = self.output_path

        # Overwrite handling
        if target_path.exists():
            if self.replace_all_var.get():
                pass
            else:
                overwrite = messagebox.askyesno(
                    "File exists",
                    f"The file already exists:\n{target_path}\n\nDo you want to overwrite it?",
                    icon="warning"
                )
                if not overwrite:
                    new_path = next_available_path(target_path)
                    self.output_filename = new_path.name
                    self.filename_var.set(self.output_filename)
                    target_path = new_path
                    self.eff_path_var.set(str(target_path))

        # Clear Description status
        try:
            self.desc_status.config(text="")
        except Exception:
            pass

        # Read & parse
        try:
            text = self.input_path.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            messagebox.showerror("Read error", f"Could not read input file:\n{e}")
            return

        logger = logging.getLogger("cgats2json.gui")
        logger.setLevel(logging.INFO)

        try:
            result = parse_cgats_text(text, logger=logger)
        except Exception as e:
            messagebox.showerror("Parse error", f"Failed to parse CGATS file:\n{e}")
            return

        # Prefill Description from parsed file if present
        try:
            parsed_desc = (result.descriptive.get("DESCRIPTION") or "").strip()
            if parsed_desc:
                self.desc_var.set(parsed_desc)
                try:
                    self.desc_status.config(text="Description loaded from file")
                except Exception:
                    pass
        except Exception:
            pass

        # Assemble descriptive via shared helper
        desc = assemble_descriptive(
            base_desc=result.descriptive,
            keys=result.keys,
            project=self.project_var.get() or "NONE",
            template=self.template_var.get() or "NONE",
            measurement=self.measurement_var.get() or "NONE",
            mdate=mdate,
            description=self.desc_var.get(),
        )

        # Build payload (shared)
        payload = make_payload(result, desc)

        # Write (shared)
        try:
            out_path = write_output(
                payload=payload,
                out_dir=self.output_folder,
                base_name=self.output_filename,
                compact=bool(self.compact_var.get()),
                replace=bool(self.replace_all_var.get()),
            )
        except Exception as e:
            messagebox.showerror("Write error", f"Could not write output file:\n{e}")
            return

        # Save prefs after successful process — includes exit_after_process
        prefs = {
            "project": self.project_var.get(),
            "template": self.template_var.get(),
            "measurement": self.measurement_var.get(),
            "measurement_date": self.mdate_var.get(),
            "last_input_path": str(self.input_path) if self.input_path else "",
            "output_folder": str(self.output_folder),
            "output_filename": self.output_filename,
            "compact": bool(self.compact_var.get()),
            "remember_description": bool(self.remember_desc_var.get()),
            "exit_after_process": bool(self.exit_after_process_var.get()),
        }
        if prefs["remember_description"]:
            prefs["description"] = self.desc_var.get()
        else:
            prefs.pop("description", None)
        save_prefs_json(self.prefs_path, prefs)

        # If selected, exit immediately after processing (no "Done" dialog)
        if self.exit_after_process_var.get():
            self._on_close()
            return

        messagebox.showinfo("Done", f"Wrote JSON to:\n{out_path}")

    def _on_close(self):
        # Save current UI state as prefs on exit (best-effort) — includes exit_after_process
        prefs = {
            "project": self.project_var.get(),
            "template": self.template_var.get(),
            "measurement": self.measurement_var.get(),
            "measurement_date": self.mdate_var.get(),
            "last_input_path": str(self.input_path) if self.input_path else "",
            "output_folder": str(self.output_folder),
            "output_filename": self.output_filename,
            "compact": bool(self.compact_var.get()),
            "remember_description": bool(self.remember_desc_var.get()),
            "exit_after_process": bool(self.exit_after_process_var.get()),
        }
        if prefs["remember_description"]:
            prefs["description"] = self.desc_var.get()
        else:
            prefs.pop("description", None)
        save_prefs_json(self.prefs_path, prefs)
        self.destroy()


def main(argv: list[str] | None = None):
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.nogui:
        code = run_headless(args)
        sys.exit(code)

    # GUI path
    try:
        root = App()
        root.mainloop()
    except tk.TclError as e:
        print("Failed to start GUI:", e, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()