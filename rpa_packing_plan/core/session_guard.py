"""Infor Nexus "session timed out" handling.

When the browser sits idle, Nexus replaces the page with a "Re-Activate" screen
("The session for <user> has timed out ... enter your Password and Access Code").
Every locator then fails and the job dies. This module detects that screen and
re-activates the session (password from .env, access code if NEXUS_ACCESS_CODE is set),
so the bot simply carries on.

Used from three places:
  * Step.__init__          -> install_guard(): Playwright auto-fixes it during any click/fill
  * Step polling helpers   -> reactivate(): first_visible / last_visible / find_any
  * LoginStep              -> reactivate(): right after opening the Nexus URL
"""
from __future__ import annotations

import re
import time

# Phrase that only the Re-Activate screen contains.
_TIMEOUT_TEXT = re.compile(r"session\s+for\s+.+?\s+has\s+timed\s+out", re.I)

# True when the page is the Re-Activate screen: timed-out text (or title) + password box + Re-Activate button.
_JS_DETECT = r"""() => {
  const txt = (document.body && document.body.innerText) || '';
  const title = (document.title || '').trim();
  const hasPw = !!document.querySelector("input[type='password']");
  const hasBtn = [...document.querySelectorAll("button, input[type='submit'], input[type='button'], a")]
      .some(e => /re-?activate/i.test(((e.innerText || e.value || '') + '').trim()));
  return (/has\s+timed\s+out/i.test(txt) || /^re-?activate$/i.test(title)) && hasPw && hasBtn;
}"""

_BTN_SEL = [
    "input[value='Re-Activate' i]",
    "button:text-matches('re-?activate', 'i')",
    "a:text-matches('re-?activate', 'i')",
    "[role='button']:text-matches('re-?activate', 'i')",
]
_CODE_SEL = [
    "input[placeholder*='Access Code' i]",
    "input[name*='access' i]",
    "input[id*='access' i]",
]
_ERR_SEL = "[class*='error' i]:visible, [role='alert']:visible"

_busy: set[int] = set()  # id(page) of pages that are being re-activated right now (stops recursion)


def is_timeout_page(page) -> bool:
    """True if `page` currently shows the Nexus Re-Activate screen."""
    try:
        return bool(page.evaluate(_JS_DETECT))
    except Exception:  # page navigating / closed
        return False


def _fill(loc, value: str) -> None:
    for _ in range(3):
        loc.click()
        loc.fill("")
        loc.press_sequentially(value, delay=25)
        if loc.input_value() == value:
            return
        loc.fill(value)
        if loc.input_value() == value:
            return
    raise RuntimeError("Could not fill a field on the Re-Activate page")


def reactivate(page, cfg, log, timeout_ms: int | None = None) -> bool:
    """If the Re-Activate screen is showing, fill the password (+ access code) and click Re-Activate.
    Returns True when a re-activation was done, False when the page was normal.
    Raises RuntimeError when Nexus refuses (wrong password, ...)."""
    key = id(page)
    if key in _busy or not is_timeout_page(page):
        return False
    _busy.add(key)
    timeout_ms = timeout_ms or getattr(cfg, "timeout_ms", 30000)
    try:
        log.warning("[yellow]Nexus session timed out - re-activating...[/yellow]")
        pw = page.locator("input[type='password']:visible").first
        pw.wait_for(state="visible", timeout=10000)
        _fill(pw, cfg.password)

        if getattr(cfg, "access_code", ""):
            for sel in _CODE_SEL:
                box = page.locator(sel + ":visible").first
                if box.count():
                    _fill(box, cfg.access_code)
                    log.info("    Access code filled")
                    break

        clicked = False
        for sel in _BTN_SEL:
            btn = page.locator(sel + ":visible").first
            if btn.count():
                btn.click()
                clicked = True
                break
        if not clicked:
            log.warning("Re-Activate button not found - pressing Enter instead")
            pw.press("Enter")

        # Success = the Re-Activate screen is gone.
        deadline = time.time() + timeout_ms / 1000
        while time.time() < deadline:
            page.wait_for_timeout(400)
            if not is_timeout_page(page):
                break
        else:
            err = page.locator(_ERR_SEL).first
            msg = err.inner_text().strip() if err.count() else "the Re-Activate page is still showing"
            raise RuntimeError(f"Re-Activate failed (check NEXUS_PASSWORD / NEXUS_ACCESS_CODE in .env): {msg}")

        try:
            page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
        except Exception:
            pass
        log.info("[bold green]Session re-activated[/bold green]")
        try:  # keep the fresh session for the next run
            page.context.storage_state(path=str(cfg.session_file))
        except Exception:
            pass
        return True
    finally:
        _busy.discard(key)


def install_guard(page, cfg, log) -> None:
    """Make Playwright re-activate automatically whenever the screen pops up during a click/fill/etc.
    Safe to call many times (installs once per page). Never raises."""
    if getattr(page, "_rpa_guard", False):
        return
    try:
        def _handler(_loc=None):
            reactivate(page, cfg, log)

        page.add_locator_handler(page.get_by_text(_TIMEOUT_TEXT), _handler, no_wait_after=True)
        page._rpa_guard = True  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001 - old Playwright etc.; polling fallback still works
        log.debug(f"Timeout guard not installed: {e}")
