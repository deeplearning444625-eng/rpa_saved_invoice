"""Invoice Page-1 Editor - Streamlit tool.

Edits a (Wellcorp / adidas-style) shipment invoice PDF:
  PAGE 1
   1. deletes a word from the header title  ("Shipment Invoice as of ..." -> "Invoice as of ...")
   2. replaces the "Actual Manufacturer" address block with a new address
  LAST PAGE
   3. adds the signature block ("For and on behalf of ...", Authorized Signature line,
      "This document has been digitally signed and authorized by ...")

PACKING LIST (-PL.pdf): only the "Actual Manufacturer" address on page 1 is changed (no word delete, no signature).

All other pages / graphics (boxes, corner marks, lines) are left untouched.
Requires:  pip install pymupdf
"""
import importlib
import io
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import streamlit as st

try:
    import pymupdf as fitz          # new import name
except ImportError:
    try:
        import fitz                 # older PyMuPDF
    except ImportError:             # not installed: the app keeps working, the editor tab explains what to do
        fitz = None

DEFAULT_WORD = "Shipment"
DEFAULT_SIGN_COMPANY = "WELLCORP HOLDINGS TRADING HK LTD"
DEFAULT_SIGNER = "Trax Apparel (Cambodia) Co., Ltd(29H001)"
DEFAULT_ADDRESS = (
    "Trax Apparel (Cambodia) Co., Ltd.\n"
    "Phum Chong Thnal Khang Kert\n"
    "Sangkat Teuk Thla Khan Sen Sok\n"
    "Phnom Penh CAMBODIA\n"
    "Phone: 023-880442-3\n"
    "Fax:023-880534"
)
LABEL_COLOR = 0x2F4F4F      # grey of the field captions ("Customer VAT No", ...)
HEADER_MAX_Y = 60           # the title line sits in the top strip of the page
WHITE = (1, 1, 1)


def _rgb(c):
    return ((c >> 16 & 255) / 255, (c >> 8 & 255) / 255, (c & 255) / 255)


def _font_for(name):
    """PDF font name -> PyMuPDF base-14 alias (bold / regular Helvetica)."""
    return "hebo" if "bold" in name.lower() else "helv"


def _spans(page):
    for b in page.get_text("dict")["blocks"]:
        for l in b.get("lines", []):
            for s in l["spans"]:
                yield s


def _redact(page, rects):
    for r in rects:
        page.add_redact_annot(fitz.Rect(r), fill=WHITE)
    # keep lines / boxes / images: only the text under the rectangles is removed
    page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE,
                          graphics=getattr(fitz, "PDF_REDACT_LINE_ART_NONE", 0))


# ---------------------------------------------------------------------------------- 1. delete word
def remove_header_word(page, word):
    """Remove `word` (first whole-word match, case-insensitive) from the title line at the top of the page."""
    pat = re.compile(r"\b" + re.escape(word) + r"\b\s*", re.I)
    for s in _spans(page):
        if s["bbox"][1] > HEADER_MAX_Y or not pat.search(s["text"]):
            continue
        new = pat.sub("", s["text"], count=1).lstrip()
        x0, y0, x1, y1 = s["bbox"]
        _redact(page, [(x0 - 0.5, y0 + 0.3, x1 + 1, y1 - 0.3)])
        page.insert_text(s["origin"], new, fontname=_font_for(s["font"]), fontsize=s["size"], color=_rgb(s["color"]))
        return f'Removed "{word}" -> "{new}"'
    return None


# ---------------------------------------------------------------------------------- 2. change address
def replace_manufacturer_block(page, lines, label="Actual Manufacturer"):
    """Replace the address lines under the `label` caption. First new line is bold (company name)."""
    hits = page.search_for(label)
    if not hits:
        return None, ["'%s' block not found on page 1" % label]
    cap = hits[0]
    old = []
    for s in sorted(_spans(page), key=lambda s: (s["bbox"][1], s["bbox"][0])):
        x0, y0, x1, y1 = s["bbox"]
        if y0 < cap.y1 or not (cap.x0 - 5 <= x0 <= cap.x0 + 15):
            continue
        if s["color"] == LABEL_COLOR or abs(s["size"] - 7) > 1.5:      # next caption -> block is over
            break
        old.append(s)
    if not old:
        return None, ["no address text found under '%s'" % label]

    first = old[0]
    pitch = (old[-1]["origin"][1] - first["origin"][1]) / (len(old) - 1) if len(old) > 1 else first["size"] * 1.01
    x_left, size = first["origin"][0], first["size"]
    right = min(x1 for x1 in (cap.x1 + 230,))          # generous right limit; box corner is ~230pt away
    _redact(page, [(min(s["bbox"][0] for s in old) - 1, min(s["bbox"][1] for s in old) - 0.2,
                    max(s["bbox"][2] for s in old) + 2, max(s["bbox"][3] for s in old) + 0.6)])

    warns = []
    for i, text in enumerate(lines):
        font = "hebo" if i == 0 else "helv"
        if fitz.get_text_length(text, fontname=font, fontsize=size) + x_left > right:
            warns.append(f'line may be too wide for the box: "{text}"')
        page.insert_text((x_left, first["origin"][1] + i * pitch), text, fontname=font, fontsize=size, color=(0, 0, 0))
    if len(lines) > len(old):
        warns.append(f"new address has {len(lines)} lines (old {len(old)}) - check it does not touch the next row")
    return f"Address replaced ({len(old)} old lines -> {len(lines)} new lines)", warns


# ---------------------------------------------------------------------------------- 3. signature block (last page)
SIG_GAP = 42.0        # space between the last content and "For and on behalf of"
SIG_HEIGHT = 100.0    # height of the block below its first baseline (line + caption + right-hand text)


def _draw_signature(page, y0, company, signer, left=36.0, right=699.0, size=7.0, pitch=11.0, line_len=224.0):
    """Draw the block with the baseline of "For and on behalf of" at y0 (spacing copied from the sample invoice)."""
    black = (0, 0, 0)
    page.insert_text((left, y0), "For and on behalf of", fontname="helv", fontsize=size, color=black)
    page.insert_text((left, y0 + pitch), company, fontname="helv", fontsize=size, color=black)
    y_line = y0 + pitch + 46
    page.draw_line((left, y_line), (left + line_len, y_line), color=black, width=0.75)
    page.insert_text((left, y_line + 9), "Authorized Signature", fontname="helv", fontsize=size - 1, color=black)
    y_r = y_line + 26
    for i, t in enumerate(("This document has been digitally signed and authorized by", signer)):
        w = fitz.get_text_length(t, fontname="helv", fontsize=size - 0.5)
        page.insert_text((right - w, y_r + i * pitch), t, fontname="helv", fontsize=size - 0.5, color=black)


def _header_source(doc):
    """(page_no, clip_rect) of a continuation-page header (company address + Invoice Number box).
    Looks from the last page backwards, skipping page 1 (its header has the 'Shipment Invoice' title / Log No box)."""
    for pno in range(len(doc) - 1, 0, -1):
        pg = doc[pno]
        hits = [h for h in pg.search_for("Phone:") if h.y1 < 120]
        if hits:
            return pno, fitz.Rect(0, 0, pg.rect.width, hits[0].y1 + 3)
    pg = doc[0]                                          # 1-page invoice: only the company block (left side)
    hits = [h for h in pg.search_for("Phone:") if h.y1 < 120]
    return (0, fitz.Rect(0, 0, 380, hits[0].y1 + 3)) if hits else (None, None)


_FOOT = re.compile(r"^\s*Page\s+\d+\s+of\s+\d+\s*$", re.I)


def renumber_footers(doc):
    """Rewrite every 'Page n of N' footer as 'Page n of <page count>' and add the footer to a page that has none
    (the page we appended), copying font / size / colour / position from the existing footers."""
    total, style = len(doc), None
    for pno, pg in enumerate(doc):
        foot = [s for s in _spans(pg) if s["bbox"][1] > pg.rect.height - 80 and _FOOT.match(s["text"])]
        if foot:
            f = foot[0]
            style = style or f
            x0, y0, x1, y1 = f["bbox"]
            _redact(pg, [(x0 - 0.5, y0 + 0.3, x1 + 1, y1 - 0.3)])
            pg.insert_text(f["origin"], f"Page {pno + 1} of {total}", fontname=_font_for(f["font"]),
                           fontsize=f["size"], color=_rgb(f["color"]))
    for pno, pg in enumerate(doc):                                  # pages without a footer (the added one)
        if style and not any(_FOOT.match(s["text"]) for s in _spans(pg)):
            pg.insert_text(style["origin"], f"Page {pno + 1} of {total}", fontname=_font_for(style["font"]),
                           fontsize=style["size"], color=_rgb(style["color"]))


def add_signature_block(doc, company, signer):
    """Signature block under the last content of the last page; if it does not fit above the page footer,
    a NEW page (same header as the other pages) is added and the block goes there."""
    page = doc[-1]
    if "Authorized Signature" in page.get_text("text"):
        return None, ["last page already has an 'Authorized Signature' block - nothing added"]
    body = [s["bbox"] for s in _spans(page) if s["bbox"][1] < page.rect.height - 80]      # footer sits near the bottom
    foot = [s["bbox"][1] for s in _spans(page) if s["bbox"][1] >= page.rect.height - 80]
    footer_top = min(foot) if foot else page.rect.height - 40
    y0 = (max(b[3] for b in body) if body else 60.0) + SIG_GAP

    if y0 + SIG_HEIGHT <= footer_top - 8:                                       # fits on the last page
        _draw_signature(page, y0, company, signer)
        return f"Signature block added on last page (page {len(doc)})", []

    warns = []
    new = doc.new_page(-1, width=page.rect.width, height=page.rect.height)      # block does not fit -> next page
    pno, clip = _header_source(doc)
    if clip is None:
        warns.append("no header found to copy - the new page has only the signature block")
        y_start = 60.0
    else:
        src = fitz.open(stream=doc.tobytes(), filetype="pdf")                   # copy of the doc as the header source
        new.show_pdf_page(clip, src, pno, clip=clip)
        src.close()
        y_start = clip.y1
    _draw_signature(new, y_start + 24, company, signer)
    renumber_footers(doc)                                           # 'Page 3 of 3' -> 'Page 3 of 4', new page 'Page 4 of 4'
    return (f"Signature block did not fit on page {len(doc) - 1} -> added on a NEW page {len(doc)}; "
            f"footers renumbered (Page n of {len(doc)})"), warns


# ---------------------------------------------------------------------------------- engine
def edit_pdf(pdf_bytes, word=DEFAULT_WORD, address_lines=None, do_word=True, do_addr=True,
             do_sign=False, sign_company=DEFAULT_SIGN_COMPANY, signer=DEFAULT_SIGNER):
    """Returns (edited_pdf_bytes, [messages], [warnings]). Page 1 (word / address) and the last page (signature)."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    page = doc[0]
    done, warns = [], []
    if do_word and word.strip():
        m = remove_header_word(page, word.strip())
        (done if m else warns).append(m or f'word "{word}" not found in the title line')
    if do_addr and address_lines:
        m, w = replace_manufacturer_block(page, address_lines)
        if m:
            done.append(m)
        warns += w
    if do_sign:
        m, w = add_signature_block(doc, sign_company.strip(), signer.strip())
        if m:
            done.append(m)
        warns += w
    out = doc.tobytes(garbage=3, deflate=True)
    doc.close()
    return out, done, warns


def detect_kind(filename, pdf_bytes):
    """'pl' (packing list) or 'inv' (invoice): by file name (-PL / -INV), else by page-1 content."""
    n = Path(filename).stem.upper()
    if re.search(r"(^|[-_ ])PL($|[-_ \d])", n) or "PACKING" in n:
        return "pl"
    if re.search(r"(^|[-_ ])INV($|[-_ \d])", n):
        return "inv"
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    t = doc[0].get_text("text")
    doc.close()
    return "pl" if ("Container No" in t or "Shipment Number" in t) and "Shipment Invoice" not in t else "inv"


def preview_png(pdf_bytes, dpi=130, last=False):
    """Top strip of page 1 (header + manufacturer / consignee boxes), or of the last page (totals + signature), as PNG."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    p = doc[-1] if last else doc[0]
    clip = fitz.Rect(0, 0, p.rect.width, min(p.rect.height, 300 if last else 200))
    png = p.get_pixmap(dpi=dpi, clip=clip).tobytes("png")
    doc.close()
    return png


# ---------------------------------------------------------------------------------- Streamlit UI
def _install_pymupdf():
    """pip install pymupdf into the running environment, then import it. Returns (ok, pip output)."""
    global fitz
    r = subprocess.run([sys.executable, "-m", "pip", "install", "pymupdf"], capture_output=True, text=True)
    importlib.invalidate_caches()
    try:
        fitz = importlib.import_module("pymupdf")
        return True, r.stdout[-1500:] + r.stderr[-1500:]
    except ImportError:
        return False, r.stdout[-1500:] + r.stderr[-1500:]


def render_invoice_editor():
    k = "inv1"
    if fitz is None:
        st.title("✂️ Invoice PDF Editor")
        st.error("The PDF library **PyMuPDF** is not installed on this server.")
        if st.button("⬇ Install PyMuPDF now (takes ~20 seconds)", type="primary", key=f"{k}_install"):
            with st.spinner("pip install pymupdf ..."):
                ok, out = _install_pymupdf()
            if ok:
                st.rerun()
            st.error("Install failed - see the pip output below, or add `pymupdf` to requirements.txt.")
            st.code(out or "(no output)", language="text")
        st.markdown("**Permanent fix:** add this line to **requirements.txt** (repo root or next to the app), "
                    "push to GitHub, then *Reboot app*:\n\n```\npymupdf\n```\n"
                    "(The install button above may need to be pressed again after each reboot.) "
                    "Running locally instead? Use `pip install pymupdf`.")
        return
    st.title("✂️ Invoice PDF Editor")
    st.caption("Upload invoice PDF(s). On **page 1** the app (1) deletes a word from the title "
               "(e.g. *Shipment Invoice as of ...* → *Invoice as of ...*) and (2) replaces the **Actual Manufacturer** "
               "address. On the **last page** it (3) adds the signature block. All other pages stay exactly as they are.")

    pdfs = st.file_uploader("Invoice (-INV) and / or Packing list (-PL) PDF(s)", type="pdf",
                            accept_multiple_files=True, key=f"{k}_pdfs")
    kind_pick = st.radio("Document type", ["Auto (by file name: -INV / -PL)", "All are invoices", "All are packing lists"],
                         horizontal=True, key=f"{k}_kind",
                         help="Packing list: ONLY the Actual Manufacturer address is changed "
                              "(word delete and signature block are not applied).")

    c1, c2 = st.columns([1, 2])
    with c1:
        do_word = st.checkbox("1. Delete word from title", value=True, key=f"{k}_do_word")
        word = st.text_input("Word to delete", value=DEFAULT_WORD, disabled=not do_word, key=f"{k}_word")
    with c2:
        do_addr = st.checkbox("2. Change Actual Manufacturer address", value=True, key=f"{k}_do_addr")
        addr = st.text_area("New address (one line per row - first line is shown bold)", value=DEFAULT_ADDRESS,
                            height=170, disabled=not do_addr, key=f"{k}_addr")
    lines = [l.strip() for l in addr.splitlines() if l.strip()]
    do_sign = st.checkbox("3. Add signature block on the LAST page", value=True, key=f"{k}_do_sign")
    s1, s2 = st.columns(2)
    sign_company = s1.text_input("For and on behalf of", value=DEFAULT_SIGN_COMPANY, disabled=not do_sign,
                                 key=f"{k}_sign_co")
    signer = s2.text_input("Digitally signed and authorized by", value=DEFAULT_SIGNER, disabled=not do_sign,
                           key=f"{k}_signer")

    if not pdfs:
        return
    if not (do_word or do_addr or do_sign):
        st.info("Tick at least one change.")
        return

    results = []
    for f in pdfs:
        try:
            kind = ("inv" if kind_pick.startswith("All are inv") else "pl" if kind_pick.startswith("All are pack")
                    else detect_kind(f.name, f.getvalue()))
            if kind == "pl":                                   # packing list: address only
                data, done, warns = edit_pdf(f.getvalue(), word, lines, False, do_addr, False)
            else:
                data, done, warns = edit_pdf(f.getvalue(), word, lines, do_word, do_addr, do_sign, sign_company, signer)
        except Exception as e:
            st.error(f"{f.name}: failed - {e}")
            continue
        results.append((f.name, f.getvalue(), data, done, warns, kind))

    for name, orig, data, done, warns, kind in results:
        out_name = f"{Path(name).stem}_edited.pdf"
        with st.expander(f"📄 {name}  ·  {'Packing list - address only' if kind == 'pl' else 'Invoice'}",
                         expanded=len(results) == 1):
            for m in done:
                st.success(m)
            for w in warns:
                st.warning(w)
            b, a = st.columns(2)
            b.markdown("**Before** (page 1, top)")
            b.image(preview_png(orig), use_container_width=True)
            a.markdown("**After**")
            a.image(preview_png(data), use_container_width=True)
            if do_sign and kind != "pl":
                l, r = st.columns(2)
                l.markdown("**Last page - before**")
                l.image(preview_png(orig, last=True), use_container_width=True)
                r.markdown("**Last page - after**")
                r.image(preview_png(data, last=True), use_container_width=True)
            st.download_button("⬇ Download edited PDF", data, file_name=out_name, mime="application/pdf",
                               type="primary", key=f"{k}_dl_{name}")

    if len(results) > 1:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for name, _, data, _, _, _ in results:
                z.writestr(f"{Path(name).stem}_edited.pdf", data)
        st.download_button("⬇ Download all (ZIP)", buf.getvalue(), file_name="edited_invoices.zip",
                           mime="application/zip", key=f"{k}_dl_zip")
