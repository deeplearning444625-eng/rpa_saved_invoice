"""
AWB Date Editor - change the date printed on DHL / FedEx AWB label PDFs.

Handles the two formats you use:
  DHL    : header "2026-11-30 DCG FW 1.0.0 ...", and "INV.NO SC260505 DD:30-NOV-2026 ..." (page 1 + waybill page,
           including the wrapped "DD:30-" / "NOV-2026 SEASON..." lines)
  FedEx  : "SHIP DATE: 30NOV26" on every page (consignee copy + AWB copies)

The date text is edited INSIDE the PDF (no white box, no re-print), so fonts, barcodes and layout stay exactly
as they were. Barcodes are NOT touched.

Use inside Streamlit:   from awb_date_editor import render_awb_editor ; render_awb_editor()
Use from Python:        from awb_date_editor import change_awb_date
Needs:  pip install pypdf   (pymupdf is optional - only used for the preview images)
"""
import io
import re
import zipfile
from datetime import date, datetime

from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject

MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
_MON_IDX = {m: i + 1 for i, m in enumerate(MONTHS)}

# a PDF text string literal:  ( ... )
_LITERAL = re.compile(rb"\((?:\\.|[^()\\])*\)")

# patterns used to AUTO-DETECT the current date printed on the label
_DETECT = [
    ("iso", re.compile(r"(20\d\d)-(\d\d)-(\d\d)(?=\s+DCG|\s|\)|$)")),              # 2026-11-30 DCG FW ...
    ("dd-mon-yyyy", re.compile(r"DD:(\d\d)-([A-Z]{3})-(20\d\d)")),                # DD:30-NOV-2026
    ("ddmonyy", re.compile(r"SHIP DATE:\s*(\d\d)([A-Z]{3})(\d\d)")),               # SHIP DATE: 30NOV26
]


# ------------------------------------------------------------------ stream walking
def _iter_streams(page):
    """Yield every content stream of a page: page contents + (nested) Form XObjects. Each item is
    (kind, object) where kind is 'page' or 'xobj'."""
    yield "page", page
    seen = set()

    def walk(res):
        if res is None:
            return
        res = res.get_object()
        xo = res.get("/XObject")
        if not xo:
            return
        for _, ref in xo.get_object().items():
            obj = ref.get_object()
            key = id(obj)
            if key in seen or obj.get("/Subtype") != "/Form":
                continue
            seen.add(key)
            yield_list.append(obj)
            walk(obj.get("/Resources"))

    yield_list = []
    walk(page.get("/Resources"))
    for o in yield_list:
        yield "xobj", o


def _stream_bytes(kind, obj):
    if kind == "page":
        c = obj.get_contents()
        return c.get_data() if c is not None else b""
    return obj.get_data()


def _texts(pdf_bytes):
    """All string literals (decoded latin-1) of every stream - used for detection."""
    out = []
    reader = PdfReader(io.BytesIO(pdf_bytes))
    for page in reader.pages:
        for kind, obj in _iter_streams(page):
            for m in _LITERAL.finditer(_stream_bytes(kind, obj)):
                out.append(m.group(0)[1:-1].decode("latin-1"))
    return out


# ------------------------------------------------------------------ detection
def detect_date(pdf_bytes):
    """Return (date, carrier) of the label. date is None when nothing recognisable is found."""
    texts = _texts(pdf_bytes)
    joined = "\n".join(texts)
    carrier = "FedEx" if "SHIP DATE:" in joined or "FEDEX" in joined.upper() else \
        "DHL" if ("DD:" in joined or "WAYBILL" in joined.upper()) else "Unknown"
    for kind, rx in _DETECT:
        for t in texts:
            m = rx.search(t)
            if not m:
                continue
            try:
                if kind == "iso":
                    return date(int(m[1]), int(m[2]), int(m[3])), carrier
                if kind == "dd-mon-yyyy":
                    return date(int(m[3]), _MON_IDX[m[2]], int(m[1])), carrier
                if kind == "ddmonyy":
                    return date(2000 + int(m[3]), _MON_IDX[m[2]], int(m[1])), carrier
            except (ValueError, KeyError):
                continue
    return None, carrier


# ------------------------------------------------------------------ editing
def _tokens(d):
    """Old-date text variants as they appear on the labels (order matters: longest first)."""
    dd, mm, yyyy, yy, mon = f"{d.day:02d}", f"{d.month:02d}", f"{d.year}", f"{d.year % 100:02d}", MONTHS[d.month - 1]
    return [
        (f"{dd}-{mon}-{yyyy}", lambda n: f"{n.day:02d}-{MONTHS[n.month - 1]}-{n.year}"),   # 30-NOV-2026
        (f"{yyyy}-{mm}-{dd}",  lambda n: f"{n.year}-{n.month:02d}-{n.day:02d}"),           # 2026-11-30
        (f"{dd}{mon}{yy}",     lambda n: f"{n.day:02d}{MONTHS[n.month - 1]}{n.year % 100:02d}"),  # 30NOV26
        (f"DD:{dd}-",          lambda n: f"DD:{n.day:02d}-"),                              # wrapped line 1
        (f"{mon}-{yyyy}",      lambda n: f"{MONTHS[n.month - 1]}-{n.year}"),               # wrapped line 2
    ]


def _replace_in_stream(data, old, new):
    count = 0
    toks = _tokens(old)

    def fix(m):
        nonlocal count
        s = m.group(0).decode("latin-1")
        for o, f in toks:
            if o in s:
                count += s.count(o)
                s = s.replace(o, f(new))
        return s.encode("latin-1")

    return _LITERAL.sub(fix, data), count


def change_awb_date(pdf_bytes, new_date, old_date=None):
    """Replace the label date. Returns (new_pdf_bytes, replacements_made, old_date_used).
    old_date=None -> auto-detected from the PDF."""
    if old_date is None:
        old_date, _ = detect_date(pdf_bytes)
    if old_date is None:
        raise ValueError("Could not find a date on this label (not a recognised DHL / FedEx AWB format).")

    reader = PdfReader(io.BytesIO(pdf_bytes))
    writer = PdfWriter(clone_from=reader)
    total = 0
    for page in writer.pages:
        for kind, obj in _iter_streams(page):
            data = _stream_bytes(kind, obj)
            new_data, n = _replace_in_stream(data, old_date, new_date)
            if not n:
                continue
            total += n
            if kind == "page":                                    # replace page /Contents with one clean stream
                st = DecodedStreamObject()
                st.set_data(new_data)
                page[NameObject("/Contents")] = writer._add_object(st)
            else:                                                  # Form XObject: rewrite its own stream
                obj.set_data(new_data)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue(), total, old_date


def _page_text(pdf_bytes):
    return "\n".join(_texts(pdf_bytes))


def date_found_in(pdf_bytes, d):
    t = _page_text(pdf_bytes)
    return any(tok in t for tok, _ in _tokens(d)[:3])


def combine_pdfs(dhl_bytes, fedex_bytes):
    """One PDF = LAST page of the DHL file + FIRST page of the FedEx file (pages keep their own size)."""
    w = PdfWriter()
    w.add_page(PdfReader(io.BytesIO(dhl_bytes)).pages[-1])
    w.add_page(PdfReader(io.BytesIO(fedex_bytes)).pages[0])
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


def combine_many(pairs):
    """pairs = [(dhl_bytes, fedex_bytes), ...] -> ONE PDF: DHL last page, FedEx first page, for every pair in order."""
    w = PdfWriter()
    for d, f in pairs:
        w.add_page(PdfReader(io.BytesIO(d)).pages[-1])
        w.add_page(PdfReader(io.BytesIO(f)).pages[0])
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


# ------------------------------------------------------------------ streamlit UI
def _preview_png(pdf_bytes, page_no=0, zoom=1.6):
    """PNG of one page (needs pymupdf; returns None when it is not installed)."""
    try:
        import fitz
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        pix = doc[page_no].get_pixmap(matrix=fitz.Matrix(zoom, zoom))
        return pix.tobytes("png")
    except Exception:
        return None


def render_awb_editor():
    import pandas as pd
    import streamlit as st

    st.title("📅 AWB Date Editor")
    st.caption("Upload DHL / FedEx AWB label PDFs → pick the new date → download. The date is changed inside the "
               "PDF (same font, same place, barcodes untouched). Several files at once are OK.")

    files = st.file_uploader("AWB label PDFs (DHL or FedEx)", type=["pdf"], accept_multiple_files=True,
                             key="awb_files")
    if not files:
        st.session_state.pop("awb_out", None)
        st.info("Upload one or more PDFs to start.")
        return

    blobs, rows, first, carriers = {}, [], None, {}
    for f in files:
        b = f.getvalue()
        blobs[f.name] = b
        try:
            d, carrier = detect_date(b)
            first = first or d
            carriers[f.name] = carrier
            rows.append({"file": f.name, "carrier": carrier,
                         "current date": d.strftime("%d %b %Y") if d else "(not found)"})
        except Exception as e:
            rows.append({"file": f.name, "carrier": "ERROR", "current date": str(e)[:60]})
    st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)

    c1, c2 = st.columns([1, 2])
    new_d = c1.date_input("New AWB date", value=first or datetime.now().date(), key="awb_new_date")
    mon = MONTHS[new_d.month - 1]
    c2.caption(f"Will print as: DHL `{new_d:%Y-%m-%d}` and `DD:{new_d.day:02d}-{mon}-{new_d.year}` · "
               f"FedEx `{new_d.day:02d}{mon}{new_d.year % 100:02d}`")
    suffix = st.checkbox("Add the new date to the file name (e.g. `..._20261201.pdf`)", value=False)

    dhl_names = sorted(n for n, c in carriers.items() if c == "DHL")
    fdx_names = sorted(n for n, c in carriers.items() if c == "FedEx")
    combine = st.checkbox("Also combine: DHL last page + FedEx first page (every DHL gets a FedEx)", value=False,
                          disabled=not (dhl_names and fdx_names),
                          help="Pairs the DHL and FedEx files one by one (sorted by file name). You can change the pairs.")
    if not (dhl_names and fdx_names):
        st.caption("Combine option needs at least one DHL and one FedEx PDF uploaded.")
    pairs, merge_all = [], False
    if combine:
        st.caption("Pairs (auto: 1st DHL ↔ 1st FedEx, 2nd ↔ 2nd ... by file name). Change a FedEx if the match is wrong:")
        for i, dn in enumerate(dhl_names):
            k1, k2 = st.columns(2)
            k1.text_input("DHL file (last page)", dn, disabled=True, key=f"awb_pd_{i}_{dn}")
            fx = k2.selectbox("FedEx file (first page)", fdx_names, index=min(i, len(fdx_names) - 1),
                              key=f"awb_pf_{i}_{dn}")
            pairs.append((dn, fx))
        if len(dhl_names) != len(fdx_names):
            st.warning(f"{len(dhl_names)} DHL file(s) but {len(fdx_names)} FedEx file(s) - check the pairs above.")
        if len({fx for _, fx in pairs}) < len(pairs):
            st.warning("The same FedEx file is used in more than one pair.")
        merge_all = st.checkbox("Also put ALL pairs into one single PDF", value=False)

    if st.button("✏️ Change date", type="primary"):
        results, outputs, name_map = [], {}, {}
        for name, b in blobs.items():
            try:
                out, n, old = change_awb_date(b, new_d)
                ok = n > 0 and (old == new_d or not date_found_in(out, old))
                out_name = name[:-4] + f"_{new_d:%Y%m%d}.pdf" if suffix else name
                outputs[out_name] = out
                name_map[name] = out_name
                results.append({"file": name, "old": old.strftime("%d %b %Y"), "new": new_d.strftime("%d %b %Y"),
                                "replacements": n, "check": "✅ OK" if ok else "⚠️ old date still present"})
            except Exception as e:
                results.append({"file": name, "old": "-", "new": "-", "replacements": 0, "check": f"❌ {e}"})
        if combine:
            done = []
            for dn, fx in pairs:
                if dn in name_map and fx in name_map:
                    cname = f"COMBINED_{dn[:-4]}__{fx[:-4]}.pdf"
                    outputs[cname] = combine_pdfs(outputs[name_map[dn]], outputs[name_map[fx]])
                    done.append((outputs[name_map[dn]], outputs[name_map[fx]]))
                    results.append({"file": cname, "old": "-", "new": "-", "replacements": 0,
                                    "check": "✅ combined (DHL last page + FedEx first page)"})
            if merge_all and done:
                outputs["COMBINED_ALL.pdf"] = combine_many(done)
                results.append({"file": "COMBINED_ALL.pdf", "old": "-", "new": "-", "replacements": 0,
                                "check": f"✅ all {len(done)} pairs in one PDF ({len(done) * 2} pages)"})
        st.session_state["awb_out"] = (outputs, results)

    res = st.session_state.get("awb_out")
    if not res:
        return
    outputs, results = res
    st.subheader("Result")
    st.dataframe(pd.DataFrame(results), hide_index=True, use_container_width=True)
    if len(outputs) > 1:
        zb = io.BytesIO()
        with zipfile.ZipFile(zb, "w", zipfile.ZIP_DEFLATED) as z:
            for n, b in outputs.items():
                z.writestr(n, b)
        st.download_button("⬇️ Download all (ZIP)", zb.getvalue(), file_name="awb_date_changed.zip",
                           mime="application/zip", type="primary")
    for n, b in outputs.items():
        a, c = st.columns([3, 1])
        a.write(f"📄 {n}")
        c.download_button("Download", b, file_name=n, mime="application/pdf", key=f"awb_dl_{n}")
    with st.expander("Preview (first page of each file)"):
        for n, b in outputs.items():
            png = _preview_png(b)
            if png:
                st.image(png, caption=n, width=330)
            else:
                st.caption("Preview needs `pip install pymupdf`.")
                break
