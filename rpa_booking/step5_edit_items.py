"""
RPA Booking SMS - Step 5: Edit Items page
  (runs steps 1-4 first; step 4 ends by clicking Next -> Edit Items)

  1. click OK on any pop-up
  2. click the FIRST PO number (under "Order #") -> its details open below the table
  3. change that PO's Commodity Description to:
        "<invoice> DD:<dd-MMM-yyyy> SEASON:<season> <product>"
     e.g.  Inv number DD:19-OCT-2026 SEASON:FW27-SMS WOMEN'S T-SHIRT
  (the error-list / next-PO step was removed)

Run:
  python step5_edit_items.py 609537759987 --comment "Inv number" --date 2026-10-19
  optional: --invoice "Inv number"  --season FW27-SMS  --product "WOMEN'S T-SHIRT"

REPROCESS (same arguments + --reprocess):
  1. click the top PO   2. clear the Commodity Description box   3. enter the new text
  4. click Preview and wait until the preview has finished loading
  python step5_edit_items.py 609537759987 --comment "SC260541" --date 2026-12-17 --reprocess
  optional: --preview-timeout 240
"""
import argparse
import os
import re
import sys
import time

from playwright.sync_api import sync_playwright, Error as PWError

import step1_login as s1
import step2_create_booking as s2
import step3_select_plan as s3
import step4_identification as s4
import textfmt
from textfmt import MONTHS, join_products, combine_products

SHOT_DIR = s1.SHOT_DIR
PO_RE = re.compile(r"^\s*\d{10}\s*$")


def dd_text(date: str) -> str:
    """2026-10-19 -> 19-OCT-2026"""
    try:
        return textfmt.dd_text(date)
    except ValueError as e:
        raise SystemExit(str(e))


def commodity_text(invoice, date, season, product, prefix="INV.NO") -> str:
    try:
        return textfmt.commodity_text(invoice, date, season, product, prefix)
    except ValueError as e:
        raise SystemExit(str(e))


def build_commodity(args) -> str:
    return commodity_text(args.invoice or args.comment, args.date, args.season, args.product,
                          getattr(args, "inv_prefix", "INV.NO"))


class _AddProduct(argparse.Action):
    """--product can be repeated; every value is appended with '/' (args.product stays ONE string)."""
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, "_product_given", False):
            values = getattr(namespace, self.dest) + "/" + values
        setattr(namespace, self.dest, values)
        namespace._product_given = True


def _lines(page):
    out = []
    for fr in page.frames:
        try:
            txt = fr.evaluate("document.body ? document.body.innerText : ''")
        except PWError:
            continue
        out += [l.strip() for l in txt.splitlines() if l.strip()]
    return out


# ---------- 2) click the first PO (number under "Order #") -------------------
def find_first_po_cell(page, timeout_s: int = 30):
    """Top-most visible text that is exactly a 10-digit number = first PO in the table."""
    end = time.time() + timeout_s
    while time.time() < end:
        best = None
        for fr in page.frames:
            try:
                loc = fr.get_by_text(PO_RE)
                for i in range(min(loc.count(), 80)):
                    el = loc.nth(i)
                    if not el.is_visible():
                        continue
                    b = el.bounding_box()
                    if not b:
                        continue
                    key = (round(b["y"]), b["x"])
                    if best is None or key < best[0]:
                        best = (key, el)
            except PWError:
                continue
        if best is not None:
            return best[1]
        page.wait_for_timeout(400)
    return None


def details_open(page, po=None, timeout: int = 4_000) -> bool:
    """Details of the clicked PO are showing: the Pack Line heading '<PO> / <line> / <item>'
    (for a given PO), otherwise row selected ('1 Selected') or the 'Pack Line' heading."""
    if po:
        return s2.first_visible(
            page, lambda f: f.get_by_text(re.compile(rf"{po}\s*/\s*\d+")), timeout=timeout
        ) is not None
    if s3.is_selected(page, timeout):
        return True
    return s2.first_visible(
        page, lambda f: f.get_by_text(re.compile(r"^\s*Pack Line\s*$")), timeout=500
    ) is not None


def click_first_po(page):
    """Click the first PO number. Returns the PO, None if none found, '' if details did not open."""
    cell = find_first_po_cell(page)
    if cell is None:
        return None
    po = cell.inner_text().strip()
    print("First PO:", po)

    # a) click the PO number itself
    try:
        cell.click(timeout=5_000)
        if details_open(page):
            return po
    except PWError:
        pass
    # b) the checkbox in the same row
    try:
        row = cell.locator("xpath=ancestor::*[self::tr or @role='row' or contains(@class,'row')][1]")
        row.locator("input[type='checkbox'], [role='checkbox'], [class*='checkbox' i]") \
           .first.click(force=True, timeout=4_000)
        if details_open(page):
            return po
    except PWError:
        pass
    # c) mouse click where the checkbox is drawn (left of the PO number)
    try:
        b = cell.bounding_box()
        if b:
            page.mouse.click(b["x"] - 40, b["y"] + b["height"] / 2)
            if details_open(page):
                return po
    except PWError:
        pass
    return ""


# ---------- 3) Commodity Description ----------------------------------------
def fill_commodity(page, text: str) -> bool:
    xp = "xpath=//*[normalize-space(text())='Commodity Description']"   # exact, not '(Local Language)'
    anchor = s2.first_visible(page, lambda f: f.locator(xp), timeout=25_000)
    if anchor is None:
        s3.fail(page, "commodity_label_not_found",
                "'Commodity Description' not found (is the PO row open?).")
    field = anchor.locator(
        "xpath=following::*[(self::input and not(@type='hidden') and not(@type='checkbox')) "
        "or self::textarea][1]").first
    print("Old Commodity Description =", repr(field.input_value()))
    for _ in range(3):                              # remove the old value, make sure the box is empty
        field.click()
        field.press("Control+A")
        field.press("Delete")
        page.wait_for_timeout(300)
        if field.input_value() == "":
            break
        field.fill("")
        if field.input_value() == "":
            break
    if field.input_value() != "":
        s3.fail(page, "commodity_not_cleared", "Could not empty the Commodity Description box.")
    print("Commodity Description cleared")
    field.click()
    field.fill(text)                                # paste once - never retype, even if the box cuts the text
    field.press("Tab")
    page.wait_for_timeout(400)
    got = field.input_value()
    if got == text:
        print("New Commodity Description =", got)
    else:                                           # the box has a max length: keep what it took and go on
        print(f"New Commodity Description = {got}\n"
              f"   (box holds {len(got)} of {len(text)} characters - kept as pasted, not rewritten)")
    return bool(got.strip())


# ---------- REPROCESS: top PO -> clear -> new text -> Preview ------------------
SPINNER_SEL = ("[role='progressbar'], [aria-busy='true'], [class*='spinner' i], "
               "[class*='loading' i], [class*='loader' i], [class*='progress' i]")


def _busy(page) -> bool:
    for fr in page.frames:
        try:
            loc = fr.locator(SPINNER_SEL)
            for i in range(min(loc.count(), 20)):
                if loc.nth(i).is_visible():
                    return True
        except PWError:
            continue
    return False


def _edit_items_visible(page) -> bool:
    return s2.first_visible(
        page, lambda f: f.locator("xpath=//*[normalize-space(text())='Edit Items']"), timeout=500
    ) is not None


def click_preview(page) -> None:
    s4.dismiss_ok_popups(page)
    el = s2.first_visible(
        page, lambda f: f.locator("xpath=//*[normalize-space(text())='Preview']"), timeout=10_000)
    if el is None:
        s3.fail(page, "preview_not_found", "'Preview' menu item not found.")
    el.click(timeout=8_000)
    print("Clicked Preview")


def _visible_text(page, text: str) -> bool:
    return s2.first_visible(
        page, lambda f: f.locator(f"xpath=//*[normalize-space(text())='{text}']"), timeout=500
    ) is not None


def preview_page_shown(page) -> bool:
    """The Vendor Booking summary page: toolbar with 'Submit' + 'Validate' (+ 'Reload Pack Plans')
    and the 'Identification' section, while the Edit Items page is gone."""
    return (_visible_text(page, "Submit") and _visible_text(page, "Validate")
            and _visible_text(page, "Reload Pack Plans") and not _edit_items_visible(page))


def wait_preview_done(page, timeout_s: int) -> None:
    """Finished = the Preview (booking summary) page is showing: Submit / Validate / Reload Pack
    Plans buttons visible, Edit Items gone, no spinner, and that holds for 2 checks in a row.
    OK pop-ups are dismissed meanwhile. Submit is NEVER clicked."""
    end = time.time() + timeout_s
    stable = 0
    while time.time() < end:
        s4.dismiss_ok_popups(page)
        s1.wait_until_idle(page, label="preview loading ")
        if preview_page_shown(page) and not _busy(page):
            stable += 1
            if stable >= 2:
                print("Preview finished loading (booking summary page with Submit/Validate shown)")
                return
        else:
            stable = 0
        page.wait_for_timeout(2_000)
    page.screenshot(path=SHOT_DIR / "preview_timeout.png", full_page=True)
    s3.fail(page, "preview_not_finished", f"Preview page did not appear within {timeout_s}s.")


def _find_button(page, name: str, timeout: int = 3_000):
    xp = (f"xpath=//button[normalize-space(.)='{name}'] | //*[@role='button'][normalize-space(.)='{name}'] | "
          f"//a[normalize-space(.)='{name}'] | //*[normalize-space(text())='{name}']")
    return s2.first_visible(page, lambda f: f.locator(xp), timeout=timeout)


def _click(el) -> None:
    try:
        el.click(timeout=8_000)
    except PWError:
        el.click(force=True, timeout=4_000)


def wait_loading_done(page, timeout_s: int = 90, stable_checks: int = 3) -> bool:
    """Wait until no spinner / progress bar is visible for `stable_checks` checks in a row (0.5 s apart).
    Gives up after timeout_s (a bar that never goes away must not block the run) and carries on."""
    page.wait_for_timeout(1_000)                       # let the loading start first
    end, calm = time.time() + timeout_s, 0
    while time.time() < end:
        s4.dismiss_ok_popups(page)
        calm = 0 if _busy(page) else calm + 1
        if calm >= stable_checks:
            print("Loading finished")
            return True
        page.wait_for_timeout(500)
    print(f"WARNING: still loading after {timeout_s}s - carrying on")
    return False


def submit_and_wait_active(page, timeout_s: int = 300, wait_active: bool = True,
                           loading_timeout_s: int = 90) -> None:
    """On the Preview (booking summary) page: click Submit, then wait until the status pill next to
    'Vendor Booking' shows 'Active' (and 'New' is gone), stable for 2 checks."""
    s4.dismiss_ok_popups(page)
    el = _find_button(page, "Submit", timeout=10_000)
    if el is None:
        s3.fail(page, "submit_not_found", "'Submit' button not found on the Preview page.")
    _click(el)
    if not wait_active:                                # no Active wait: only wait until the loading is finished
        print("Clicked Submit - waiting for the loading to finish")
        wait_loading_done(page, loading_timeout_s)
        return
    print("Clicked Submit - waiting for status Active")

    end, stable = time.time() + timeout_s, 0
    while time.time() < end:
        page.wait_for_timeout(2_000)
        # check the status FIRST: a progress bar that never disappears must not hold us in the idle wait
        if not (_visible_text(page, "Active") and not _visible_text(page, "New")):
            s4.dismiss_ok_popups(page)
            if _busy(page):
                print("  ...still loading after Submit")
        if _visible_text(page, "Active") and not _visible_text(page, "New"):
            stable += 1
            if stable >= 2:
                print("Status is Active")
                page.screenshot(path=SHOT_DIR / "after_submit_active.png", full_page=True)
                return
        else:
            stable = 0
    page.screenshot(path=SHOT_DIR / "submit_not_active.png", full_page=True)
    s3.fail(page, "status_not_active",
            f"Status did not become Active within {timeout_s}s after Submit (a pop-up or an error may be blocking it).")


# ---------- optional: save the booking PDF -------------------------------------
# Nexus flow (booking page, status Active):
#   1. click the "..." button in the top bar (next to Cancel / Reload Pack Plans / Reopen)
#   2. hover "View PDF" -> a sub-menu opens -> click the wanted entry (the Shipping Order / plan to ship PDF)
#   3. the PDF opens in a NEW Chrome window (network.infornexus.com/dyncon/?producer=PlatformTemplateProducer...)
#      -> we save it (Playwright cannot click the Chrome viewer's own download icon, so the PDF bytes are
#      taken from the network response / the new page's URL instead)
MORE_RE = re.compile(r"^\s*(\.{3}|\u2026|\u22ef|\u2022{3}|\u00b7{3})\s*$")
VIEW_PDF_RE = re.compile(r"^\s*view pdf\s*$", re.I)

_LEAVES_JS = """() => {
  const out = [];
  for (const el of document.querySelectorAll('body *')) {
    if (el.children.length) continue;
    const t = (el.innerText || el.textContent || '').trim();
    if (!t || t.length > 80) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none') continue;
    out.push({t: t, x: r.x, y: r.y, w: r.width, h: r.height});
  }
  return out;
}"""


def booking_no(page) -> str:
    m = re.search(r"Vendor Booking\s+(\d{8,})", " ".join(_lines(page)))
    return m.group(1) if m else time.strftime("%Y%m%d_%H%M%S")


PDF_STEP_WAIT_MS = 600                                 # max wait for the loading to finish after each PDF step


def _step_wait(page, ms: int = PDF_STEP_WAIT_MS) -> None:
    """After a step: wait for the loading spinner to go away, at most `ms` milliseconds."""
    end = time.time() + ms / 1000
    while time.time() < end:
        if not _busy(page):
            return
        page.wait_for_timeout(100)


def _leaves(page) -> dict:
    """{(frame_index, text, x, y): rect} of every visible text leaf (used to diff before/after the hover)."""
    out = {}
    for fi, fr in enumerate(page.frames):
        try:
            for d in fr.evaluate(_LEAVES_JS):
                out[(fi, d["t"], round(d["x"]), round(d["y"]))] = d
        except PWError:
            continue
    return out


def _more_buttons(page):
    """Candidates for the '...' button of the top bar, best first."""
    named, others = [], []
    for fr in page.frames:
        try:
            loc = fr.locator("button, [role='button'], a, [tabindex]")
            for i in range(min(loc.count(), 300)):
                el = loc.nth(i)
                if not el.is_visible():
                    continue
                b = el.bounding_box()
                if not b or b["y"] > 110 or b["width"] > 120 or b["height"] > 80:
                    continue
                txt = (el.inner_text() or "").strip()
                lab = " ".join(x for x in (el.get_attribute("aria-label"), el.get_attribute("title")) if x)
                if MORE_RE.match(txt) or re.search(r"more|overflow|action", lab, re.I):
                    named.append((b["x"], el))
                else:
                    others.append((b["x"], el))
        except PWError:
            continue
    others.sort(key=lambda t: -t[0])                   # fallback: right-most icons of the top bar
    return [el for _, el in named] + [el for _, el in others[:4]]


def _open_view_pdf(page):
    """Step 1: click '...' until the menu with 'View PDF' shows. Returns the 'View PDF' element or None."""
    for btn in _more_buttons(page):
        try:
            _click(btn)
        except PWError:
            continue
        _step_wait(page)                                               # wait loading after "..."
        el = s2.first_visible(page, lambda f: f.get_by_text(VIEW_PDF_RE), timeout=3_000)
        if el is not None:
            print("Clicked '...' -> menu open")
            return el
        page.keyboard.press("Escape")
    return None


def _pick_item(items, pattern: str):
    """items = [(key, rect)] of the sub-menu. --pdf-item regex wins; else the first entry containing 'ship'; else the first."""
    if not items:
        return None
    if pattern:
        for it in items:
            if re.search(pattern, it[0][1], re.I):
                return it
        return None
    for it in items:
        if re.search(r"ship", it[0][1], re.I):
            return it
    return items[0]


def _click_leaf(page, key, rect) -> bool:
    """Click the element drawn at the centre of that text leaf (works inside iframes too)."""
    fr = page.frames[key[0]]
    try:
        fr.evaluate("""([x, y]) => {
            const el = document.elementFromPoint(x, y);
            if (el) el.setAttribute('data-rpa-pdf-item', '1');
        }""", [rect["x"] + rect["w"] / 2, rect["y"] + rect["h"] / 2])
        _click(fr.locator("[data-rpa-pdf-item='1']").first)
        fr.evaluate("document.querySelectorAll('[data-rpa-pdf-item]').forEach(e => e.removeAttribute('data-rpa-pdf-item'))")
        return True
    except PWError:
        return False


def _fetch_in_page(pg, url: str):
    """fetch(url) INSIDE a page of the same site (our login cookies, no CORS problem) -> (status, content-type, bytes)."""
    import base64
    d = pg.evaluate("""async (u) => {
        const r = await fetch(u, {credentials: 'include'});
        const buf = new Uint8Array(await r.arrayBuffer());
        let s = '';
        for (let i = 0; i < buf.length; i += 32768) s += String.fromCharCode.apply(null, buf.subarray(i, i + 32768));
        return {status: r.status, ct: r.headers.get('content-type') || '', b64: btoa(s)};
    }""", url)
    return d["status"], d["ct"], base64.b64decode(d["b64"])


def _grab_pdf(page, context, popups, responses, downloads, dest, timeout_s: int, seen=()) -> bool:
    """Step 3: get the PDF bytes of the new Chrome window. Tries, in a loop: a download event, the network
    response of the window, fetch() of its URL from the booking page / from the window, and a plain request.
    What went wrong is printed (once per reason) so a failure can be diagnosed."""
    notes = set()

    def note(msg):
        if msg not in notes:
            notes.add(msg)
            print("  PDF read:", msg)

    def ok(body, how) -> bool:
        if body[:4] == b"%PDF":
            dest.write_bytes(body)
            print(f"  PDF read: got {len(body)} bytes via {how}")
            return True
        note(f"{how}: not a PDF (starts with {body[:12]!r})")
        return False

    tried_urls = set()
    end = time.time() + timeout_s
    while time.time() < end:
        for pg in context.pages:                       # a window the 'page' event missed
            if pg is not page and pg not in popups:
                popups.append(pg)
        urls = list(seen)
        if re.search(r"/dyncon/|PlatformTemplateProducer", page.url or ""):     # opened in the SAME tab
            urls.append(page.url)
        for url in urls:                               # PDF-looking requests seen after the click
            if url in tried_urls:
                continue
            tried_urls.add(url)
            note(f"PDF request seen: {url[:110]}")
            try:
                status, ct, body = _fetch_in_page(page, url)
                note(f"fetch of that request: HTTP {status}, {ct}")
                if ok(body, "fetch of the PDF request"):
                    return True
            except PWError as e:
                note(f"fetch of that request failed: {str(e)[:80]}")
        if downloads:
            try:
                downloads[0].save_as(str(dest))
                print("  PDF read: got the file via the download event")
                return True
            except PWError as e:
                note(f"download event: {str(e)[:80]}")
        for r in list(responses):                      # the PDF response of the new window
            try:
                if ok(r.body(), "network response"):
                    return True
            except PWError as e:
                note(f"network response body: {str(e)[:80]}")
        for pg in list(popups):
            url = pg.url
            if not url.startswith("http"):
                note(f"new window url is '{url[:40]}' (not loaded yet)")
                continue
            note(f"new window url: {url[:110]}")
            for how, fn in (("fetch from the booking page", lambda: _fetch_in_page(page, url)),
                            ("fetch from the new window", lambda: _fetch_in_page(pg, url))):
                try:
                    status, ct, body = fn()
                    note(f"{how}: HTTP {status}, {ct}")
                    if ok(body, how):
                        return True
                except PWError as e:
                    note(f"{how} failed: {str(e)[:80]}")
            try:
                resp = context.request.get(url)
                note(f"request.get: HTTP {resp.status}, {resp.headers.get('content-type', '')}")
                if ok(resp.body(), "request.get"):
                    return True
            except PWError as e:
                note(f"request.get failed: {str(e)[:80]}")
        time.sleep(1)
    return False


def _wait_sign(page, context, popups, downloads, responses, seen, secs) -> bool:
    """Wait up to `secs` for ANY sign that the click did something: new window, download, PDF response / request."""
    end = time.time() + secs
    while time.time() < end:
        for pg in context.pages:
            if pg is not page and pg not in popups:
                popups.append(pg)
        if popups or downloads or responses or seen:
            return True
        page.wait_for_timeout(200)
    return False


def save_booking_pdf(page, dest_dir, name: str, timeout_s: int = 60, item_pattern: str = ""):
    """'...' -> hover 'View PDF' -> click the sub-menu entry -> save the PDF opened in the new window as
    <dest_dir>/<n>.pdf. Returns the file path or None (screenshot + the sub-menu entries are printed).
    The sub-menu entry is clicked in up to 3 different ways; the next way is tried when nothing opens."""
    from pathlib import Path
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / (re.sub(r"[^A-Za-z0-9_.-]+", "_", name) + ".pdf")
    context = page.context
    downloads, popups, responses, seen = [], [], [], []

    def on_resp(r):
        try:
            if "pdf" in (r.headers.get("content-type") or "").lower() or "PlatformTemplateProducer" in r.url:
                responses.append(r)
        except PWError:
            pass

    def on_req(r):
        if re.search(r"/dyncon/|PlatformTemplateProducer|\.pdf(\?|$)", r.url, re.I):
            seen.append(r.url)

    def on_pg(p):
        popups.append(p)
        p.on("download", on_dl)                        # a download started by the new window

    def on_dl(d):
        downloads.append(d)

    def open_menu_and_pick():
        """Steps 1-2: '...' -> hover 'View PDF' -> (view element, chosen sub-menu entry) or None."""
        view = _open_view_pdf(page)                                    # 1. click "..."
        if view is None:
            print("'View PDF' not found after clicking the '...' button")
            return None
        before = _leaves(page)
        view.hover()                                                   # 2. hover "View PDF"
        end = time.time() + PDF_STEP_WAIT_MS / 1000                    # wait loading / sub-menu, max 600 ms
        while True:
            _step_wait(page, 100)
            items = [(k, v) for k, v in _leaves(page).items()
                     if k not in before and not VIEW_PDF_RE.match(k[1])]
            if items or time.time() >= end:
                break
            page.wait_for_timeout(100)
        items.sort(key=lambda t: (t[1]["y"], t[1]["x"]))
        print("View PDF sub-menu:", [k[1] for k, _ in items])
        pick = _pick_item(items, item_pattern)
        if pick is None:
            print("No sub-menu entry matches" + (f" --pdf-item '{item_pattern}'" if item_pattern else ""))
            return None
        return view, pick

    def click_js(view, pick):                          # method 1: the element drawn at the entry's centre
        return _click_leaf(page, pick[0], pick[1])

    def click_mouse(view, pick):                       # method 2: real mouse, moved from 'View PDF' to the entry in steps
        if pick[0][0] != 0:                            # entry is inside an iframe: coordinates would be wrong
            return False
        r, vb = pick[1], view.bounding_box()
        if not vb:
            return False
        page.mouse.move(vb["x"] + vb["width"] / 2, vb["y"] + vb["height"] / 2)
        page.mouse.move(r["x"] + r["w"] / 2, r["y"] + r["h"] / 2, steps=12)
        page.wait_for_timeout(300)
        page.mouse.down()
        page.mouse.up()
        return True

    def click_text(view, pick):                        # method 3: Playwright click on the entry text (force)
        el = s2.first_visible(page, lambda f: f.get_by_text(pick[0][1], exact=True), timeout=2_000)
        if el is None:
            return False
        el.click(force=True)
        return True

    methods = [("element at the entry", click_js), ("real mouse move", click_mouse), ("forced text click", click_text)]
    context.on("page", on_pg)
    context.on("response", on_resp)
    context.on("request", on_req)
    page.on("download", on_dl)
    try:
        for n, (label, click) in enumerate(methods, 1):
            got = open_menu_and_pick()
            if got is None:
                break
            view, pick = got
            print(f"Choosing sub-menu entry: {pick[0][1]}  (click method {n}/{len(methods)}: {label})")
            del downloads[:], popups[:], responses[:], seen[:]
            try:
                clicked = click(view, pick)
            except PWError as e:
                print(f"  click failed: {str(e)[:100]}")
                clicked = False
            if not clicked:
                page.keyboard.press("Escape")
                continue
            _step_wait(page)                                           # wait loading after the click
            last = n == len(methods)
            if _wait_sign(page, context, popups, downloads, responses, seen, timeout_s if last else 8):
                if _grab_pdf(page, context, popups, responses, downloads, dest, timeout_s, seen):   # 3. save
                    print("Booking PDF saved:", dest)
                    for pg in popups:                                  # close the Chrome PDF window
                        try:
                            pg.close()
                        except PWError:
                            pass
                    return str(dest)
                print(f"Something started after the click (windows: {len(popups)}, downloads: {len(downloads)}, "
                      f"PDF requests: {len(seen)}) but no PDF bytes could be read - see the 'PDF read' lines")
                break
            print(f"Nothing happened after click method {n}: no new window, download or PDF request")
            page.keyboard.press("Escape")
    finally:
        for obj, ev, fn in ((context, "page", on_pg), (context, "response", on_resp),
                            (context, "request", on_req), (page, "download", on_dl)):
            try:
                obj.remove_listener(ev, fn)
            except Exception:
                pass
        page.keyboard.press("Escape")
    if dest.exists() and dest.read_bytes()[:4] != b"%PDF":
        dest.unlink()
    page.screenshot(path=SHOT_DIR / "pdf_not_saved.png", full_page=True)
    print("WARNING: the booking PDF could NOT be saved (see screenshots/pdf_not_saved.png and the lines above).")
    return None


def run_reprocess(page, args):
    """1. click top PO  2. clear box  3. enter new text  4. Preview + wait."""
    commodity = build_commodity(args)
    print("Commodity text:", commodity)
    s4.fill_identification(page, args)
    s4.next_to_edit_items(page)
    s4.dismiss_ok_popups(page)
    s1.wait_until_idle(page, label="Edit Items ")

    po = click_first_po(page)                                           # 1
    if not po:
        s3.fail(page, "po_not_opened", "Top PO not found or its details did not open.")
    if not details_open(page, po, timeout=8_000):
        s3.fail(page, "po_heading_missing", f"Pack Line heading for PO {po} is not showing.")
    print(f"1. Top PO {po} clicked -> details open")
    s1.wait_until_idle(page, label="after selecting PO ")
    s4.dismiss_ok_popups(page)

    if not fill_commodity(page, commodity):                             # 2 + 3
        s3.fail(page, "commodity_mismatch", "Commodity Description does not hold the expected text.")
    s1.wait_until_idle(page, label="after commodity ")
    s4.dismiss_ok_popups(page)
    page.screenshot(path=SHOT_DIR / "reprocess_before_preview.png", full_page=True)

    click_preview(page)                                                 # 4
    wait_preview_done(page, args.preview_timeout)
    if getattr(args, "submit", False):
        submit_and_wait_active(page, args.active_timeout)
    if getattr(args, "save_pdf", False):
        save_booking_pdf(page, args.pdf_dir, f"{args.invoice or args.comment}_{booking_no(page)}",
                         item_pattern=getattr(args, "pdf_item", ""))
    page.screenshot(path=SHOT_DIR / "after_reprocess_preview.png", full_page=True)
    print("Reprocess done -> screenshots/after_reprocess_preview.png")


# ---------- main -------------------------------------------------------------
def build_parser():
    ap = argparse.ArgumentParser()
    s4.add_common_args(ap)
    ap.add_argument("--invoice", default=os.getenv("INVOICE_TEXT", ""),
                    help="text at the start of Commodity Description (default: --comment)")
    ap.add_argument("--inv-prefix", default=os.getenv("INV_PREFIX", "INV.NO"),
                    help="text put before the invoice number (default 'INV.NO'; '' = none)")
    ap.add_argument("--season", default=os.getenv("SEASON", "FW27-SMS"))
    ap.add_argument("--product", action=_AddProduct, default=os.getenv("PRODUCT_DESC", "WOMEN'S T-SHIRT"),
                    help="product name; repeat it, or use '/', to combine several: "
                         "--product \"MEN'S T-SHIRT\" --product \"UNISEX HOODED SWEAT JACKET\"")
    ap.add_argument("--reprocess", action="store_true",
                    help="top PO -> clear + new Commodity Description -> Preview, wait until finished")
    ap.add_argument("--submit", action="store_true",
                    help="with --reprocess: after Preview click Submit and wait until the status is Active")
    ap.add_argument("--save-pdf", action="store_true",
                    help="after Submit (or Preview) save the booking PDF from the Nexus side bar")
    ap.add_argument("--pdf-item", default="",
                    help="regex of the 'View PDF' sub-menu entry to open (default: first entry containing 'ship')")
    ap.add_argument("--pdf-dir", default=str(s1.SHOT_DIR.parent / "pdfs"), help="folder for the saved PDFs")
    ap.add_argument("--active-timeout", type=int, default=300,
                    help="seconds to wait for the status Active after Submit")
    ap.add_argument("--preview-timeout", type=int, default=180,
                    help="seconds to wait for the Preview to finish (with --reprocess)")
    return ap


def pack_line_of(page, po):
    """(line, buyer item) from the Pack Line heading '<PO> / <line> / <buyer item>'."""
    m = re.search(rf"{po}\s*/\s*(\d+)\s*/\s*([A-Za-z0-9\-]+)", " ".join(_lines(page)))
    return (m.group(1), m.group(2)) if m else (None, None)


def run_to_commodity(page, args):
    """Steps 1-3 of this file on an open session: identification -> Edit Items -> click the first PO
    -> fill its Commodity Description (long text). Step 6 starts from here."""
    commodity = build_commodity(args)
    print("Commodity text:", commodity)

    s4.fill_identification(page, args)
    s4.next_to_edit_items(page)                     # Next -> Edit Items, OK on pop-ups

    # 1) any remaining OK pop-up
    s4.dismiss_ok_popups(page)
    s1.wait_until_idle(page, label="Edit Items ")

    # 2) click the first PO
    po = click_first_po(page)
    if po is None:
        print("DEBUG visible text sample:", _lines(page)[:60])
        s3.fail(page, "po_not_found", "No PO number (10 digits under Order #) found on the page.")
    if po == "":
        s3.fail(page, "po_not_opened", "Clicked the first PO but its details did not open.")
    print(f"Clicked PO {po} -> details opened")
    s1.wait_until_idle(page, label="after selecting PO ")
    s4.dismiss_ok_popups(page)

    # 3) change Commodity Description
    if not fill_commodity(page, commodity):
        s3.fail(page, "commodity_mismatch", "Commodity Description does not hold the expected text.")
    s1.wait_until_idle(page, label="after commodity ")
    s4.dismiss_ok_popups(page)
    line, buyer = pack_line_of(page, po)
    return po, line, buyer



def run_to_step5(page, args):
    """Steps 1-4 of this file on an open session: identification -> Edit Items -> top PO ->
    Commodity Description. (The error-list / next-PO step was removed.) Returns (po, line, buyer)."""
    return run_to_commodity(page, args)


def main() -> int:
    print("step5 version 20 (error-list step removed)")
    args = build_parser().parse_args()
    if not s4.args_ok(args):
        return 1

    with sync_playwright() as p:
        browser, context, page = s4.open_session(p, args)
        try:                                            # let the page read/write the clipboard
            context.grant_permissions(["clipboard-read", "clipboard-write"])
        except PWError:
            pass
        if args.reprocess:
            run_reprocess(page, args)
        else:
            run_to_step5(page, args)
            page.screenshot(path=SHOT_DIR / "after_step5.png", full_page=True)
            print("Step 5 done -> screenshots/after_step5.png")
        context.storage_state(path=s1.STATE_FILE)
        if not s1.HEADLESS:
            input("Press Enter to close the browser...")
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
