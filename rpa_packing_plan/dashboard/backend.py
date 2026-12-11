"""RPA Packing Plan - backend (job queue, runner, Excel transform, health checks).

No web framework in here: dashboard/app.py (Flask) and packing_plan_page.py (Streamlit) both sit on top of it.

Wraps main.py: every Excel row becomes one job, jobs run one at a time in a
background worker, each as `python main.py --po .. --pkg .. [--nw ..] [--gw ..] [--plan ..]`.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import socket
import uuid
import webbrowser
from datetime import datetime
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.utils import column_index_from_string, get_column_letter
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

HERE = Path(__file__).resolve().parent
import importlib.util as _ilu  # noqa: E402


def _load_sibling(mod_name: str, file_name: str):
    """Load transform.py / ai_helper.py under a private name, so a transform.py somewhere else on sys.path cannot clash."""
    spec = _ilu.spec_from_file_location(mod_name, HERE / file_name)
    mod = _ilu.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


tf = _load_sibling("pk_transform", "transform.py")
ai = _load_sibling("pk_ai_helper", "ai_helper.py")
ROOT = HERE.parent
DATA = HERE / "data"
JOB_LOGS = DATA / "job_logs"
JOB_CARTONS = DATA / "job_cartons"  # one JSON per job: the cartons the bot must pack
UPLOADS = DATA / "uploads"
for d in (DATA, JOB_LOGS, JOB_CARTONS, UPLOADS):
    d.mkdir(parents=True, exist_ok=True)

DB_FILE = DATA / "dashboard.db"
SETTINGS_FILE = DATA / "settings.json"
PORT = int(os.getenv("DASH_PORT", "5055"))
# Server use: keep 127.0.0.1 (reach it through an SSH tunnel / Tailscale). The dashboard has NO login, so never
# set DASH_HOST=0.0.0.0 on a public machine.
HOST = os.getenv("DASH_HOST", "127.0.0.1")
# Testing hook: replaces "python main.py" (arguments are still appended).
RPA_CMD_OVERRIDE = os.getenv("DASH_RPA_CMD", "")
# Loop mode (default): ONE rpa_worker.py process keeps the browser open and runs invoice after invoice, each
# starting again at Step 2 (no browser restart / login in between). Set DASH_LOOP=0 to run one main.py per invoice.
LOOP_MODE = os.getenv("DASH_LOOP", "1") != "0" and not RPA_CMD_OVERRIDE
WORKER_OVERRIDE = os.getenv("DASH_WORKER_CMD", "")  # testing hook: replaces "python rpa_worker.py"

# On a server without a display set DASH_DEFAULT_HEADLESS=1 (a visible Chromium cannot start there).
DEFAULT_SETTINGS = {"headless": os.getenv("DASH_DEFAULT_HEADLESS", "0").strip().lower() in {"1", "true", "yes", "y"}, "stop_on_fail": False, "fresh_login": False, "speed_check": True, "rerun_failed": True,
                    "split_run": False,  # split_run: an invoice with > 100 POs runs as 2 loops (rpa_worker.py)
                    "validate_approve": False}  # after Preview: click Validate, then Approve (steps/validate_approve.py)
# The Streamlit page enables the "Validate and Approve" option only when this is True. main.py (one process per invoice,
# DASH_LOOP=0) supports it. The loop worker (rpa_worker.py) must read "validate_approve" from the job line first.
SUPPORTS_VALIDATE_APPROVE = not LOOP_MODE
TOTAL_STEPS = 5 if LOOP_MODE else 4  # Login, Find order/Navigate, Order selection, Item Packing (+ Preview in loop mode)

# --------------------------------------------------------------------------- bot dependencies
# main.py needs these packages in the SAME Python that runs this dashboard (sys.executable).
# import name -> pip name
BOT_DEPS = {"rich": "rich", "playwright": "playwright", "dotenv": "python-dotenv"}
_deps_ok = False


def missing_bot_deps() -> list[str]:
    import importlib.util
    return [pip for mod, pip in BOT_DEPS.items() if importlib.util.find_spec(mod) is None]


def ensure_bot_deps(log=print) -> bool:
    """Install any missing bot package into the current interpreter. Returns True when all are present."""
    global _deps_ok
    if _deps_ok:
        return True
    miss = missing_bot_deps()
    if not miss:
        _deps_ok = True
        return True
    log(f"[dashboard] Missing Python packages: {', '.join(miss)} - installing into {sys.executable} ...")
    req = ROOT / "requirements.txt"
    cmd = [sys.executable, "-m", "pip", "install", "-r", str(req)] if req.exists() else \
        [sys.executable, "-m", "pip", "install", *miss]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
        for ln in (r.stdout + r.stderr).strip().splitlines()[-15:]:
            log("[pip] " + ln)
    except Exception as e:  # noqa: BLE001
        log(f"[dashboard] pip install failed to start: {e}")
    import importlib
    importlib.invalidate_caches()
    miss = missing_bot_deps()
    if miss:
        log(f"[dashboard] Still missing: {', '.join(miss)}. Run manually:  \"{sys.executable}\" -m pip install -r requirements.txt")
        return False
    if "playwright" in BOT_DEPS and not (os.getenv("PLAYWRIGHT_BROWSERS_PATH") or "").strip():
        log("[dashboard] Tip: if the browser does not open, run:  \"%s\" -m playwright install chromium" % sys.executable)
    _deps_ok = True
    return True


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


# --------------------------------------------------------------------------- timing
# phase key -> label, in the order they happen. The bot logs  "TIMING <key>=1.23s"  for each one.
PHASES = [
    ("order_selection", "Order selection (PO > Search > Add Orders > Next > Next)"),
    ("grid_page", "Item Packing page"),
    ("grid_rows", "PO rows in grid"),
    ("tick_po", "Tick PO rows"),
    ("pkg_plan_weights", "Pkg > Plan > Weights > UPDATE"),
    ("validate", "Validate (Nexus)"),
    ("approve", "Approve (Nexus)"),
    ("total", "Whole job"),
]
TIMING_RE = re.compile(r"TIMING\s+(\w+)=([\d.]+)s")
PO_LIMIT = 4  # <= 4 PO in a carton = "small", > 4 = "large"


def po_count(po: str) -> int:
    return len([p for p in (po or "").split(",") if p.strip()])


def po_group(po: str) -> str:
    return "le4" if po_count(po) <= PO_LIMIT else "gt4"


def load_timings(raw) -> dict:
    try:
        return {k: float(v) for k, v in json.loads(raw or "{}").items()}
    except Exception:
        return {}


def timing_summary() -> dict:
    """Average / max seconds per phase, split into cartons with <=4 PO and >4 PO."""
    groups = {"le4": {"label": f"{PO_LIMIT} PO or fewer", "jobs": 0, "vals": {}},
              "gt4": {"label": f"More than {PO_LIMIT} PO", "jobs": 0, "vals": {}}}
    for j in q("SELECT po, timings FROM jobs WHERE timings IS NOT NULL AND timings != ''"):
        t = load_timings(j["timings"])
        if not t:
            continue
        g = groups[po_group(j["po"])]
        g["jobs"] += 1
        for k, v in t.items():
            g["vals"].setdefault(k, []).append(v)
    out = {}
    for key, g in groups.items():
        out[key] = {"label": g["label"], "jobs": g["jobs"], "phases": {
            k: {"n": len(v), "avg": round(sum(v) / len(v), 1), "max": round(max(v), 1)} for k, v in g["vals"].items()}}
    return out


# --------------------------------------------------------------------------- storage
_db_lock = threading.RLock()
_db = sqlite3.connect(DB_FILE, check_same_thread=False)
_db.row_factory = sqlite3.Row
try:  # WAL: readers never block the writer and a crash cannot leave a half-written database
    _db.execute("PRAGMA journal_mode=WAL")
    _db.execute("PRAGMA busy_timeout=5000")
except sqlite3.OperationalError:
    pass
_db.execute(
    """CREATE TABLE IF NOT EXISTS jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch TEXT, source TEXT, row_no INTEGER,
        po TEXT, pkg TEXT, nw TEXT, gw TEXT, plan TEXT,
        status TEXT NOT NULL DEFAULT 'queued',
        message TEXT DEFAULT '', attempts INTEGER DEFAULT 0,
        created TEXT, started TEXT, finished TEXT, shot TEXT DEFAULT ''
    )"""
)
for _col, _typ in (("invoice", "TEXT"), ("carton", "TEXT"), ("only", "INTEGER DEFAULT 0"), ("timings", "TEXT DEFAULT ''"), ("cartons", "TEXT DEFAULT ''"), ("customer", "TEXT DEFAULT ''"), ("country", "TEXT DEFAULT ''")):
    try:
        _db.execute(f"ALTER TABLE jobs ADD COLUMN {_col} {_typ}")
    except sqlite3.OperationalError:
        pass  # already there
_db.commit()


def q(sql: str, args: tuple = ()):  # read
    with _db_lock:
        return [dict(r) for r in _db.execute(sql, args).fetchall()]


def x(sql: str, args: tuple = ()) -> int:  # write
    with _db_lock:
        cur = _db.execute(sql, args)
        _db.commit()
        return cur.lastrowid


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def load_settings() -> dict:
    try:
        return {**DEFAULT_SETTINGS, **json.loads(SETTINGS_FILE.read_text("utf-8"))}
    except Exception:
        return dict(DEFAULT_SETTINGS)


def save_settings(s: dict) -> dict:
    clean = {k: bool(s.get(k, DEFAULT_SETTINGS[k])) for k in DEFAULT_SETTINGS}
    SETTINGS_FILE.write_text(json.dumps(clean, indent=2), "utf-8")
    return clean


# --------------------------------------------------------------------------- validation
_DIMS = re.compile(r"^\s*\d+(\.\d+)?\s*[xX×*]\s*\d+(\.\d+)?\s*[xX×*]\s*\d+(\.\d+)?\s*(cm|m)?\s*$", re.I)
_CODE = re.compile(r"^[A-Za-z]{2,}\d+[A-Za-z0-9\-]*$")
DEFAULT_NW, DEFAULT_GW = Decimal("0.2"), Decimal("0.8")


def clean_cell(v) -> str:
    """Excel cells -> tidy strings (4502361398.0 -> '4502361398')."""
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def validate(po: str, pkg: str, nw: str, gw: str, plan: str) -> str:
    """Return an error message, or '' when the row is OK."""
    pos = [p for p in re.split(r"[,\s;]+", po) if p]
    if not pos:
        return "PO number is empty"
    for p in pos:
        if not p.isdigit() or not 6 <= len(p) <= 15:
            return f"PO '{p}' should be digits only (6-15 digits)"
    if not pkg:
        return "Pkg Code is empty"
    if not (_CODE.match(pkg) or _DIMS.match(pkg)):
        return f"Pkg Code '{pkg}' must be a code like TAC52 or a size like 40x28x20 cm"
    try:
        n = Decimal(nw) if nw else DEFAULT_NW
        g = Decimal(gw) if gw else DEFAULT_GW
    except InvalidOperation:
        return "Net / Gross weight must be numbers"
    if n <= 0:
        return "Net weight must be bigger than 0"
    if g <= n:
        return f"Gross weight ({g}) must be bigger than net weight ({n})"
    if plan and not plan.isdigit():
        return f"Plan/Shipment '{plan}' should be digits only"
    return ""


def _fnum(d: Decimal) -> str:
    return format(d.normalize(), "f")


# ---- split run (queue time): an invoice with MORE than SPLIT_ABOVE_POS unique POs becomes 2 jobs ---------------
SPLIT_ABOVE_POS = 100
PART_RE = re.compile(r" \[(\d)/2\]$")          # "SC260530 [1/2]"  /  "SC260530 [2/2]"


def split_note(out: dict) -> str:
    """One line for the 'Queued ...' message: tells whether the >100 PO invoices were split."""
    if not out.get("big"):
        return ""
    if out["split"]:
        return f" - {out['split']} invoice(s) with more than 100 POs split into 2 runs"
    if not out.get("split_on"):
        return f" - {out['big']} invoice(s) have more than 100 POs but Split run is OFF (tick it, then queue again)"
    return f" - {out['big']} invoice(s) have more than 100 POs but could not be split (cartons share POs)"


def base_invoice(inv: str) -> str:
    """'SC260530 [2/2]' -> 'SC260530'."""
    return PART_RE.sub("", inv or "")


def lines_to_text(lines) -> str:
    """{'4502480858': ['10','20']} -> '4502480858:10+20' (several POs separated by ';'). Strings pass through."""
    if not lines:
        return ""
    if isinstance(lines, str):
        return lines.strip()
    return ";".join(f"{po}:{'+'.join(str(x) for x in ls)}" for po, ls in dict(lines).items() if ls)


def text_to_lines(text) -> dict:
    """'4502480858:10+20+30;4502480859:10' -> {'4502480858': ['10','20','30'], '4502480859': ['10']} (dict passes through)."""
    if not text:
        return {}
    if isinstance(text, dict):
        return {str(po): [str(x) for x in ls] for po, ls in text.items() if ls}
    out = {}
    for part in re.split(r"[;\s]+", str(text).strip()):
        if ":" in part:
            po, ls = part.split(":", 1)
            nums = [re.sub(r"\D", "", x).lstrip("0") or "0" for x in re.split(r"[+,|]+", ls) if re.sub(r"\D", "", x)]
            if po.strip() and nums:
                out[po.strip()] = nums
    return out


def split_po_errors(cartons: list[dict]) -> list[str]:
    """A PO that sits in 2+ cartons of ONE invoice must have its PO lines in EVERY one of those cartons, and a line
    may be in one carton only. Otherwise the bot cannot tell the cartons apart and would tick the whole PO.
    Checked at queue time, so the problem shows on the dashboard instead of half way through a run."""
    count = Counter(p for c in cartons for p in set(c["pos"]))
    norm = lambda v: str(v).strip().lstrip("0") or "0"
    missing: dict[str, list] = {}
    over: list[str] = []
    used: dict[str, dict[str, str]] = {}
    for c in cartons:
        ln = c.get("lines") or {}
        for p in sorted(set(c["pos"])):
            if count[p] < 2:
                continue
            if not ln.get(p):
                missing.setdefault(p, []).append(str(c["no"]))
                continue
            for v in sorted({norm(x) for x in ln[p]}, key=int):
                prev = used.setdefault(p, {}).get(v)
                if prev is not None:
                    over.append(f"PO {p} line {v} is in carton {prev} and carton {c['no']}")
                used[p][v] = c["no"]
    errs: list[str] = []
    if missing:
        errs.append("PO lines missing for " + "; ".join(f"{p} (carton {', '.join(n)})" for p, n in missing.items())
                    + " - PO in 2+ cartons needs its lines (queue the packing plan again; 'PO Line Item' column)")
    return errs + over


def split_cartons_two(cartons: list[dict]) -> list[list[dict]]:
    """EXACTLY 2 parts, as even as possible by unique POs. A carton is never cut; cartons that share a PO
    (directly or through a chain) are glued into one block that stays in one part. Returns [] if it cannot be split."""
    n = len(cartons)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    owner: dict[str, int] = {}
    for i, c in enumerate(cartons):
        for p in c["pos"]:
            if p in owner:
                parent[find(i)] = find(owner[p])
            else:
                owner[p] = i
    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    blocks = sorted(groups.values(), key=lambda bl: bl[0])
    if len(blocks) < 2:
        return []
    sizes = [len({p for i in bl for p in cartons[i]["pos"]}) for bl in blocks]
    total, run, best = sum(sizes), 0, None
    for k in range(1, len(blocks)):
        run += sizes[k - 1]
        diff = abs(total - 2 * run)
        if best is None or diff < best[0]:
            best = (diff, k)
    k = best[1]
    first = sorted(i for bl in blocks[:k] for i in bl)
    second = sorted(i for bl in blocks[k:] for i in bl)
    return [[cartons[i] for i in first], [cartons[i] for i in second]]


def insert_jobs(rows: list[dict], batch: str, source: str) -> dict:
    """rows = one dict per CARTON (po list, pkg, nw, gw, optional invoice / carton / qty).
    One JOB is made per invoice (all its cartons, in order). Rows without an invoice become one
    single-carton job each. A job with any bad carton is stored as 'invalid' with the reason, because
    the bot ends an invoice with Preview and must never do that on a half-packed invoice."""
    act = q("SELECT po,invoice FROM jobs WHERE status IN ('queued','running')")
    active = {base_invoice(r["invoice"]) or r["po"] for r in act}
    groups: dict[str, list[dict]] = {}
    for i, r in enumerate(rows):
        groups.setdefault(r.get("invoice") or f"\0{i}", []).append(r)
    seen: set[str] = set()
    added = bad = n_cartons = n_split = 0
    split_on = bool(load_settings().get("split_run", False))
    n_big = 0   # invoices with more than 100 POs
    for key, g in groups.items():
        inv = "" if key.startswith("\0") else key
        cartons, errs = [], []
        for i, r in enumerate(g, 1):
            no = (r.get("carton") or "").strip() or str(i)
            e = validate(r["po"], r["pkg"], r["nw"], r["gw"], "")
            if e:
                errs.append(f"Carton {no}: {e}")
            cartons.append({
                "no": no, "pos": [p for p in re.split(r"[,\s;]+", r["po"]) if p], "pkg": r["pkg"].strip(),
                "nw": r["nw"] or _fnum(DEFAULT_NW), "gw": r["gw"] or _fnum(DEFAULT_GW), "qty": r.get("qty", ""),
            })
            ln = text_to_lines(r.get("lines"))      # PO lines of a PO that is split over 2+ cartons (optional)
            if ln:
                stray = [p for p in ln if p not in cartons[-1]["pos"]]
                if stray:
                    errs.append(f"Carton {no}: PO lines given for {', '.join(stray)}, which is not a PO of this carton")
                else:
                    cartons[-1]["lines"] = ln
        errs += split_po_errors(cartons)   # split PO without (or with overlapping) PO lines -> invalid, never tick all
        pos = list(dict.fromkeys(p for c in cartons for p in c["pos"]))
        customer = ", ".join(dict.fromkeys(v for v in (clean_cell(r.get("customer")) for r in g) if v))
        country = ", ".join(dict.fromkeys(v.upper() for v in (clean_cell(r.get("country")) for r in g) if v))
        dup = inv or ",".join(pos)
        if not errs and (dup in active or dup in seen):
            errs.append("Duplicate - " + (f"invoice {inv}" if inv else "this PO") + " is already in the queue")

        # Options > "Split run": more than 100 unique POs -> 2 queue rows; part 2 only starts after part 1 is DONE.
        parts, labels = [cartons], [inv]
        if inv and not errs and len(pos) > SPLIT_ABOVE_POS:
            n_big += 1
            if split_on:
                halves = split_cartons_two(cartons)
                if halves:
                    parts, labels = halves, [f"{inv} [1/2]", f"{inv} [2/2]"]
                    n_split += 1
        for pi, (part, label) in enumerate(zip(parts, labels), 1):
            ppos = list(dict.fromkeys(p for c in part for p in c["pos"]))
            try:
                nw_sum = _fnum(sum((Decimal(c["nw"]) for c in part), Decimal(0)))
                gw_sum = _fnum(sum((Decimal(c["gw"]) for c in part), Decimal(0)))
            except InvalidOperation:
                nw_sum = gw_sum = ""
            cnt = Counter(c["pkg"] for c in part)
            pkg = ", ".join(f"{k} x{v}" if v > 1 else k for k, v in cnt.items())
            msg = "; ".join(errs)[:500]
            if not errs and len(parts) == 2 and pi == 2:
                msg = "Waits for part 1 to finish"
            x(
                "INSERT INTO jobs (batch,source,row_no,po,pkg,nw,gw,plan,invoice,carton,only,cartons,customer,country,status,message,created) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (batch, source, g[0].get("row_no"), ",".join(ppos), pkg, nw_sum, gw_sum, "", label, f"{len(part)} ctn", 0,
                 json.dumps(part), customer, country, "invalid" if errs else "queued", msg, now()),
            )
            if not errs:
                added += 1
                n_cartons += len(part)
        if errs:
            bad += 1
        else:
            seen.add(dup)
    return {"added": added, "invalid": bad, "cartons": n_cartons, "split": n_split, "big": n_big, "split_on": split_on}


# --------------------------------------------------------------------------- excel
COLUMNS = [
    ("invoice", "Invoice No. (optional)", ["invoice", "invoiceno", "invno"]),
    ("carton", "Carton No. (optional)", ["carton", "cartonno", "ctn", "ctnno"]),
    ("po", "PO Number", ["po", "ponumber", "ponumbers", "ponum", "pono", "order", "ordernumber"]),
    ("pkg", "Pkg Code", ["pkgcode", "pkg", "package", "packagecode", "box", "boxsize", "packaging"]),
    ("nw", "Net Weight (kg)", ["netweight", "netweightkg", "nw", "net"]),
    ("gw", "Gross Weight (kg)", ["grossweight", "grossweightkg", "gw", "gross"]),
    ("customer", "Customer Code (optional)", ["customercode", "customer", "customerno", "customernumber", "gpscustomernumber", "gpscustomer"]),
    ("country", "Country (optional)", ["country", "countryname"]),
    ("lines", "PO Lines (optional)", ["polines", "poline"]),
]
for _k, _t, _al in COLUMNS:  # the exact title must always match too
    _al.append(re.sub(r"[^a-z0-9]", "", _t.lower()))


def _norm(h) -> str:
    return re.sub(r"[^a-z0-9]", "", str(h or "").lower())


def build_template(rows: list[dict] | None = None) -> bytes:
    """Blank bot template, or (rows given) the transformed packing plan with info columns."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Packing Plan"
    heads = [(k, t) for k, t, _a in COLUMNS]
    if rows is not None:
        heads += [("qty", "Qty"), ("size", "Carton Size (Excel)"), ("check", "Check")]
    head_fill = PatternFill("solid", fgColor="1F3A5F")
    info_fill = PatternFill("solid", fgColor="6B7280")
    widths = {"po": 38, "check": 60, "plan": 26, "invoice": 16, "size": 20}
    for i, (k, title) in enumerate(heads, 1):
        c = ws.cell(row=1, column=i, value=title)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = info_fill if k in ("qty", "size", "check") else head_fill
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[c.column_letter].width = widths.get(k, 18)
    ws.row_dimensions[1].height = 32
    ws.freeze_panes = "A2"
    col = {k: i for i, (k, _t) in enumerate(heads, 1)}
    last = max(501, len(rows or []) + 1)
    for r in range(2, last + 1):
        for k in ("invoice", "carton", "po", "customer", "lines"):
            ws.cell(row=r, column=col[k]).number_format = "@"  # long numbers / leading zeros (000035) stay text
        for k in ("nw", "gw"):
            ws.cell(row=r, column=col[k]).number_format = "0.0##"
    dv = DataValidation(type="decimal", operator="greaterThan", formula1="0", allow_blank=True,
                        errorTitle="Weight", error="Enter a number bigger than 0, e.g. 0.2")
    dv.add(f"{get_column_letter(col['nw'])}2:{get_column_letter(col['gw'])}{last}")
    ws.add_data_validation(dv)
    bad_font = Font(color="C0352B", bold=True)
    for i, row in enumerate(rows or [], 2):
        for k, _t in heads:
            v = row.get(k, "")
            if k == "lines":
                v = lines_to_text(v)
            if k in ("nw", "gw") and v not in ("", None):
                v = float(v)
            ws.cell(row=i, column=col[k], value=None if v == "" else v)
        if row.get("check", "").startswith("ERROR"):
            ws.cell(row=i, column=col["check"]).font = bad_font

    g = wb.create_sheet("How to fill")
    lines = [
        ("Columns", True),
        ("Invoice No. / Carton No. - optional labels. Rows with the same Invoice No. are the cartons of ONE invoice.", False),
        ("PO Number - required. Digits only. All POs of ONE carton go in the same cell, separated by commas.", False),
        ("One invoice = one robot run: every row with the same Invoice No. is a carton of that invoice, packed in row order, then Preview.", False),
        ("Pkg Code - required. A code such as TAC52, or a box size such as 40x28x20 cm.", False),
        ("Net Weight (kg) - optional, default 0.2. Net Net Weight is always set to the same value.", False),
        ("Gross Weight (kg) - optional, default 0.8. Must be bigger than the net weight.", False),
        ("Customer Code / Country - optional, shown on the dashboard only (copied from 'Gps Customer Number' and 'COUNTRY' of the buyer's packing plan). The robot does not use them.", False),
        ("PO Lines - optional. Only when ONE PO is split over 2+ cartons: the lines of that PO in THIS carton, e.g. 4502480858:10+20+30 "
         "(several POs: 4502480858:10+20;4502480859:30). The robot then ticks those PO lines instead of the whole PO.", False),
        ("", False),
        ("One row = one carton. Rows of the same invoice are packed top to bottom. Empty rows are ignored.", False),
        ("Grey columns (Qty, Carton Size, Check) are information only and are ignored on upload.", False),
    ]
    for i, (t, b) in enumerate(lines, 1):
        g.cell(row=i, column=1, value=t).font = Font(bold=b)
    g.column_dimensions["A"].width = 120
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def parse_excel(raw: bytes) -> tuple[list[dict], str]:
    """-> (rows, error). Looks for the header row in the first 10 rows of the first sheet that has one."""
    try:
        wb = load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
    except Exception as e:  # noqa: BLE001
        return [], f"Could not open the file as .xlsx ({e.__class__.__name__})"
    aliases = {a: k for k, _t, al in COLUMNS for a in al}
    for ws in wb.worksheets:
        rows = list(ws.iter_rows(values_only=True))
        for hi, row in enumerate(rows[:10]):
            colmap = {}
            for ci, h in enumerate(row):
                k = aliases.get(_norm(h))
                if k and k not in colmap.values():
                    colmap[ci] = k
            if "po" in colmap.values() and "pkg" in colmap.values():
                out = []
                for ri, r in enumerate(rows[hi + 1:], start=hi + 2):
                    rec = {k: "" for k, *_ in COLUMNS}
                    for ci, k in colmap.items():
                        if ci < len(r):
                            rec[k] = clean_cell(r[ci])
                    if not any(rec.values()):
                        continue
                    rec["row_no"] = ri
                    out.append(rec)
                if not out:
                    return [], "The template has a header but no data rows"
                return out, ""
    return [], "No header row found. Needs at least the columns 'PO Number' and 'Pkg Code' - download the template."


# --------------------------------------------------------------------------- runner
class Runner:
    """Runs queued jobs one by one in a background thread."""

    def __init__(self):
        self.lock = threading.RLock()
        self.running = False      # worker is allowed to pick the next job
        self.pausing = False      # finish the current job, then hold
        self.stopping = False     # current job is being killed
        self.cur_id: int | None = None
        self.proc: subprocess.Popen | None = None
        self.progress = {"step": 0, "label": "", "sub": "", "pct": 0}
        self.fresh_pending = False
        self.batch_started: str | None = None
        self.batch_failed: list[int] = []   # jobs that failed in this batch (rerun once after the queue is finished)
        self.batch_retried: set[int] = set()
        self.worker: subprocess.Popen | None = None   # loop mode: the persistent bot process
        self.worker_key = None
        threading.Thread(target=self._loop, daemon=True).start()

    # --- controls
    def start(self):
        with self.lock:
            self.pausing = False
            if not self.running:
                self.running = True
                self.fresh_pending = bool(load_settings()["fresh_login"])
                self.batch_started = now()
                self.batch_failed, self.batch_retried = [], set()

    def pause(self):
        with self.lock:
            if self.cur_id is None:
                self.running = False
            else:
                self.pausing = True

    def stop(self):
        with self.lock:
            self.running = False
            self.pausing = False
            if self.proc and self.cur_id is not None:
                self.stopping = True
                self._kill(self.proc)

    @staticmethod
    def _kill(proc: subprocess.Popen):
        try:
            if os.name == "nt":  # also kills the Chromium child processes
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
            else:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def state(self) -> str:
        with self.lock:
            if self.stopping:
                return "stopping"
            if self.cur_id is not None:
                return "pausing" if self.pausing else "running"
            return "ready" if self.running else "idle"

    # --- worker
    def _loop(self):
        while True:
            time.sleep(0.4)
            with self.lock:
                go = self.running and self.cur_id is None
            if not go:
                if self.worker is not None and not self.running and self.cur_id is None:
                    self._close_worker()  # batch over / paused / stopped -> close the browser
                continue
            # Part 2 waits only while its part 1 still EXISTS and is not done (so "Clear done" / removing part 1 never blocks it).
            rows = q("SELECT * FROM jobs WHERE status='queued' AND NOT (invoice LIKE '% [2/2]' AND EXISTS "
                     "(SELECT 1 FROM jobs p WHERE p.batch=jobs.batch AND p.invoice=replace(jobs.invoice,' [2/2]',' [1/2]') "
                     "AND p.status<>'done')) ORDER BY id LIMIT 1")
            if not rows:
                # queue finished: every job that FAILED in this loop gets exactly one more run, now (not right after the failure)
                again = []
                if load_settings().get("rerun_failed", True) and not self.stopping:
                    again = [i for i in self.batch_failed if i not in self.batch_retried
                             and q("SELECT 1 FROM jobs WHERE id=? AND status='failed'", (i,))]
                if again:
                    self.batch_retried.update(again)
                    for i in again:
                        x("UPDATE jobs SET status='queued', message='', finished=NULL WHERE id=?", (i,))
                    continue
                with self.lock:
                    self.running = False
                continue
            try:
                self._run(rows[0])
                if q("SELECT 1 FROM jobs WHERE id=? AND status='failed'", (rows[0]["id"],)) and rows[0]["id"] not in self.batch_failed:
                    self.batch_failed.append(rows[0]["id"])
            except Exception as e:  # noqa: BLE001 - never let the worker thread die
                x("UPDATE jobs SET status='failed', message=?, finished=? WHERE id=?",
                  (f"Dashboard error: {e}", now(), rows[0]["id"]))
            finally:
                with self.lock:
                    self.cur_id = None
                    self.proc = None
                    self.stopping = False
                    if self.pausing:
                        self.running = False
                        self.pausing = False

    def _close_worker(self):
        w, self.worker = self.worker, None
        if w is None:
            return
        try:
            if w.poll() is None:
                try:
                    w.stdin.close()  # worker saves the session and closes the browser
                except Exception:
                    pass
                try:
                    w.wait(timeout=25)
                except Exception:
                    self._kill(w)
        except Exception:
            pass

    def _get_worker(self, headless: bool, fresh: bool, env: dict, kw: dict):
        """The running worker, or a new one (also when headless changed or a fresh login was asked for)."""
        w = self.worker
        if w is not None and w.poll() is None and self.worker_key == headless and not fresh:
            return w
        self._close_worker()
        base = shlex.split(WORKER_OVERRIDE) if WORKER_OVERRIDE else [sys.executable, "-u", str(ROOT / "rpa_worker.py")]
        cmd = base + (["--headless"] if headless else []) + (["--fresh"] if fresh else [])
        w = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             stdin=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", **kw)
        self.worker, self.worker_key = w, headless
        return w

    def _cmd(self, job: dict) -> list[str]:
        s = load_settings()
        base = shlex.split(RPA_CMD_OVERRIDE) if RPA_CMD_OVERRIDE else [sys.executable, "-u", str(ROOT / "main.py")]
        try:
            cartons = json.loads(job.get("cartons") or "[]")
        except Exception:
            cartons = []
        if not cartons:  # job made by an older dashboard: one carton with every PO
            cartons = [{"no": "1", "pos": [p for p in job["po"].split(",") if p], "pkg": job["pkg"],
                        "nw": job["nw"] or _fnum(DEFAULT_NW), "gw": job["gw"] or _fnum(DEFAULT_GW), "qty": ""}]
        cfile = JOB_CARTONS / f"job_{job['id']}.json"
        cfile.write_text(json.dumps(cartons, indent=1), "utf-8")
        cmd = base + ["--flow", "invoice", "--cartons-file", str(cfile)]
        if s["headless"]:
            cmd.append("--headless")
        if self.fresh_pending:
            cmd.append("--fresh")
        if s.get("validate_approve") and SUPPORTS_VALIDATE_APPROVE:
            cmd.append("--validate-approve")
        return cmd

    def _run(self, job: dict):
        jid = job["id"]
        log_path = JOB_LOGS / f"job_{jid}.log"
        log_path.write_text("", "utf-8")
        x("UPDATE jobs SET status='running', started=?, finished=NULL, message='', shot='', timings='', attempts=attempts+1 WHERE id=?",
          (now(), jid))
        with self.lock:
            self.cur_id = jid
            self.stopping = False
            self.progress = {"step": 0, "label": "Starting...", "sub": "", "pct": 1, "carton": ""}
        cmd = self._cmd(job)
        # Make sure rich / playwright / python-dotenv exist in this Python before starting main.py.
        dep_lines: list[str] = []
        if not RPA_CMD_OVERRIDE and not ensure_bot_deps(dep_lines.append):
            with open(log_path, "a", encoding="utf-8") as f:
                f.write("\n".join(dep_lines) + "\n")
            x("UPDATE jobs SET status='failed', message=?, finished=? WHERE id=?",
              ("Missing Python packages (rich/playwright/python-dotenv). See job log.", now(), jid))
            return
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1",
               "COLUMNS": "260", "NO_COLOR": "1", "TERM": "dumb"}
        kw = {"start_new_session": True} if os.name != "nt" else {}
        if LOOP_MODE:
            cfile = cmd[cmd.index("--cartons-file") + 1]
            # Split run is done at queue time (insert_jobs): every job is already one loop, so the worker never splits again.
            job_line = json.dumps({"cartons_file": cfile, "id": jid,
                                   "split_run": False,
                                   "validate_approve": "--validate-approve" in cmd}) + "\n"
            proc = self._get_worker("--headless" in cmd, "--fresh" in cmd, env, kw)
            try:
                proc.stdin.write(job_line)
                proc.stdin.flush()
            except Exception as e:  # noqa: BLE001 - worker died between two invoices: start a new one and retry once
                self.worker = None
                proc = self._get_worker("--headless" in cmd, "--fresh" in cmd, env, kw)
                proc.stdin.write(job_line)
                proc.stdin.flush()
        else:
            proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", **kw)
        with self.lock:
            self.proc = proc
            if self.fresh_pending:
                self.fresh_pending = False
        last_err = ""
        shot = ""
        timings: dict = {}
        t_start = time.monotonic()
        with open(log_path, "a", encoding="utf-8") as f:
            if dep_lines:
                f.write("\n".join(dep_lines) + "\n")
            if LOOP_MODE:
                f.write(f"$ [loop worker - same browser for every invoice] --cartons-file {cmd[cmd.index('--cartons-file') + 1]}\n")
            else:
                f.write(f"$ {' '.join(cmd[2:] if not RPA_CMD_OVERRIDE else cmd)}\n")
            done_ok = None
            for raw in proc.stdout:  # type: ignore[union-attr]
                line = ANSI.sub("", raw.rstrip("\r\n"))
                if LOOP_MODE and line.startswith("@@JOB_DONE"):  # worker finished THIS invoice, stays alive
                    try:
                        res = json.loads(line[len("@@JOB_DONE"):])
                    except Exception:
                        res = {}
                    done_ok = bool(res.get("ok"))
                    if not done_ok and not last_err:
                        last_err = res.get("error", "")
                    break
                f.write(line + "\n")
                f.flush()
                self._progress(line)
                m = TIMING_RE.search(line)
                if m:  # live: show it on the dashboard while the job is still running
                    timings[m.group(1)] = round(timings.get(m.group(1), 0) + float(m.group(2)), 2)  # summed over the cartons
                    x("UPDATE jobs SET timings=? WHERE id=?", (json.dumps(timings), jid))
                m = re.search(r"Attempt \d+ failed:\s*(.*)", line)
                if m:
                    last_err = m.group(1).strip()
                elif not last_err and re.search(r"\bERROR\b", line):
                    last_err = re.sub(r"^.*?ERROR\s+", "", line).strip()
                m = re.search(r"Screenshot saved:\s*(.+\.png)", line)
                if m:
                    shot = m.group(1).strip()
        if LOOP_MODE and done_ok is not None:
            rc = 0 if done_ok else 1
        else:
            rc = proc.wait()
            if LOOP_MODE:  # worker died / was stopped
                self.worker = None
        with self.lock:
            was_stopped = self.stopping
        if was_stopped:
            status, msg = "stopped", "Stopped by user"
        elif rc == 0:
            status, msg = "done", ""
        else:
            status, msg = "failed", last_err or f"Exited with code {rc} - open the log"
            if self.state() != "stopping" and load_settings()["stop_on_fail"]:
                with self.lock:
                    self.pausing = True
        timings["total"] = round(time.monotonic() - t_start, 2)
        x("UPDATE jobs SET status=?, message=?, finished=?, shot=?, timings=? WHERE id=?",
          (status, msg[:500], now(), shot, json.dumps(timings), jid))

    def _progress(self, line: str):
        with self.lock:
            m = re.search(r">>\s*Step\s*(\d+)\s*-\s*(.*)", line)
            c = re.search(r"=== Carton (\d+)/(\d+)", line)
            if m:
                self.progress.update(step=int(m.group(1)), label=m.group(2).strip()[:70], sub="", frac=0)
            elif c:
                self.progress.update(ci=int(c.group(1)), cn=int(c.group(2)), frac=0, sub="",
                                     carton=f"carton {c.group(1)}/{c.group(2)}")
            else:
                k = re.search(r"(?:INFO|WARNING)\s+(\d{1,2})/(\d{1,2})\s+(\S.*)", line)
                if k and self.progress["step"]:
                    a, b = int(k.group(1)), max(int(k.group(2)), 1)
                    self.progress["sub"] = f"{a}/{b} {k.group(3).strip()[:80]}"
                    self.progress["frac"] = min(a / b, 1)
            st = self.progress["step"]
            if st:
                frac = self.progress.get("frac", 0)
                cn = self.progress.get("cn")
                if st == 4 and cn:  # item packing = all cartons
                    frac = (self.progress.get("ci", 1) - 1 + frac) / cn
                self.progress["pct"] = round(min((st - 1 + frac) / TOTAL_STEPS, 0.99) * 100)
            if "All steps completed" in line:
                self.progress["pct"] = 100


runner = Runner()
# Jobs left 'running' by a crashed/closed dashboard can never finish - mark them.
x("UPDATE jobs SET status='stopped', message='Dashboard was closed while this job ran' WHERE status='running'")


# --------------------------------------------------------------------------- api
def job_view(j: dict) -> dict:
    j = dict(j)
    j["has_log"] = (JOB_LOGS / f"job_{j['id']}.log").exists()
    j["has_shot"] = bool(j.get("shot")) and Path(j["shot"]).is_file()
    j.pop("shot", None)
    j["timings"] = load_timings(j.get("timings"))
    try:
        j["cartons"] = json.loads(j.get("cartons") or "[]")
    except Exception:
        j["cartons"] = []
    j["po_count"] = po_count(j["po"])
    j["po_group"] = po_group(j["po"])
    return j


def _env_text() -> str:
    """Text of every .env the bot reads: this folder's, and the parent folder's (the Streamlit app's shared .env)."""
    out = []
    for env in (ROOT.parent / ".env", ROOT / ".env"):
        try:
            if env.exists():
                out.append(env.read_text("utf-8", errors="ignore"))
        except OSError:
            pass
    return "\n".join(out)


def env_status() -> dict:
    env = ROOT / ".env"
    text = _env_text()
    # same names core/config.py accepts; also values that arrive as environment variables (Streamlit secrets)
    has = lambda *ks: any(bool(re.search(rf"^\s*{k}\s*=\s*\S", text, re.M)) or bool((os.getenv(k) or "").strip()) for k in ks)  # noqa: E731
    sess = ROOT / ".session" / "state.json"
    return {
        "env_file": env.exists() or (ROOT.parent / ".env").exists(),
        "credentials": has("NEXUS_USER_3", "NEXUS_USERNAME", "RPA_USERNAME") and has("NEXUS_PASS_3", "NEXUS_PASSWORD", "RPA_PASSWORD"),
        "session_age_min": round((time.time() - sess.stat().st_mtime) / 60) if sess.exists() else None,
        "main_py": (ROOT / "rpa_worker.py").exists() if LOOP_MODE else ((ROOT / "main.py").exists() or bool(RPA_CMD_OVERRIDE)),
    }


# --------------------------------------------------------------------------- bot health
_NET = {"t": 0.0, "ok": None, "host": "", "err": ""}


def _nexus_host() -> str:
    text = _env_text()
    m = re.search(r"^\s*NEXUS_URL\s*=\s*(\S+)", text, re.M)
    from urllib.parse import urlparse
    url = (os.getenv("NEXUS_URL") or "").strip() or (m.group(1).strip("\"'") if m else "https://network.infornexus.com")
    return urlparse(url).hostname or "network.infornexus.com"


def _nexus_reachable() -> tuple[bool, str, str]:
    """TCP connect to the Nexus host (cached 45 s) - no login, nothing is sent."""
    host = _nexus_host()
    if time.time() - _NET["t"] > 45 or _NET["host"] != host:
        try:
            socket.create_connection((host, 443), timeout=3).close()
            _NET.update(ok=True, err="")
        except Exception as e:  # noqa: BLE001
            _NET.update(ok=False, err=e.__class__.__name__)
        _NET.update(t=time.time(), host=host)
    return _NET["ok"], host, _NET["err"]


def _chromium_installed() -> bool:
    # Microsoft Edge (used by default via channel="msedge") counts as an installed browser.
    for pf in (os.getenv("ProgramFiles(x86)"), os.getenv("ProgramFiles")):
        if pf and (Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe").exists():
            return True
    cands = []
    base = os.getenv("PLAYWRIGHT_BROWSERS_PATH", "")
    if base and base != "0":
        cands.append(Path(base))
    if os.getenv("LOCALAPPDATA"):
        cands.append(Path(os.environ["LOCALAPPDATA"]) / "ms-playwright")
    cands += [Path.home() / ".cache" / "ms-playwright", Path.home() / "Library" / "Caches" / "ms-playwright"]
    for c in cands:
        try:
            if c.is_dir() and any(d.name.startswith("chromium") for d in c.iterdir()):
                return True
        except OSError:
            continue
    return False


SPEED: dict = {"last": None}


def _rate_speed(ping, mbps, page_s) -> str:
    """ok / warn / bad from ping (ms), download Mbps and the Nexus page time (s). None = not measured."""
    min_mbps = float(os.getenv("SPEED_MIN_MBPS", "2") or 2)
    max_ping = float(os.getenv("SPEED_MAX_PING_MS", "400") or 400)
    if ping is None:
        return "bad"
    if ping > 2 * max_ping or (mbps is not None and mbps < min_mbps / 4) or (page_s is not None and page_s > 8):
        return "bad"
    if ping > max_ping or (mbps is not None and mbps < min_mbps) or (page_s is not None and page_s > 4):
        return "warn"
    return "ok"


def speed_test() -> dict:
    """Quick internet check (3-10 s): ping to Nexus, loading the Nexus site, and a ~3 MB download. Nothing is logged in."""
    import statistics
    import urllib.error
    import urllib.request
    host = _nexus_host()
    pings = []
    for _ in range(3):
        t = time.perf_counter()
        try:
            socket.create_connection((host, 443), timeout=3).close()
            pings.append((time.perf_counter() - t) * 1000)
        except Exception:  # noqa: BLE001
            pass
    ping = round(statistics.median(pings)) if pings else None

    page_s = None
    if pings:
        t = time.perf_counter()
        try:
            urllib.request.urlopen(urllib.request.Request(f"https://{host}/", headers={"User-Agent": "Mozilla/5.0"}), timeout=8).read(200_000)
            page_s = round(time.perf_counter() - t, 1)
        except urllib.error.HTTPError:
            page_s = round(time.perf_counter() - t, 1)  # the site answered (login redirect etc.) - that counts
        except Exception:  # noqa: BLE001
            page_s = 99.0

    mbps = None
    try:
        resp = urllib.request.urlopen(urllib.request.Request("https://speed.cloudflare.com/__down?bytes=3000000",
                                                             headers={"User-Agent": "Mozilla/5.0"}), timeout=8)
        t, got = time.perf_counter(), 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            got += len(chunk)
        secs = max(time.perf_counter() - t, 0.05)
        mbps = round(got * 8 / 1e6 / secs, 1) if got > 200_000 else None
    except Exception:  # noqa: BLE001
        pass

    state = _rate_speed(ping, mbps, page_s)
    parts = [f"ping {ping} ms" if ping is not None else f"cannot connect to {host}"]
    if mbps is not None:
        parts.append(f"{mbps} Mbps")
    if page_s is not None:
        parts.append(f"Nexus page {page_s} s")
    r = {"state": state, "ping_ms": ping, "mbps": mbps, "page_s": page_s, "host": host,
         "message": " · ".join(parts), "at": now(), "ts": time.time()}
    SPEED["last"] = r
    return r


def health() -> dict:
    """Can the bot run, and is it running well? ok / warn / bad / off (= optional, not set up)."""
    checks: list[dict] = []

    def add(cid, label, state, detail="", hint=""):
        checks.append(dict(id=cid, label=label, state=state, detail=detail, hint=hint))

    miss = missing_bot_deps()
    add("pkgs", "Python packages", "bad" if miss else "ok", ("missing " + ", ".join(miss)) if miss else "rich, playwright, dotenv",
        "Run start_dashboard.bat (installs them)" if miss else "")
    chrome = _chromium_installed()
    add("browser", "Chromium browser", "ok" if chrome else "warn", "installed" if chrome else "not found",
        "" if chrome else "Run: py -m playwright install chromium")
    env = env_status()
    add("env", "Nexus login (.env / secrets)", "ok" if env["credentials"] else "bad", "username + password set" if env["credentials"] else
        (".env missing" if not env["env_file"] else "username / password missing"), "" if env["credentials"] else "Fill NEXUS_USER_3 / NEXUS_PASS_3 in .env (or Streamlit Secrets)")
    add("files", "Bot files", "ok" if env["main_py"] else "bad", "rpa_worker.py" if LOOP_MODE else "main.py",
        "" if env["main_py"] else "The bot script is not in the project folder")
    cmap, cerr = tf.load_carton_map()
    add("cartons", "Carton sizes (TAC)", "bad" if cerr else "ok", cerr or f"{len(cmap)} sizes in config/carton_map.json")
    age = env["session_age_min"]
    add("session", "Saved Nexus session", "ok" if age is not None else "off",
        "none - the bot logs in on Start" if age is None else (f"{age} min old" if age < 90 else f"{round(age / 60)} h old"))
    up, host, err = _nexus_reachable()
    add("net", "Nexus reachable", "ok" if up else "bad", host if up else f"{host} - {err}",
        "" if up else "Check the internet / VPN connection")

    with runner.lock:
        cur, running = runner.cur_id, runner.running
    w = runner.worker
    alive = w is not None and w.poll() is None
    state_txt = f"running job #{cur}" if cur else ("waiting for the next job" if running else "idle - starts with Start")
    add("bot", "Bot", "ok", state_txt + (f" · browser open (pid {w.pid})" if alive else ""))
    if cur:
        lp = JOB_LOGS / f"job_{cur}.log"
        quiet = round(time.time() - lp.stat().st_mtime) if lp.exists() else 0
        add("alive", "Bot activity", "warn" if quiet > 150 else "ok", f"last log line {quiet} s ago",
            "No output for a while - the bot may be stuck on a slow Nexus page. Use Stop now if it does not move." if quiet > 150 else "")
    last = [r["status"] for r in q("SELECT status FROM jobs WHERE status IN ('done','failed') ORDER BY finished DESC, id DESC LIMIT 5")]
    if last:
        bad3 = len(last) >= 3 and all(s == "failed" for s in last[:3])
        add("recent", "Recent jobs", "warn" if bad3 else "ok", f"last {len(last)}: {last.count('done')} done, {last.count('failed')} failed",
            "The last 3 jobs failed - open the log of the newest one (or press AI)." if bad3 else "")
    else:
        add("recent", "Recent jobs", "off", "no job has finished yet")
    sp = SPEED["last"]
    if sp:
        mins = round((time.time() - sp["ts"]) / 60)
        add("speed", "Internet speed", sp["state"], f"{sp['message']} · tested {'just now' if mins < 1 else f'{mins} min ago'}",
            "" if sp["state"] == "ok" else "Slow connection: the bot may time out. Press Speed to test again.")
    else:
        add("speed", "Internet speed", "off", "not tested yet", "It is tested when you press Start (or press Speed).")
    ready, why = ai.status()
    add("ai", "AI Powered Automation", "ok" if ready else "off", "ready" if ready else "not set up (optional)", "" if ready else why)

    order = {"ok": 0, "off": 0, "warn": 1, "bad": 2}
    worst = max((order[c["state"]] for c in checks), default=0)
    return {"overall": ["ok", "warn", "bad"][worst], "checks": checks, "checked_at": now()}


# star-import friendly: app.py (Flask) re-exports every name, including the _private helpers it uses
__all__ = [n for n in list(globals()) if not n.startswith("__")]
