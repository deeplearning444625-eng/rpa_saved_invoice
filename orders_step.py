"""
orders_step_fixes.py - corrected code for orders_step.py
=========================================================
HOW TO APPLY (copy into orders_step.py, same file, nothing else changes):

  A. At the top, add to the imports:            import time
  B. After the "STATE = ..." / flag lines, paste the block "NEW SETTINGS + NoRetry".
  C. Paste the block "NEW HELPERS" after wait_idle().
  D. REPLACE these existing functions with the versions below:
       packing_list_link, step_5_click_folder_icon, step_6_open_packing_list,
       step_12_approve, step_13_sign_ok, verify_signed
  E. In run_with_recovery(), inside "except Exception as e:", right AFTER the block
       if STATE["approved"]: ... return 2, ...
     add:
            if isinstance(e, NoRetry):
                print("Not repeated - a retry cannot fix this.")
                return 1, last
  (order_row, folder_icon, click_confirm, find_button, hawb_field stay as they are.
   click_confirm is still used by step 8 (Reopen confirm) - only Sign no longer uses it.)
"""

# =====================================================================
# B. NEW SETTINGS + NoRetry   (paste near the other settings)
# =====================================================================
ALLOW_MULTIPLE_PL = os.getenv("ALLOW_MULTIPLE_PL", "0") == "1"     # 1 = if several 'Packing List' rows, use the first
VERIFY_RELOAD = os.getenv("VERIFY_RELOAD", "1") != "0"             # 1 = after Ok, reload the page and check it is locked
SIGNED_STATUS_REGEX = os.getenv("SIGNED_STATUS_REGEX", "")         # optional, e.g. "Approved|Signed" (empty = not used)


class NoRetry(Exception):
    """A problem a retry cannot fix (2 order rows, 2 Packing Lists ...): the order ends as FAILED at once."""


# =====================================================================
# C. NEW HELPERS   (paste after wait_idle)
# =====================================================================
def _pause(page, ms):
    try:
        page.wait_for_timeout(ms)
    except Exception:                                   # page already closed
        time.sleep(ms / 1000.0)


def click_and_follow(page, loc):
    """Click `loc`. Returns the new tab if the click opened one, else `page`.
    Unlike the old expect_page code, a REAL click error (element not clickable, timeout) is raised, not hidden."""
    opened = []
    ctx = page.context

    def _on_page(p):
        opened.append(p)

    ctx.on("page", _on_page)
    try:
        loc.click()
        waited = 0
        while not opened and waited < 5_000:            # give a new tab up to 5 s to appear
            page.wait_for_timeout(250)
            waited += 250
    finally:
        try:
            ctx.remove_listener("page", _on_page)
        except Exception:
            pass
    if opened:
        target = opened[0]
        target.wait_for_load_state("domcontentloaded")
        print("  (opened in a new tab)")
        return target
    return page


def page_contains(page, text, timeout_ms=20_000):
    """True if `text` shows in the body of the page or of any iframe within timeout_ms."""
    waited = 0
    while waited <= timeout_ms:
        for fr in page.frames:
            try:
                if text in fr.locator("body").inner_text(timeout=2_000):
                    return True
            except Exception:
                continue
        _pause(page, 1_000)
        waited += 1_000
    return False


def unique_order_row(page, order_no):
    """The ONE result row of the order. If 2 or more rows contain the order number -> NoRetry (check by hand).
    Only innermost rows are counted, so wrapper tables do not count as extra rows."""
    pools = [
        page.locator("tr:not(:has(tr))").filter(has_text=order_no),
        page.locator("[role='row']:not(:has([role='row']))").filter(has_text=order_no),
    ]
    for pool in pools:
        try:
            pool.first.wait_for(state="visible", timeout=5_000)
        except Exception:
            continue
        rows = pool.locator("visible=true")
        n = rows.count()
        if n == 1:
            return rows.first
        if n > 1:
            raise NoRetry("%d result rows contain order %s - check by hand" % (n, order_no))
    return order_row(page, order_no)                    # old logic as the last fallback


# =====================================================================
# D. REPLACEMENT FUNCTIONS
# =====================================================================
def packing_list_link(page, type_text="Packing List"):
    """The Plan/Shipment number link of the 'Plans & Shipments' row whose Type is 'Packing List'.
    NEW: more than one such row -> NoRetry (unless ALLOW_MULTIPLE_PL=1), so the wrong one is never reopened."""
    heading = page.get_by_text("Plans & Shipments", exact=True).locator("visible=true").first
    heading.wait_for(state="visible", timeout=30_000)
    page.wait_for_timeout(1_500)                        # let the table finish loading before counting
    n = heading.locator("xpath=following::td[normalize-space(.)='%s']" % type_text).count()
    if n > 1:
        if not ALLOW_MULTIPLE_PL:
            raise NoRetry("%d '%s' rows found - check by hand (ALLOW_MULTIPLE_PL=1 uses the first one)"
                          % (n, type_text))
        print("  WARNING: %d '%s' rows - using the first one" % (n, type_text))
    rows = [
        heading.locator("xpath=following::td[normalize-space(.)='%s'][1]/ancestor::tr[1]" % type_text),
        page.get_by_text(type_text, exact=True).locator("visible=true").first
            .locator("xpath=ancestor::tr[1]"),
    ]
    for row in rows:
        try:
            row.wait_for(state="visible", timeout=5_000)
            link = row.locator("td").first.locator("a").first
            if not link.count():
                link = row.locator("a").first
            link.wait_for(state="visible", timeout=5_000)
            return link
        except Exception:
            continue
    raise PWTimeout("No '%s' row with a Plan/Shipment link found" % type_text)


def step_5_click_folder_icon(page, order_no):
    """5 - click the folder icon of the order's row.
    NEW: exactly one row required; a real click error is not hidden; the opened page must show the order number.
    Returns the page to continue on."""
    row = unique_order_row(page, order_no)
    icon = folder_icon(row)
    icon.wait_for(state="visible", timeout=10_000)
    before = page.url
    target = click_and_follow(page, icon)
    wait_idle(target)
    if reactivate(target):
        print("  session had timed out - re-activated")
    reload_if_bad_gateway(target)
    print("5 Folder icon clicked")
    print("  page title:", target.title())
    print("  url       :", target.url)
    if target is page and target.url == before:
        print("  (url did not change - check debug_orders_done.png to see what opened)")
    if not page_contains(target, order_no):
        raise RuntimeError("the opened page does not show order %s - wrong page?" % order_no)
    return target


def step_6_open_packing_list(page):
    """6 - click the number of the (one) 'Packing List' row.
    NEW: one-row check (in packing_list_link), real click errors raised, the opened page must show the shipment number.
    Returns the page to continue on."""
    link = packing_list_link(page)
    shipment_no = (link.inner_text() or "").strip()
    print("  Packing List shipment:", shipment_no)
    before = page.url
    target = click_and_follow(page, link)
    wait_idle(target)
    if reactivate(target):
        print("  session had timed out - re-activated")
    reload_if_bad_gateway(target)
    print("6 Packing List opened:", shipment_no)
    print("  page title:", target.title())
    print("  url       :", target.url)
    if target is page and target.url == before:
        print("  (url did not change - check debug_orders_done.png to see what opened)")
    if shipment_no and not page_contains(target, shipment_no):
        raise RuntimeError("the opened page does not show shipment %s - wrong page?" % shipment_no)
    return target


def step_12_approve(page):
    """12 - click 'Approve'. Returns True if clicked (False with --no-approve). A 'Sign' pop-up follows.
    NEW: the point-of-no-return flag is set BEFORE the click, so even if the click raises an error after it was
    sent, the order is never approved a second time (it ends as CHECK instead)."""
    btn = find_button(page, "Approve")
    if NO_APPROVE:
        print("12 --no-approve - Approve button found, NOT clicked")
        return False
    btn.scroll_into_view_if_needed()
    STATE["approved"] = True                            # <-- before the click
    btn.click()
    wait_idle(page)
    if reactivate(page):
        print("  session had timed out - re-activated")
    print("12 Approve clicked")
    return True


SIGN_TITLE = re.compile(r"ACKNOWLEDGE\s+SIGNATURE", re.I)
OK_NAME = re.compile(r"^\s*ok\s*$", re.I)


def wait_popup_closed(page, fr, heading, timeout_ms=60_000):
    """True when the pop-up is gone (frame removed / window closed / heading not visible)."""
    waited = 0
    while waited <= timeout_ms:
        if popup_gone(fr):
            return True
        try:
            if not heading.is_visible():
                return True
        except Exception:                               # frame detached = pop-up gone
            return True
        _pause(page, 1_000)
        waited += 1_000
    return False


def step_13_sign_ok(page):
    """13 - in the 'Sign' pop-up click 'Ok' EXACTLY ONCE (Notes stay empty).
    NEW: no 4-method click chain (that could sign twice). One click, then a long wait for the pop-up to close.
    If the click fails or the pop-up does not close, it is NOT clicked again -> status CHECK (look by hand)."""
    fr, heading = find_confirm_popup(page, title=SIGN_TITLE)
    where = "main page" if fr is page.main_frame else "iframe " + fr.url[:80]
    print("  Sign pop-up found in:", where)
    box = heading.locator("xpath=ancestor::*[.//*[normalize-space(.)='Cancel'] or .//input[@value='Cancel']][1]")
    candidates = [
        ("pop-up box / button role", box.get_by_role("button", name=OK_NAME)),
        ("pop-up box / exact text",  box.get_by_text(OK_NAME).locator("visible=true").first),
        ("pop-up box / input value", box.locator("input[value='Ok' i]")),
        ("frame button role",        fr.get_by_role("button", name=OK_NAME).locator("visible=true").last),
        ("frame exact text",         fr.get_by_text(OK_NAME).locator("visible=true").last),
    ]
    btn = how = None
    for name, loc in candidates:
        try:
            loc.first.wait_for(state="visible", timeout=4_000)
            btn, how = loc.first, name
            break
        except Exception:
            continue
    if btn is None:
        raise PWTimeout("'Ok' button not found in the Sign pop-up")
    print("  Ok button found via:", how)
    try:
        print("  button html:", btn.evaluate("e => e.outerHTML.slice(0, 200)"))
    except Exception:
        pass
    if NO_SIGN:
        print("13 --no-sign - Sign pop-up found, Ok NOT clicked")
        return

    try:                                                # ONE click only
        btn.click(timeout=10_000)
    except Exception as e:
        if not popup_gone(fr):                          # click error and pop-up still open: do NOT try again
            raise RuntimeError("Ok click failed and the Sign pop-up is still open (not repeated): "
                               + (str(e).splitlines()[0][:150] if str(e) else type(e).__name__))
        print("  pop-up closed during the click (normal: the button closes its own window)")
    if not wait_popup_closed(page, fr, heading, 60_000):
        raise PWTimeout("Sign pop-up still open 60 s after the single Ok click - NOT clicked again")

    wait_idle(page)
    if reactivate(page):
        print("  session had timed out - re-activated")
    reload_if_bad_gateway(page)
    print("13 Ok clicked (once)")
    print("  page title:", page.title())
    print("  url       :", page.url)
    if VERIFY_SIGN:
        verify_signed(page)
        print("  verified: the approval went through")
    else:
        print("  (VERIFY_SIGN=0 - the result of the signature was not checked)")


def verify_signed(page, timeout_ms=VERIFY_TIMEOUT_MS):
    """After 'Ok'. Raises if the approval cannot be confirmed -> the order ends as CHECK (never as DONE).
    Phase 1: the Sign pop-up is gone for 3 checks in a row AND no error page (502/503/504) is showing.
    Phase 2 (VERIFY_RELOAD=1): RELOAD the page from the server and check it is locked: the Packing List page is
             showing, the HAWB box is no longer editable and there is no Approve button.
    Phase 3 (optional, SIGNED_STATUS_REGEX): the page text must match the status regex."""
    # ---- phase 1
    waited, stable = 0, 0
    while waited <= timeout_ms:
        if is_bad_gateway(page):                        # an error page is NOT proof of success
            stable = 0
        elif _visible_anywhere(page, lambda f: f.get_by_text(SIGN_TITLE)):
            stable = 0
        else:
            stable += 1
        if stable >= 3:
            break
        _pause(page, 1_000)
        waited += 1_000
    else:
        raise PWTimeout("after Ok the Sign pop-up or an error page is still showing after %ds - "
                        "signature not confirmed" % (timeout_ms // 1000))

    # ---- phase 2: fresh state from the server
    if VERIFY_RELOAD:
        try:
            page.reload(wait_until="domcontentloaded")
        except PWTimeout:
            pass
        wait_idle(page)
        if reactivate(page):
            print("  session had timed out - re-activated")
        reload_if_bad_gateway(page)
        _pause(page, 2_000)
        if not _visible_anywhere(page, lambda f: f.get_by_text(re.compile(r"HAWB\s+Number", re.I))):
            raise PWTimeout("cannot confirm the approval: the Packing List page is not showing after reload "
                            "(set VERIFY_RELOAD=0 if the locked page has no HAWB label)")
        try:
            hawb_field(page, timeout_ms=3_000)
        except PWTimeout:
            pass                                        # no editable HAWB box = page is locked = good
        else:
            raise PWTimeout("after reload the HAWB box is still editable - the order is NOT approved")
        if _visible_anywhere(page, lambda f: f.get_by_role("button", name="Approve", exact=True)):
            raise PWTimeout("after reload the Approve button is still showing - the order is NOT approved")

    # ---- phase 3: optional status text
    if SIGNED_STATUS_REGEX:
        rx = re.compile(SIGNED_STATUS_REGEX, re.I)
        found = False
        for fr in page.frames:
            try:
                if rx.search(fr.locator("body").inner_text(timeout=3_000)):
                    found = True
                    break
            except Exception:
                continue
        if not found:
            raise PWTimeout("status text /%s/ not found on the page after Ok" % SIGNED_STATUS_REGEX)
