"""Booking RPA task engine (task list, argument checks, run/stop, Excel batch). Used by app.py (Streamlit)."""
import os, re, subprocess, sys, threading, time
from pathlib import Path

import importlib.util

ROOT = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("booking_textfmt", ROOT / "textfmt.py")
textfmt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(textfmt)
EXTRA_ENV = {}        # set by booking_page.py: login / URL for the booking robot only (does not touch os.environ)
SHOTS = ROOT / "screenshots"
PO = r"\d{6,12}"
DATE = r"\d{4}-\d{2}-\d{2}"


def pos(name, label, rx=None, ph=""):
    return dict(name=name, label=label, kind="pos", rx=rx, ph=ph, required=True)


def opt(name, label, default="", rx=None, ph=""):
    return dict(name=name, label=label, kind="opt", flag="--" + name.replace("_", "-"), default=default, rx=rx, ph=ph)


PLANS = rf"{PO}(\s*,\s*{PO})*"            # one packing plan, or several joined by comma (invoice with 2+ plans)
PLAN = pos("plan_ref", "Packing plan(s), comma separated", PLANS, "609537759987,609537759988")
COMMON = [PLAN, dict(opt("comment", "Comment / invoice", "", None, "Inv number"), required=True),
          dict(opt("date", "Cargo ready date", "", DATE, "2026-10-19"), required=True)]
TASKS = [
    dict(id="login", group="Booking", step="1", title="Log in", script="step1_login.py", params=[],
         desc="Opens Infor Nexus, logs in (or re-activates a timed-out session) and saves the session for the other tasks."),
    dict(id="menu", group="Booking", step="2", title="Open Vendor Booking", script="step2_create_booking.py", params=[],
         desc="CREATE menu, then Vendor Booking - By Packing Plan."),
    dict(id="plan", group="Booking", step="3", title="Select packing plan", script="step3_select_plan.py", params=[PLAN],
         desc="Filters the plan, ticks it, clicks Next and confirms the pop-up."),
    dict(id="ident", group="Booking", step="4", title="Fill Identification", script="step4_identification.py",
         params=COMMON + [opt("load_type", "Shipment load type", "LCL")],
         desc="Runs steps 1-3, then ticks shipper, writes the comment, sets dates and load type and clicks Next."),
    dict(id="items", group="Booking", step="5", title="Edit Items", script="step5_edit_items.py",
         params=COMMON + [opt("load_type", "Shipment load type", "LCL"), opt("invoice", "Invoice text (blank = comment)"), opt("season", "Season", "FW27-SMS"),
                          opt("product", "Product", "WOMEN'S T-SHIRT")],
         desc="Runs steps 1-4, then fills the first PO's Commodity Description."),
    dict(id="fill_all", group="Booking", step="6", title="Fill all POs (Packing Plan)", script="step6_fill_all.py", batch_only=True,
         params=COMMON + [opt("load_type", "Shipment load type", "LCL"), opt("invoice", "Invoice text (blank = comment)"),
                          opt("season", "Season", "FW27-SMS"), dict(opt("jobfile", "PO list file"), required=True),
                          dict(name="no_submit", label="", kind="flag", flag="--no-submit", default=False, hidden=True),
                          dict(name="save_pdf", label="", kind="flag", flag="--save-pdf", default=False, hidden=True)],
         desc="Runs steps 1-4, fills the top PO's Commodity Description (all products joined with /), clicks Preview, then Submit and waits until the status is Active."),
    dict(id="cancel", group="Cancel", step="", title="Cancel bookings", script="step_cancel_booking.py", danger=True,
         params=[pos("po", "PO number", PO, "4502402036"), opt("status", "Status to cancel", "New"),
                 opt("max", "Maximum to cancel", "100", r"\d{1,4}"),
                 dict(name="also_active", label="Also cancel bookings with status Active (optional)", kind="flag",
                      flag="--also-active", default=False),
                 dict(name="also_accepted", label="Also cancel bookings with status Accepted (optional)", kind="flag",
                      flag="--also-accepted", default=False),
                 dict(name="dry_run", label="Dry run (list only, cancel nothing)", kind="flag", flag="--dry-run", default=True),
                 dict(name="yes", label="", kind="flag", flag="--yes", default=False, hidden=True)],
         desc="Finds every booking with this status for the PO (optionally also Active / Accepted), then Preview, Cancel, OK. A real run cannot be undone."),
]
BYID = {t["id"]: t for t in TASKS}
RUNS, LOCK = {}, threading.Lock()


def build_args(task, vals):
    args = []
    for p in task["params"]:
        v = vals.get(p["name"], p.get("default"))
        if p["kind"] == "flag":
            if v: args.append(p["flag"])
            continue
        v = "" if v is None else str(v).strip()
        if not v:
            if p.get("required"): raise ValueError(p["label"] + " is required")
            continue
        if p.get("rx") and not re.fullmatch(p["rx"], v): raise ValueError(p["label"] + " has the wrong format")
        args.append(v if p["kind"] == "pos" else f'{p["flag"]}={v}')
    return args


def pump(run):
    proc, buf = run["proc"], b""
    while True:
        chunk = proc.stdout.read1(4096)
        if not chunk: break
        buf += chunk.replace(b"\r", b"")
        *lines, buf = buf.split(b"\n")
        for l in lines: run["lines"].append(l.decode("utf-8", "replace"))
        rest = buf.decode("utf-8", "replace")
        if re.search(r"Press Enter|Type YES", rest):                     # a prompt waiting for input
            run["lines"].append(rest); buf = b""; run["awaiting"] = True
            if "Press Enter" in rest and run["auto_close"]:
                threading.Timer(2, lambda: send(run, "")).start()
    if buf: run["lines"].append(buf.decode("utf-8", "replace"))
    run["code"] = proc.wait(); run["ended"] = time.time(); run["awaiting"] = False


def send(run, text):
    try:
        run["proc"].stdin.write((text + "\n").encode()); run["proc"].stdin.flush(); run["awaiting"] = False
    except Exception:
        pass


def start(task, vals, headless, auto_close):
    with LOCK:
        if any(r["code"] is None for r in RUNS.values()): raise RuntimeError("A task is already running")
        args = build_args(task, vals)
        env = dict(os.environ, **EXTRA_ENV, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8", HEADLESS="true" if headless else "false")
        kw = dict(creationflags=subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else {}
        proc = subprocess.Popen([sys.executable, "-u", task["script"]] + args, cwd=ROOT, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)
        rid = str(int(time.time() * 1000))
        run = dict(id=rid, task=task["id"], title=task["title"], cmd=" ".join(["python", task["script"]] + args),
                   started=time.time(), ended=None, code=None, lines=[], proc=proc, awaiting=False, auto_close=auto_close)
        RUNS[rid] = run
        threading.Thread(target=pump, args=(run,), daemon=True).start()
        return rid


def stop(run):
    if run["code"] is None:
        if os.name == "nt": subprocess.run(["taskkill", "/F", "/T", "/PID", str(run["proc"].pid)], capture_output=True)
        else: run["proc"].terminate()
        run["lines"].append("--- stopped from the dashboard ---")


def summary(r):
    st = "running" if r["code"] is None else ("done" if r["code"] == 0 else "failed")
    return dict(id=r["id"], task=r["task"], title=r["title"], cmd=r["cmd"], started=r["started"], ended=r["ended"],
                code=r["code"], status=st, awaiting=r["awaiting"])


import io, json, zipfile, datetime as _dt
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as _esc

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
BATCH = {}


def _col(ref):
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group():
        n = n * 26 + ord(ch) - 64
    return n - 1


def read_xlsx(data, index=0):
    """Sheet number `index` (0 = first) of an .xlsx as a list of rows (standard library only); [] if there is no such sheet."""
    z = zipfile.ZipFile(io.BytesIO(data))
    ss = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(NS + "si"):
            ss.append("".join(t.text or "" for t in si.iter(NS + "t")))
    sheets = sorted((n for n in z.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
                    key=lambda n: int(re.findall(r"\d+", n)[0]))
    if index >= len(sheets): return []
    sheet = sheets[index]
    table = []
    for r in ET.fromstring(z.read(sheet)).iter(NS + "row"):
        row = []
        for c in r.iter(NS + "c"):
            i = _col(c.get("r")); row += [""] * (i + 1 - len(row))
            t, v = c.get("t"), c.find(NS + "v")
            if t == "s" and v is not None: val = ss[int(v.text)]
            elif t == "inlineStr": val = "".join(x.text or "" for x in c.iter(NS + "t"))
            else:
                val = v.text if v is not None and v.text else ""
                if t is None and val:
                    try:
                        f = float(val); val = str(int(f)) if f == int(f) else val
                    except ValueError:
                        pass
            row[i] = val
        table.append(row)
    return table


def _norm(s):
    return re.sub(r"[^a-z0-9]+", "_", str(s).lower()).strip("_")


COLS = ["action", "plan_ref", "comment", "date", "load_type", "invoice", "season", "product", "po", "status", "max"]
EXAMPLES = [
    ["booking", "609537759987", "Inv number", "2026-10-19", "LCL", "", "FW27-SMS", "WOMEN'S T-SHIRT", "", "", ""],
    ["cancel", "", "", "", "", "", "", "", "4502402036", "New", "100"],
]


def route(vals):
    a = vals.pop("action", "").strip().lower()
    if a not in ("booking", "cancel"):
        a = "cancel" if vals.get("po") and not vals.get("plan_ref") else "booking"
    task = "cancel" if a == "cancel" else "items"
    names = {p["name"] for p in BYID[task]["params"] if not p.get("hidden")}
    return task, {k: v for k, v in vals.items() if k in names}


def rows_for_master(table):
    """One Excel format for all jobs. Returns (rows, ignored_columns); each row = {task, vals, error?}."""
    alias = {c: c for c in COLS}
    for tid in ("items", "cancel"):
        for p in BYID[tid]["params"]:
            if not p.get("hidden"):
                alias[_norm(p["name"])] = p["name"]; alias[_norm(p["label"].replace("*", ""))] = p["name"]
    alias.update(po_number="po", packing_plan="plan_ref", cargo_ready_date="date", shipment_load_type="load_type")
    head = [alias.get(_norm(h)) for h in table[0]]
    ignored = [str(h) for h, k in zip(table[0], head) if str(h).strip() and not k]
    out = []
    for r in table[1:]:
        vals = {k: str(v).strip() for k, v in zip(head, r) if k and str(v).strip()}
        if not vals: continue
        if re.fullmatch(r"\d{5}", vals.get("date", "")):                      # Excel date serial
            vals["date"] = (_dt.date(1899, 12, 30) + _dt.timedelta(days=int(vals["date"]))).isoformat()
        task, vals = route(vals)
        for p in BYID[task]["params"]:                                          # flag columns (e.g. also_active)
            if p["kind"] == "flag" and p["name"] in vals:
                vals[p["name"]] = vals[p["name"]].strip().lower() in ("y", "yes", "true", "1", "x")
        row = dict(task=task, vals=vals)
        try: build_args(BYID[task], {**({"dry_run": True} if task == "cancel" else {}), **vals})
        except ValueError as e: row["error"] = str(e)
        out.append(row)
    return out, ignored


def make_xlsx():
    """The single Excel template: header row + one booking example + one cancel example."""
    def row(n, vals):
        cells = "".join(f'<c r="{chr(65 + i)}{n}" t="inlineStr"><is><t>{_esc(str(v))}</t></is></c>' for i, v in enumerate(vals))
        return f'<row r="{n}">{cells}</row>'
    sheet = ('<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
             + row(1, COLS) + "".join(row(i + 2, e) for i, e in enumerate(EXAMPLES)) + "</sheetData></worksheet>")
    R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
        z.writestr("_rels/.rels", f'<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="{R}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr("xl/workbook.xml", f'<?xml version="1.0"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="{R}"><sheets><sheet name="Jobs" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", f'<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="{R}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
        z.writestr("xl/worksheets/sheet1.xml", sheet)
    return buf.getvalue()


# ---------------------------------------------------------------- Packing Plan upload (one booking per Inv No.)
JOBS = ROOT / "jobs"


def _iso(v):
    """Excel date serial / yyyy-mm-dd / dd/mm/yyyy -> yyyy-mm-dd (anything else is returned unchanged)."""
    v = str(v).strip()
    if re.fullmatch(r"\d{5}", v):
        return (_dt.date(1899, 12, 30) + _dt.timedelta(days=int(v))).isoformat()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", v)
    if m:
        return "-".join(m.groups())
    m = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", v)       # day first
    return f"{m[3]}-{int(m[2]):02d}-{int(m[1]):02d}" if m else v


def _product(desc):
    """"WOMEN'S T-SHIRT 100%POLYESTER(100%RECYCLED) KNITTED" -> "WOMEN'S T-SHIRT" (the text before the fabric content)."""
    return re.split(r"\s+\d+(?:\.\d+)?\s*%", " ".join(str(desc).split()), maxsplit=1)[0].strip()


def _plan_header(data):
    """Find the sheet + header row that has the 'Inv No.' and 'PO Number' columns -> (table, header_index) or None."""
    for i in range(12):
        table = read_xlsx(data, i)
        if not table:
            return None
        for hi, row in enumerate(table[:15]):
            names = [_norm(x) for x in row]
            if "inv_no" in names and "po_number" in names:
                return table, hi
    return None


def read_packing_plan(data):
    """Packing Plan workbook (one row per PO line; columns Inv No., PO Number, PACKING PLAN, Customer Request Date,
    Season, DESCRIPTION, Ordered Quantity) -> (jobs, error). One job per Inv No., in file order:
    dict(invoice, plan_ref, date, season, pcs, po_map={PO: product text}, notes=[...])."""
    found = _plan_header(data)
    if not found:
        return [], "Could not find the columns 'Inv No.' and 'PO Number' in any sheet of this file."
    table, hi = found
    names = [_norm(x) for x in table[hi]]
    col = {}
    for i, nm in enumerate(names):
        col.setdefault(nm, i)
    qty_i = len(names) - 1 - names[::-1].index("ordered_quantity") if "ordered_quantity" in names else None   # the size-level one

    cust_i = _find_cust_col(names)       # the GPS Customer Number column (000035), NOT the buyer's AA1000xxxx number

    def cell(r, name, idx=None):
        i = col.get(name) if idx is None else idx
        return str(r[i]).strip() if i is not None and i < len(r) else ""

    groups = {}
    for r in table[hi + 1:]:
        inv, po = cell(r, "inv_no"), re.sub(r"\.0$", "", cell(r, "po_number"))
        if not inv or not po:                          # carton sub-total / grand total rows have no Inv No.
            continue
        g = groups.setdefault(inv, dict(invoice=inv, plans=[], dates=[], customers=[], season="", pcs=0, prods={}))
        cust = re.sub(r"\.0$", "", cell(r, "", cust_i))
        if cust and _cust_key(cust) not in [_cust_key(c) for c in g["customers"]]:      # 63 == 000063
            g["customers"].append(cust)
        plan = re.sub(r"\.0$", "", cell(r, "packing_plan"))
        if plan and plan not in g["plans"]:
            g["plans"].append(plan)
        d = _iso(cell(r, "customer_request_date_crd"))
        if d and d not in g["dates"]:
            g["dates"].append(d)
        if not g["season"]:
            g["season"] = f'{cell(r, "season")}-SMS' if cell(r, "season") else ""      # FW27 -> FW27-SMS (Order column is not used)
        try:
            g["pcs"] += int(float(cell(r, "", qty_i))) if qty_i is not None else 0
        except ValueError:
            pass
        prod = _product(cell(r, "description"))
        g["prods"].setdefault(po, [])
        if prod and prod not in g["prods"][po]:
            g["prods"][po].append(prod)

    jobs = []
    for g in groups.values():
        notes = []
        if len(g["plans"]) > 1:
            notes.append(f"{len(g['plans'])} Packing Plans in one booking: " + ",".join(g["plans"]))
        if len(g["dates"]) > 1:
            notes.append("several CRD dates: " + ", ".join(g["dates"]))
        mixed = [po for po, p in g["prods"].items() if len(p) > 1]
        if mixed:
            notes.append(f"{len(mixed)} PO(s) have more than one product text, the first is used (e.g. {mixed[0]})")
        jobs.append(dict(invoice=g["invoice"], customers=g["customers"], plan_ref=",".join(g["plans"]),
                         date=g["dates"][0] if g["dates"] else "", season=g["season"], pcs=g["pcs"],
                         po_map={po: (p[0] if p else "") for po, p in g["prods"].items()}, notes=notes))
    return jobs, ""


_GPS_CUST_COL = re.compile(r"gps_?(customer|cust)(_?(no|number|num|code|id))?")      # 'Gps Customer Number' = consignee sheet no.
_CUST_COL = re.compile(r"customer(_?(no|number|num|code|id))?|cust(_?(no|number|num|code|id))?")   # fallback only


def _find_cust_col(names):
    """Index of the customer-number column. The plan has two: 'Customer Number' (AA10007345, the buyer's own code)
    and 'Gps Customer Number' (000035) - the consignee file is keyed by the GPS one, so that wins."""
    for pat in (_GPS_CUST_COL, _CUST_COL):
        for i, nm in enumerate(names):
            if pat.fullmatch(nm):
                return i
    return None


def _cust_key(v):
    """'000063' / '63' / ' 400412 ' -> '63' / '63' / '400412' (leading zeros do not matter)."""
    d = re.sub(r"\D", "", str(v))
    return str(int(d)) if d else ""


def _clean(v):
    return " ".join(str(v).split()).strip(" ,")          # also folds non-breaking spaces and line breaks


def _all_sheets(data):
    """[(sheet name or '', rows)] of an .xls (needs the xlrd package) or an .xlsx (standard library only)."""
    if data[:4] == b"\xd0\xcf\x11\xe0":                   # old binary .xls
        try:
            import xlrd
        except ImportError:
            raise RuntimeError("Reading .xls needs the xlrd package (pip install xlrd), or save the file as .xlsx first.")
        wb = xlrd.open_workbook(file_contents=data)
        return [(sh.name, [[("" if c is None else str(c)) for c in sh.row_values(i)] for i in range(sh.nrows)])
                for sh in wb.sheets()]
    z = zipfile.ZipFile(io.BytesIO(data))
    n = len([x for x in z.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", x)])
    return [("", read_xlsx(data, i)) for i in range(n)]


def read_consignees(data):
    """Consignee workbook (one sheet per customer; A2 = '( CUSTOMER NO. 000063)', then the address lines, then
    ATTN / TEL / FAX, all of which are kept) -> ({customer key: dict(no, header, address)}, error). header = the "( CUSTOMER NO. ...)" line as written;
    address = every line after the customer number, up to and including FAX, joined by ', '."""
    try:
        sheets = _all_sheets(data)
    except RuntimeError as e:
        return {}, str(e)
    out = {}
    for name, rows in sheets:
        col_a = [_clean(r[0]) if r else "" for r in rows]
        start, no, head = None, "", ""
        for i, t in enumerate(col_a[:8]):
            m = re.search(r"CUSTOMER\s*NO\.?\s*(\d+)", t, re.I)
            if m:
                start, no = i, m.group(1)
                head = re.sub(r"[\r\n\t\xa0]+", " ", str(rows[i][0])).strip()   # the line exactly as in the file
                break
        if start is None:
            no = re.sub(r"\D", "", name)                  # fall back to the sheet name
            start = next((i for i, t in enumerate(col_a) if re.match(r"CONSIGNEE", t, re.I)), -1)
        if not no or not _cust_key(no):
            continue
        lines = []
        for t in col_a[start + 1:]:
            if t:
                lines.append(t)
            if re.match(r"FAX\b", t, re.I):                 # FAX is the last line of the consignee block
                break
        if lines:
            out[_cust_key(no)] = dict(no=no, header=head or f"( CUSTOMER NO. {no})", address=", ".join(lines))
    if not out:
        return {}, "No consignee sheet with '( CUSTOMER NO. ...)' and an address was found in this file."
    return out, ""


def merge_plans(parts):
    """[(file name, jobs)] of several Packing Plan files -> (jobs, notes).
    The same Inv No. in more than one file becomes ONE booking: POs are joined, customers joined, pcs added."""
    out, notes = {}, []
    for fname, jobs in parts:
        for j in jobs:
            inv = j["invoice"]
            if inv not in out:
                out[inv] = dict(j, files=[fname], po_map=dict(j["po_map"]), customers=list(j["customers"]),
                                notes=list(j["notes"]))
                continue
            m = out[inv]
            m["files"].append(fname)
            same = [po for po in j["po_map"] if po in m["po_map"]]
            if same:
                notes.append(f"{inv}: {len(same)} PO(s) are in more than one file (first: {same[0]}) - the first file's "
                             "text is used and the pcs may be counted twice")
            for po, prod in j["po_map"].items():
                if po not in m["po_map"] or (not m["po_map"][po] and prod):
                    m["po_map"][po] = prod
            m["pcs"] += j["pcs"]
            known = {_cust_key(c) for c in m["customers"]}
            for c in j["customers"]:
                if _cust_key(c) not in known:
                    m["customers"].append(c)
                    known.add(_cust_key(c))
            if j["plan_ref"]:                                   # same invoice, other plan(s) in another file -> join with comma
                have = [x for x in m["plan_ref"].split(",") if x]
                m["plan_ref"] = ",".join(have + [x for x in j["plan_ref"].split(",") if x not in have])
            for key, what in (("date", "CRD dates"),):
                if not m[key]:
                    m[key] = j[key]
                elif j[key] and j[key] != m[key]:
                    m["notes"].append(f"several {what}: {m[key]}, {j[key]}")
            if not m["season"]:
                m["season"] = j["season"]
            elif j["season"] and j["season"] != m["season"]:
                notes.append(f"{inv}: the files have different seasons ({m['season']} / {j['season']}) - {m['season']} is used")
            m["notes"] += [n for n in j["notes"] if n not in m["notes"]]
    for m in out.values():
        m["notes"] = list(dict.fromkeys(m["notes"]))
    return list(out.values()), notes


def merge_consignees(parts):
    """[(file name, {customer key: consignee})] -> (merged dict, notes). A customer in two files with a
    different address keeps the first file's address and is reported."""
    out, notes = {}, []
    for fname, cons in parts:
        for k, v in cons.items():
            if k not in out:
                out[k] = dict(v, file=fname)
            elif out[k]["address"] != v["address"]:
                notes.append(f"Customer {v['no']}: {fname} has a different address than {out[k]['file']} - the first is used")
    return out, notes


def booking_comment(job, consignees=None, sep=" ", prefix="INV.NO ", label="Consignee "):
    """Text for the Nexus comment box = Inv No. + consignee address -> (text, problem).
    Without a consignee file the comment is just the Inv No. (the old behaviour)."""
    inv = job["invoice"]
    if not consignees:
        return inv, ""
    cs = job.get("customers") or []
    if not cs:
        return inv, "no GPS Customer Number found in the Packing Plan (expected the column 'Gps Customer Number')"
    if len(cs) > 1:
        return inv, "several GPS Customer Nos.: " + ", ".join(cs)
    c = consignees.get(_cust_key(cs[0]))
    if not c:
        return inv, f"GPS Customer No. {cs[0]} is not in the consignee file"
    return f"{prefix}{inv}{sep}{label}{c['header']}{sep}{c['address']}", ""


def job_problem(job, load_type="LCL", consignees=None):
    """"" when the job can run, else the reason it cannot."""
    several = [n for n in job.get("notes", []) if n.startswith("several")]
    if several:
        return "; ".join(several)
    comment, prob = booking_comment(job, consignees)
    if prob:
        return prob
    job = dict(job, plan_ref=re.sub(r"\s+", "", str(job.get("plan_ref", ""))))
    if not str(job.get("plan_ref", "")).strip():
        return "no Packing Plan number (column PACKING PLAN is empty): type it in the table"
    try:
        build_args(BYID["fill_all"], dict(plan_ref=job["plan_ref"], comment=comment, invoice=job["invoice"], date=job.get("date", ""),
                                          load_type=load_type, season=job.get("season", ""), jobfile="x"))
    except ValueError as e:
        return str(e)
    if not job.get("po_map"):
        return "no PO numbers"
    return ""


def preview_texts(job, fixed_product=""):
    """[(PO, Commodity Description text)] exactly as step6 will type it (textfmt = same code as step5/step6).
    First row = the TOP PO (first row of the table in Nexus): every different product joined with '/'."""
    def text(prod):
        try:
            return textfmt.commodity_text(job["invoice"], job["date"], job.get("season", ""), prod)
        except ValueError:
            return f"INV.NO {job['invoice']} DD:? SEASON:{job.get('season', '')} {prod}"
    prods = {po: (fixed_product.strip() or prod) for po, prod in job["po_map"].items()}
    rows = [("TOP PO (first row in Nexus)", text(textfmt.combine_products(prods.values())))]
    rows += [(po, text(prod)) for po, prod in prods.items()]
    return rows


def plan_rows(jobs, load_type="LCL", fixed_product="", consignees=None, submit=True, save_pdf=False):
    """Write one PO list file per job (jobs/<invoice>_<time>.json) and return batch rows for run_batch.
    fixed_product = one text for every PO; blank = each PO's own DESCRIPTION."""
    JOBS.mkdir(exist_ok=True)
    stamp, rows = int(time.time()), []
    for j in jobs:
        pos = {po: (fixed_product.strip() or prod) for po, prod in j["po_map"].items()}
        empty = [po for po, prod in pos.items() if not prod]
        if empty:
            raise ValueError(f"{j['invoice']}: {len(empty)} PO(s) have no DESCRIPTION text (first: {empty[0]})")
        comment, prob = booking_comment(j, consignees)
        if prob:
            raise ValueError(f"{j['invoice']}: {prob}")
        f = JOBS / (re.sub(r"[^A-Za-z0-9_-]+", "_", j["invoice"]) + f"_{stamp}.json")
        f.write_text(json.dumps(dict(invoice=j["invoice"], comment=comment, plan_ref=re.sub(r"\s+", "", str(j["plan_ref"])), date=j["date"], season=j["season"], pos=pos),
                                ensure_ascii=False, indent=1), encoding="utf-8")
        rows.append(dict(task="fill_all", vals=dict(plan_ref=re.sub(r"\s+", "", str(j["plan_ref"])), comment=comment, invoice=j["invoice"], date=j["date"],
                                                   load_type=load_type.strip() or "LCL", season=j.get("season", ""),
                                                   no_submit=not submit, save_pdf=save_pdf,
                                                   jobfile=f.relative_to(ROOT).as_posix())))
    return rows


def run_batch(b):
    for row in b["rows"]:
        if b["stop"]:
            row["state"] = "skipped"; continue
        row["state"] = "running"
        task = BYID[row["task"]]
        defaults = {"dry_run": b["dry_run"], "yes": not b["dry_run"]} if task.get("danger") else {}
        rid, ok = None, False
        for _ in range(120):
            try: rid = start(task, {**defaults, **row["vals"]}, b["headless"], b["auto_close"]); break
            except RuntimeError: time.sleep(1)
            except ValueError as e: row["error"] = str(e); break
        if rid is None:
            row["state"] = "failed"; row.setdefault("error", "could not start")
        else:
            row["run_id"] = b["current"] = rid
            while RUNS[rid]["code"] is None: time.sleep(0.5)
            ok = RUNS[rid]["code"] == 0; row["state"] = "done" if ok else "failed"
        if not ok and b["stop_on_fail"]: b["stop"] = True
    b["state"] = "stopped" if b["stop"] else "finished"


def start_batch(d):
    if BATCH.get("cur") and BATCH["cur"]["state"] == "running": raise RuntimeError("A batch is already running")
    rows = [dict(task=r["task"], vals=r["vals"], state="waiting") for r in d["rows"] if r["task"] in BYID]
    if not rows: raise ValueError("No rows to run")
    b = dict(rows=rows, dry_run=d.get("dry_run", True), headless=d.get("headless", False), auto_close=d.get("auto_close", True),
             stop_on_fail=d.get("stop_on_fail", True), state="running", stop=False, current=None)
    BATCH["cur"] = b
    threading.Thread(target=run_batch, args=(b,), daemon=True).start()
    return {"ok": True, "rows": len(rows)}


def stop_batch():
    b = BATCH.get("cur")
    if b and b["state"] == "running":
        b["stop"] = True
        if b.get("current") in RUNS: stop(RUNS[b["current"]])


def batch_view():
    b = BATCH.get("cur")
    if not b: return {"rows": [], "state": "none", "current": None}
    return {"state": b["state"], "current": b["current"],
            "rows": [dict(task=r["task"], vals=r["vals"], state=r["state"], run_id=r.get("run_id"), error=r.get("error")) for r in b["rows"]]}
