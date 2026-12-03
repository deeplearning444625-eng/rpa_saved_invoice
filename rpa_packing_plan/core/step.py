from __future__ import annotations
import time as _time
from abc import ABC, abstractmethod
from contextlib import contextmanager
from playwright.sync_api import Page, Locator
from .config import Settings
from .session_guard import install_guard, reactivate


class Step(ABC):
    """Base class: every RPA step is one class with a run() method."""
    name = "step"

    def __init__(self, page: Page, cfg: Settings, log):
        self.page, self.cfg, self.log = page, cfg, log
        install_guard(page, cfg, log)  # auto Re-Activate when Nexus shows "session timed out"

    def ensure_active(self) -> bool:
        """If Nexus shows the "session timed out / Re-Activate" page, re-activate it. True if it did."""
        return reactivate(self.page, self.cfg, self.log)

    @abstractmethod
    def run(self) -> None: ...

    # --- timing: one machine-readable log line per phase; the dashboard reads "TIMING name=1.23s" ---
    def log_timing(self, phase: str, secs: float) -> None:
        self.log.info(f"TIMING {phase}={secs:.2f}s")

    @contextmanager
    def timed(self, phase: str):
        """with self.timed("search"): ...  -> logs how long the block took (also when it fails)."""
        t0 = _time.perf_counter()
        try:
            yield
        finally:
            self.log_timing(phase, _time.perf_counter() - t0)

    def first_visible(self, selectors: list[str], timeout: int = 10000) -> Locator:
        """Poll every selector in the page AND all iframes; return the first VISIBLE match
        (checks every match, not just the first one, so hidden duplicates don't block)."""
        import time
        deadline = time.time() + timeout / 1000
        while time.time() < deadline:
            if self.ensure_active():  # session expired while waiting -> fix it and keep looking
                deadline = max(deadline, time.time() + timeout / 1000)
            for frame in self.page.frames:
                for sel in selectors:
                    try:
                        loc = frame.locator(sel)
                        for i in range(min(loc.count(), 20)):
                            item = loc.nth(i)
                            if item.is_visible():
                                return item
                    except Exception:
                        continue
            self.page.wait_for_timeout(250)
        raise RuntimeError(f"No visible element for {selectors}\n{self.dump_inputs()}")

    def last_visible(self, selectors: list[str], timeout: int = 10000) -> Locator:
        """Like first_visible, but returns the LAST visible match of the first selector that
        has any (e.g. the bottom one of two identical buttons)."""
        import time
        deadline = time.time() + timeout / 1000
        while time.time() < deadline:
            if self.ensure_active():
                deadline = max(deadline, time.time() + timeout / 1000)
            for frame in self.page.frames:
                for sel in selectors:
                    try:
                        loc = frame.locator(sel)
                        vis = [loc.nth(i) for i in range(min(loc.count(), 20)) if loc.nth(i).is_visible()]
                        if vis:
                            return vis[-1]
                    except Exception:
                        continue
            self.page.wait_for_timeout(250)
        raise RuntimeError(f"No visible element for {selectors}\n{self.dump_inputs()}")

    def click_follow(self, loc, wait_ms: int = 1000):
        """Click, wait, and return the new Page if the click opened a new tab (else None)."""
        before = set(self.page.context.pages)
        loc.click()
        self.page.wait_for_timeout(wait_ms)
        new = [p for p in self.page.context.pages if p not in before]
        if new:
            target = new[-1]
            target.bring_to_front()
            target.wait_for_load_state("domcontentloaded")
            self.log.info("Opened in a new tab - switched to it")
            return target
        self.page.wait_for_load_state("domcontentloaded")
        return None

    def find_any(self, selectors: list[str]):
        """Return the first match even if hidden (or None). Used for last-resort clicks."""
        self.ensure_active()
        for frame in self.page.frames:
            for sel in selectors:
                try:
                    loc = frame.locator(sel)
                    if loc.count():
                        return loc.first
                except Exception:
                    continue
        return None

    def dump_inputs(self) -> str:
        """Debug helper: list every input on the page (and frames) with its attributes."""
        lines = [f"URL: {self.page.url}", f"Frames: {len(self.page.frames)}"]
        js = "els => els.map(e => ({type:e.type,name:e.name,id:e.id,ph:e.placeholder,aria:e.getAttribute('aria-label'),vis:!!(e.offsetWidth||e.offsetHeight)}))"
        for i, f in enumerate(self.page.frames):
            try:
                for d in f.eval_on_selector_all("input", js):
                    lines.append(f"  frame{i}: {d}")
            except Exception:
                pass
        try:
            links = self.page.eval_on_selector_all(
                "a", "els => els.filter(e => e.offsetWidth||e.offsetHeight).map(e => (e.innerText||'').trim()).filter(Boolean).slice(0,60)")
            lines.append(f"Visible links: {links}")
        except Exception:
            pass
        lines.append(f"Page says: {self.page_text()}")
        return "\n".join(lines)

    def page_text(self, limit: int = 300) -> str:
        """The first words the page shows (title + body), on one line - tells a login/verification/blocked page
        apart from the real Nexus screen when a selector cannot be found."""
        try:
            title = (self.page.title() or "").strip()
            body = self.page.evaluate("() => (document.body && document.body.innerText) || ''")
            text = " ".join(f"{title} | {body}".split())
            return text[:limit] or "(empty page)"
        except Exception:
            return "(could not read the page)"
