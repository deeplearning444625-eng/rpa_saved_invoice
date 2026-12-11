"""Raw Packing Plan (.xlsx) -> cartons -> bot rows.

Raw layout (from the buyer's packing plan):
  G INV. NO. | H PO Number | AS Ordered Quantity | AU NW./KGS. | AV GW./KGS.
  AW CARTONS SIZE | AX CARTON WEIGHT | AY CARTON NO.
  Optional, shown on the dashboard: "Gps Customer Number" (customer code) and "COUNTRY" (they sit in
  different columns from file to file, so they are found by header only).
Columns are found by their header text; the letters above are only a fallback.
One carton = the rows that share one CARTONS SIZE cell (a merged cell, or a single value on the
first / last row of the group). Every carton becomes one bot job.
"""
from __future__ import annotations

import json
import re
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string, get_column_letter

ROOT = Path(__file__).resolve().parent.parent
CARTON_MAP_FILE = ROOT / "config" / "carton_map.json"

HEADERS = {
    "inv": ["invno", "invoiceno", "invoice"],
    "po": ["ponumber", "pono", "ponum", "po"],
    "qty": ["orderedquantity", "orderedqty", "orderqty", "qty"],
    "nw": ["nwkgs", "nwkg", "netweightkgs", "netweightkg"],
    "gw": ["gwkgs", "gwkg", "grossweightkgs", "grossweightkg"],
    "size": ["cartonssize", "cartonsize", "ctnsize", "cartonsizecm"],
    "cw": ["cartonweight", "cartonsweight", "ctnweight", "cartonswt"],
    "ctn": ["cartonno", "cartonsno", "ctnno"],
    # Optional: the exact "Gps Customer Number" column. A plain "Customer Number" column is a different
    # thing (it holds other codes) and is deliberately NOT matched.
    "cust": ["gpscustomernumber", "gpscustomerno", "gpscustomernum", "gpscustomer", "gpscustno"],
    "country": ["country", "countryname"],
    # Optional: the PO line number ("PO Line Item"). Only needed when one PO is split over 2+ cartons - the robot then
    # ticks the PO LINES of the carton instead of the whole PO. ("PO Line Aggregator" is a different column.)
    "line": ["polineitem", "polineitemno", "polineno", "polinenumber", "lineitem", "poline"],
}
OPTIONAL = ("cust", "country", "line")  # no fallback column letter (it moves between files: O in one, P in another)
FALLBACK_LETTER = {"inv": "G", "po": "H", "qty": "AS", "nw": "AU", "gw": "AV", "size": "AW", "cw": "AX", "ctn": "AY"}
LABEL = {"inv": "INV. NO.", "po": "PO Number", "qty": "Ordered Quantity", "nw": "NW./KGS.", "gw": "GW./KGS.",
         "size": "CARTONS SIZE", "cw": "CARTON WEIGHT", "ctn": "CARTON NO.",
         "cust": "Gps Customer Number", "country": "COUNTRY", "line": "PO Line Item"}
REQUIRED = ("po", "nw", "size")


def _norm(v) -> str:
    return re.sub(r"[^a-z0-9]", "", str(v or "").lower())


def _clean(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def _num(v):
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    try:
        return Decimal(str(v).strip().replace(",", ""))
    except InvalidOperation:
        return None


def _r1(d: Decimal) -> Decimal:  # 5.39 -> 5.4, 6.43 -> 6.4 (round half up to 0.1 kg)
    return d.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def _up1(d: Decimal) -> Decimal:  # 15.165 -> 15.2, 9.1 -> 9.1 (round UP to 0.1 kg; float noise like 9.1000000000000003 is cleaned first)
    return d.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP).quantize(Decimal("0.1"), rounding=ROUND_CEILING)


def _line_no(v) -> str:
    """PO line number as plain digits: '10', 10.0, '00010' -> '10'. '' when the cell has no number."""
    d = re.sub(r"\D", "", _clean(v).split(".")[0])
    return d.lstrip("0") or ("0" if d else "")


def _uniq(values) -> list[str]:
    """Distinct non-empty values, in order of appearance."""
    return list(dict.fromkeys(v for v in values if v))


def _fmt(d: Decimal) -> str:
    return format(d.normalize(), "f")


# --------------------------------------------------------------------------- carton map
def load_carton_map() -> tuple[dict, str]:
    """-> ({(l, w, h): tac}, error)."""
    # normally <project>/config/carton_map.json; also accepted one folder up (next to the Streamlit app)
    path = next((p for p in (CARTON_MAP_FILE, ROOT.parent / "config" / "carton_map.json") if p.exists()), CARTON_MAP_FILE)
    try:
        doc = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return {}, f"carton_map.json is missing - it must be at: {CARTON_MAP_FILE}"
    except Exception as e:  # noqa: BLE001
        return {}, f"config/carton_map.json is not valid JSON ({e})"
    out: dict = {}
    for c in doc.get("cartons", []):
        nums = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", str(c.get("size_cm", "")))]
        if len(nums) == 3 and c.get("tac"):
            out[tuple(nums)] = str(c["tac"]).strip()
    if not out:
        return {}, "config/carton_map.json has no usable cartons (need 'tac' and 'size_cm' like 80x28x20)"
    return out, ""


def size_to_tac(size: str, cmap: dict) -> tuple[str, str]:
    """-> (tac, error)."""
    nums = tuple(float(n) for n in re.findall(r"\d+(?:\.\d+)?", size))
    if len(nums) != 3:
        return "", f"Carton size '{size}' not understood (expected L x W x H, e.g. 80X28X20CM)"
    if nums in cmap:
        return cmap[nums], ""
    for k, tac in cmap.items():
        if sorted(k) == sorted(nums):
            return "", f"'{size}' only matches {tac} in a different order ({'x'.join(f'{n:g}' for n in k)}) - check L/W/H"
    return "", f"No TAC code for '{size}' - add it to config/carton_map.json"


# --------------------------------------------------------------------------- parse
def _fill_defaults(found: dict) -> list[str]:
    notes = []
    for key in HEADERS:
        if key not in found and key in OPTIONAL:
            if key == "line":      # only matters for a PO split over 2+ cartons - that case gives its own error
                continue
            notes.append(f"'{LABEL[key]}' header not found - the dashboard will show it blank")
        elif key not in found:
            letter = FALLBACK_LETTER[key]
            found[key] = column_index_from_string(letter)
            notes.append(f"'{LABEL[key]}' header not found - used column {letter}")
    return notes


def _find_header(wb, override: dict | None = None):
    """-> (ws, header_row, {key: col_index}, notes). `override` = {'sheet','header_row','columns':{key:'H'}} (from AI)."""
    if override:
        try:
            ws = wb[override["sheet"]]
            r = int(override["header_row"])
            found = {k: column_index_from_string(v) for k, v in override["columns"].items() if k in HEADERS}
        except Exception:  # noqa: BLE001
            return None, 0, {}, []
        if "po" in found and ("size" in found or "nw" in found):
            return ws, r, found, _fill_defaults(found)
        return None, 0, {}, []
    for ws in wb.worksheets:
        for r in range(1, min(ws.max_row, 30) + 1):
            found: dict[str, int] = {}
            for c in range(1, min(ws.max_column, 120) + 1):
                n = _norm(ws.cell(row=r, column=c).value)
                if not n:
                    continue
                for key, names in HEADERS.items():
                    if key not in found and n in names:
                        found[key] = c
            if "po" in found and ("size" in found or "nw" in found):
                return ws, r, found, _fill_defaults(found)
    return None, 0, {}, []


def _group_by_size(rows: list[dict]) -> list[list[dict]]:
    """Fallback when there are no subtotal rows: split by the CARTONS SIZE cell (merged block,
    or one value on the first / last row of each carton)."""
    groups: list[list[dict]] = []
    cur: list[dict] | None = None
    cur_key = None
    mode = "first" if rows[0]["size"] else "last"
    for row in rows:
        if row["size_start"] is not None:
            key = ("m", row["size_start"])
            if cur is None or cur_key != key:
                cur = []
                groups.append(cur)
                cur_key = key
            cur.append(row)
            continue
        if cur is not None and cur_key and cur_key[0] == "m":
            cur = None
        if mode == "first":
            if cur is None or row["size"]:
                cur = []
                groups.append(cur)
                cur_key = ("f", row["r"])
            cur.append(row)
        else:
            if cur is None:
                cur = []
                groups.append(cur)
                cur_key = ("l", row["r"])
            cur.append(row)
            if row["size"]:
                cur = None
    return groups


def parse_packing_plan(raw: bytes, mapping: dict | None = None) -> dict:
    try:
        wb = load_workbook(BytesIO(raw), data_only=True)
    except Exception as e:  # noqa: BLE001
        return {"error": f"Could not open the file as .xlsx ({e.__class__.__name__})"}
    ws, hdr, col, notes = _find_header(wb, mapping)
    if ws is None:
        return {"error": "No header row found. The sheet needs columns like 'INV. NO.', 'PO Number', 'NW./KGS.', 'CARTONS SIZE'."}
    cmap, map_err = load_carton_map()

    # merged cells: every cell of a range reads the top-left value; remember where the range starts
    mval: dict = {}
    mstart: dict = {}
    for rng in ws.merged_cells.ranges:
        if rng.max_row == rng.min_row or (rng.max_row - rng.min_row + 1) * (rng.max_col - rng.min_col + 1) > 3000:
            continue
        v = ws.cell(row=rng.min_row, column=rng.min_col).value
        for r in range(rng.min_row, rng.max_row + 1):
            for c in range(rng.min_col, rng.max_col + 1):
                mval[(r, c)] = v
                mstart[(r, c)] = rng.min_row

    def val(r, key):
        c = col.get(key)
        if c is None:  # optional column that is not in this sheet
            return None
        return mval[(r, c)] if (r, c) in mval else ws.cell(row=r, column=c).value

    def once(r, key):  # value counted only on the first row of a merged block (no double counting)
        c = col[key]
        if (r, c) in mval and mstart[(r, c)] != r:
            return None
        return val(r, key)

    # --- 1. read the sheet top to bottom: PO rows and subtotal ("orange") rows -------------------
    seq: list[dict] = []
    last_inv = ""
    for r in range(hdr + 1, ws.max_row + 1):
        po = _clean(val(r, "po"))
        if re.fullmatch(r"\d{6,15}", po):
            inv = _clean(val(r, "inv")) or last_inv
            last_inv = inv
            seq.append({
                "kind": "po", "r": r, "po": po, "inv": inv or "(no invoice)",
                "qty": _num(once(r, "qty")), "nw": _num(once(r, "nw")),
                "size": _clean(val(r, "size")), "size_start": mstart.get((r, col["size"])),
                "gw": _num(val(r, "gw")), "cw": _num(val(r, "cw")),
                "cust": _clean(val(r, "cust")), "country": _clean(val(r, "country")).upper(),
                "line": _line_no(val(r, "line")),
            })
        elif not po:
            nw, qty = _num(once(r, "nw")), _num(once(r, "qty"))
            if nw is not None or qty is not None:  # a totals row: no PO, but numbers
                seq.append({
                    "kind": "sub", "r": r, "inv": last_inv or "(no invoice)", "qty": qty, "nw": nw,
                    "gw": _num(val(r, "gw")), "cw": _num(val(r, "cw")), "size": _clean(val(r, "size")),
                    "ctn": _num(val(r, "ctn")),
                })
    if not any(x["kind"] == "po" for x in seq):
        return {"error": f"No PO rows found under the header (row {hdr}) on sheet '{ws.title}'"}

    # --- 2. cut into cartons: every subtotal row closes the carton above it ------------------------
    segs: dict[str, list[tuple[list[dict], dict | None]]] = {}
    open_rows: dict[str, list[dict]] = {}
    has_sub: dict[str, bool] = {}
    all_po: dict[str, list[dict]] = {}
    for it in seq:
        inv = it["inv"]
        segs.setdefault(inv, [])
        if it["kind"] == "po":
            open_rows.setdefault(inv, []).append(it)
            all_po.setdefault(inv, []).append(it)
        elif open_rows.get(inv):  # subtotal row right after PO rows = end of a carton
            segs[inv].append((open_rows.pop(inv), it))
            has_sub[inv] = True
        # a subtotal row with no PO rows above it is a grand total: ignored
    for inv, rows in open_rows.items():  # PO rows after the last subtotal row
        if rows:
            if has_sub.get(inv):
                notes.append(f"{inv}: {len(rows)} PO row(s) after the last subtotal row were treated as one more carton")
            segs[inv].append((rows, None))
    for inv in list(segs):
        if not has_sub.get(inv):  # no subtotal rows at all: fall back to the carton-size cells
            segs[inv] = [(g, None) for g in _group_by_size(all_po[inv])]
            notes.append(f"{inv}: no subtotal rows found - cartons were split by the CARTONS SIZE cells")

    invoices = []
    total_cartons = 0
    for inv, groups in segs.items():
        cartons = []
        used_no: set[int] = set()
        # A PO that sits in 2+ cartons of this invoice: each of those cartons must tick only ITS PO lines.
        po_cartons: dict[str, set[int]] = {}
        line_owner: dict[tuple, set[int]] = {}
        for gi, (g_, _s) in enumerate(groups):
            for x_ in g_:
                po_cartons.setdefault(x_["po"], set()).add(gi)
                if x_["line"]:
                    line_owner.setdefault((x_["po"], x_["line"]), set()).add(gi)
        split_po = {p_ for p_, s_ in po_cartons.items() if len(s_) > 1}
        for i, (g, sub) in enumerate(groups, 1):
            pos = list(dict.fromkeys(x["po"] for x in g))
            custs, ctrys = _uniq(x["cust"] for x in g), _uniq(x["country"] for x in g)
            errs: list[str] = []
            warns: list[str] = []
            size = next((x["size"] for x in g if x["size"]), "") or (sub["size"] if sub else "")
            nws = [x["nw"] for x in g if x["nw"] is not None]
            nw_rows = sum(nws, Decimal(0)) if nws else None
            nw = nw_rows if nw_rows is not None else (sub["nw"] if sub else None)
            if sub and sub["nw"] is not None and nw_rows is not None and abs(nw_rows - sub["nw"]) > Decimal("0.06"):
                warns.append(f"NW rows add up to {_fmt(nw_rows)} but the subtotal row says {_fmt(sub['nw'])}")
            cw = next((x["cw"] for x in g if x["cw"] is not None), None)
            if cw is None and sub:
                cw = sub["cw"]
            gw_x = sub["gw"] if sub and sub["gw"] is not None else next((x["gw"] for x in g if x["gw"] is not None), None)
            qty = sum((x["qty"] for x in g if x["qty"] is not None), Decimal(0))
            if sub and sub["qty"] is not None and sub["qty"] != qty:
                warns.append(f"Qty rows add up to {_fmt(qty)} but the subtotal row says {_fmt(sub['qty'])}")
            lines: dict[str, list[str]] = {}
            for p_ in pos:
                if p_ not in split_po:
                    continue
                rows_p = [x for x in g if x["po"] == p_]
                if "line" not in col:
                    errs.append(f"PO {p_} is in {len(po_cartons[p_])} cartons but the sheet has no 'PO Line Item' column - "
                                "the robot cannot tell which lines belong to this carton")
                elif any(not x["line"] for x in rows_p):
                    errs.append(f"PO {p_} is in {len(po_cartons[p_])} cartons but some of its rows have no 'PO Line Item' number")
                else:
                    ls = _uniq(x["line"] for x in rows_p)
                    shared = [l_ for l_ in ls if len(line_owner[(p_, l_)]) > 1]
                    if shared:
                        errs.append(f"PO {p_} line {', '.join(shared)} is in more than one carton (a line split by quantity) "
                                    "- not supported")
                    lines[p_] = ls
            tac = ""
            if not size:
                errs.append("No carton size in the Excel")
            elif map_err:
                errs.append(map_err)
            else:
                tac, e = size_to_tac(size, cmap)
                if e:
                    errs.append(e)
            gw = None
            src = ""
            if nw is None or nw <= 0:
                errs.append("No net weights (NW./KGS.) for this carton")
            else:
                calc = _r1(nw + cw) if cw is not None else None
                if gw_x is not None:
                    gw, src = _r1(gw_x), ("subtotal row" if sub and sub["gw"] is not None else "GW column")
                    if calc is not None and abs(gw - calc) > Decimal("0.11"):
                        warns.append(f"GW in Excel {_fmt(gw)} differs from NW + carton weight = {_fmt(calc)}")
                elif calc is not None:
                    gw, src = calc, "NW + carton weight"
                else:
                    errs.append("No gross weight and no carton weight to calculate it")
                nw = _r1(nw)  # NW = the Excel sum, rounded normally to 0.1 kg (NOT up) - AFTER the GW cross-check, which uses the exact sum
                if gw is not None and gw <= nw:
                    errs.append(f"Gross weight {_fmt(gw)} must be bigger than net weight {_fmt(nw)}")
            no = i
            if sub and sub.get("ctn") is not None and sub["ctn"] == int(sub["ctn"]) and int(sub["ctn"]) not in used_no:
                no = int(sub["ctn"])  # carton number printed on the orange row
            used_no.add(no)
            cartons.append({
                "no": no, "pos": pos, "qty": _fmt(qty), "nw": _fmt(nw) if nw is not None else "",
                "gw": _fmt(gw) if gw is not None else "", "gw_src": src, "size": size, "tac": tac,
                "rows": [g[0]["r"], (sub or g[-1])["r"]], "errors": errs, "warnings": warns,
                "customer": ", ".join(custs), "country": ", ".join(ctrys),
                "lines": lines,       # {po: [line, ...]} only for POs split over 2+ cartons, else {}
            })
        total_cartons += len(cartons)
        inv_cust = _uniq(x["cust"] for x in all_po.get(inv, []))
        inv_ctry = _uniq(x["country"] for x in all_po.get(inv, []))
        if len(inv_cust) > 1:
            notes.append(f"{inv}: more than one Gps Customer Number in this invoice ({', '.join(inv_cust)})")
        if len(inv_ctry) > 1:
            notes.append(f"{inv}: more than one COUNTRY in this invoice ({', '.join(inv_ctry)})")
        invoices.append({"invoice": inv, "cartons": cartons, "po_count": len({p for c in cartons for p in c["pos"]}),
                         "customer": ", ".join(inv_cust), "country": ", ".join(inv_ctry)})

    warnings = list(notes)
    if map_err:
        warnings.append(map_err)
    ok = sum(1 for i in invoices for c in i["cartons"] if not c["errors"])
    return {
        "sheet": ws.title, "header_row": hdr,
        "columns": {LABEL[k]: get_column_letter(v) for k, v in col.items()},
        "invoices": invoices, "warnings": warnings,
        "totals": {"invoices": len(invoices), "cartons": total_cartons, "ok": ok, "problems": total_cartons - ok,
                   "invoices_ok": sum(1 for i in invoices if not any(c["errors"] for c in i["cartons"])),
                   "invoices_problem": sum(1 for i in invoices if any(c["errors"] for c in i["cartons"]))},
    }


def to_bot_rows(result: dict, only_ok: bool = False) -> list[dict]:
    """Flatten into rows for build_template() / insert_jobs()."""
    out = []
    for inv in result["invoices"]:
        many = len(inv["cartons"]) > 1
        if only_ok and any(c["errors"] for c in inv["cartons"]):
            continue  # an invoice is only queued when EVERY carton is fine (the bot ends it with Preview)
        for c in inv["cartons"]:
            msgs = [f"ERROR: {e}" for e in c["errors"]] + [f"Note: {w}" for w in c["warnings"]]
            out.append({
                "invoice": inv["invoice"] if inv["invoice"] != "(no invoice)" else "", "carton": str(c["no"]),
                "po": ",".join(c["pos"]), "pkg": c["tac"], "nw": c["nw"], "gw": c["gw"], "plan": "",
                "qty": c["qty"], "size": c["size"], "check": " | ".join(msgs) or "OK",
                "row_no": c["rows"][0], "only": 1 if many else 0,
                "customer": inv.get("customer", ""), "country": inv.get("country", ""),
                "lines": c.get("lines") or {},
            })
    return out
