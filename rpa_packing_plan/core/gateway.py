"""Gateway-error recovery: if Nexus (Cloudflare) shows "Bad gateway" 502 / 503 / 504, refresh the page until it
loads. If the page is fine, do nothing and return immediately (skipped).

Put this file at:  core/gateway.py
Use it from any step:

    from core.gateway import refresh_if_gateway_error
    refresh_if_gateway_error(self.page, self.log)
"""
import time

# Text that Cloudflare / the web server shows for a gateway problem (compared in lower case).
_GATEWAY_MARKERS = (
    "bad gateway",
    "error code 502",
    "error code 503",
    "error code 504",
    "gateway time-out",
    "gateway timeout",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway",
    "web server reported a bad gateway",
)


def is_gateway_error(page) -> bool:
    """True when the current page is a 502/503/504 gateway error page."""
    try:
        title = (page.title() or "").lower()
        body = page.evaluate(
            "() => ((document.body && document.body.innerText) || '').slice(0, 800)"
        ).lower()
    except Exception:
        return False
    text = f"{title} {body}"
    return any(marker in text for marker in _GATEWAY_MARKERS)


def refresh_if_gateway_error(page, log=None, max_retries: int = 6, base_wait_s: float = 3.0) -> bool:
    """If the page shows a gateway error, click refresh (reload) up to `max_retries` times, waiting a bit longer
    each time. Returns:
        False - no gateway error, nothing was done (skipped)
        True  - there was a gateway error and a refresh fixed it
    Raises RuntimeError if the error is still there after all retries.
    """
    if not is_gateway_error(page):
        return False

    for attempt in range(1, max_retries + 1):
        wait_s = min(base_wait_s * attempt, 20)
        if log:
            log.warning(f"Bad gateway (502) - refresh {attempt}/{max_retries} in {wait_s:.0f}s")
        page.wait_for_timeout(int(wait_s * 1000))
        try:
            # a real browser refresh: it repeats the request that got the 502 (re-opening the URL could land on a
            # different page, e.g. the read-only Preview instead of the Nexus page you were working on)
            page.reload(wait_until="domcontentloaded")
        except Exception as e:
            msg = str(e)
            if "ERR_ABORTED" not in msg and "interrupted" not in msg.lower():
                if log:
                    log.warning(f"Refresh failed: {msg.splitlines()[0]}")
            time.sleep(0.5)
        if not is_gateway_error(page):
            if log:
                log.info("[green]Gateway error cleared after refresh[/green]")
            return True

    raise RuntimeError(
        f"Nexus still shows a gateway error (502) after {max_retries} refreshes - Nexus server problem. "
        f"URL: {page.url}. Try again in a few minutes."
    )
