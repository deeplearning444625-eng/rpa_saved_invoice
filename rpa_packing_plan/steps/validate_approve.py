"""
Steps 7-8 of the Packing Plan robot: on "Packing Plan - Preview" click Validate, wait until the button
turns into Approve, click Approve.

Runs AFTER the Preview step (the page must show the Packing Plan - Preview toolbar:
Links | Validate | Cancel | Edit | Refresh Order | Excel | Print / PDF).
Safe to run again: if the plan is already validated (Approve is showing) Validate is skipped.
"""
from __future__ import annotations

from core.step import Step


def _btn(text: str) -> list[str]:
    """Selectors for a Nexus toolbar button, whatever tag it is rendered with. Exact text only, so
    'Validate' never matches e.g. 'Validated' and 'Approve' never matches 'Approved'."""
    return [
        f'button:text-is("{text}")',
        f'a:text-is("{text}")',
        f'input[type="button"][value="{text}"]',
        f'input[type="submit"][value="{text}"]',
        f'[role="button"]:text-is("{text}")',
    ]


class ValidateApproveStep(Step):
    name = "validate_approve"
    approve = True     # main.py sets this to False for "validate only" runs (--flow validate without --approve)

    VALIDATE = _btn("Validate")
    APPROVE = _btn("Approve")

    def _visible(self, selectors: list[str]) -> bool:
        for frame in self.page.frames:
            for sel in selectors:
                try:
                    loc = frame.locator(sel)
                    for i in range(min(loc.count(), 10)):
                        if loc.nth(i).is_visible():
                            return True
                except Exception:
                    continue
        return False

    def _wait_until(self, selectors: list[str], timeout_ms: int, want_visible: bool) -> bool:
        waited = 0
        while waited < timeout_ms:
            self.ensure_active()
            if self._visible(selectors) == want_visible:
                return True
            self.page.wait_for_timeout(500)
            waited += 500
        return False

    def run(self) -> None:
        # a confirm box ("Are you sure?") may follow a click - accept it and log it
        self.page.on("dialog", lambda d: (self.log.info(f"Nexus dialog: {d.message!r} - accepted"), d.accept()))

        # ---- 7. Validate -------------------------------------------------
        if self._visible(self.APPROVE):
            self.log.info("Plan is already validated (Approve is showing) - skipping Validate")
        else:
            with self.timed("validate"):
                try:
                    btn = self.first_visible(self.VALIDATE, timeout=20000)
                except RuntimeError as e:
                    raise RuntimeError(f"Validate button not found on the Preview page.\n{e}") from None
                self.log.info("Step 7: clicking Validate")
                btn.click()
                self.page.wait_for_load_state("domcontentloaded")
                if not self._wait_until(self.APPROVE, 60000, True):
                    raise RuntimeError("Validate was clicked but the Approve button never appeared - the plan probably "
                                       f"has validation errors.\n{self.page_text(600)}")

        if not self.approve:
            self.log.info("Packing Plan validated (Approve not requested - left for you)")
            return

        # ---- 8. Approve --------------------------------------------------
        with self.timed("approve"):
            try:
                btn = self.first_visible(self.APPROVE, timeout=20000)
            except RuntimeError as e:
                raise RuntimeError(f"Approve button not found on the Preview page.\n{e}") from None
            self.log.info("Step 8: clicking Approve")
            btn.click()
            self.page.wait_for_load_state("domcontentloaded")
            if not self._wait_until(self.APPROVE, 60000, False):
                raise RuntimeError("Approve was clicked but the button is still there - the plan was NOT approved.\n"
                                   f"{self.page_text(600)}")
        self.log.info("Packing Plan validated and approved")
