import logging
from contextlib import contextmanager
from playwright.sync_api import sync_playwright
from .config import Settings


@contextmanager
def open_page(cfg: Settings):
    """Yields a Page. Reuses saved session cookies so repeat runs skip login."""
    with sync_playwright() as pw:
        # Prefer the Microsoft Edge that ships with Windows (no bundled browser needed);
        # fall back to Playwright's own Chromium if Edge is unavailable.
        launch_args = dict(headless=cfg.headless, args=["--start-maximized"])
        try:
            browser = pw.chromium.launch(channel="msedge", **launch_args)
        except Exception:
            browser = pw.chromium.launch(**launch_args)
        ctx_args = {"no_viewport": True} if not cfg.headless else {"viewport": {"width": 1920, "height": 1080}}
        if cfg.session_file.exists():
            ctx_args["storage_state"] = str(cfg.session_file)
        context = browser.new_context(**ctx_args)
        context.set_default_timeout(cfg.timeout_ms)

        def _on_dialog(d):
            # Playwright DISMISSES every JS dialog by default. A 'leave this page?' / confirm box that is dismissed
            # silently blocks the navigation (e.g. the left-menu 'Order Selection' link doing nothing). Accept + log it.
            try:
                logging.getLogger("rpa").warning(f"Browser dialog ({d.type}): {d.message[:200]!r} - accepted")
                d.accept()
            except Exception:
                pass
        context.on("dialog", _on_dialog)
        page = context.new_page()
        try:
            yield page
        finally:
            try:
                context.storage_state(path=str(cfg.session_file))
            except Exception:
                pass
            context.close()
            browser.close()
