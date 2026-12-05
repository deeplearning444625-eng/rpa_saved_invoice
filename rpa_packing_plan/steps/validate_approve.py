"""
Steps 7-8 of the Packing Plan robot: on "Packing Plan - Preview" click Validate, wait until the button
turns into Approve, click Approve.

Runs AFTER the Preview step (the page must show the Packing Plan - Preview toolbar:
Links | Validate | Cancel | Edit | Refresh Order | Excel | Print / PDF).
Safe to run again: if the plan is already validated (Approve is showing) Validate is skipped.

Optional PDF (main.py sets pdf_dir / pdf_name / pdf_only): after Validate/Approve the robot clicks
Print / PDF > Print This Page and saves the page as <pdf_dir>/<pdf_name>.pdf. With pdf_only it skips
Validate/Approve and only saves the PDF (for plans that are already approved).
"""
from __future__ import annotations

import base64
import re
from pathlib import Path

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
    pdf_dir = None     # main.py: folder -> also save the Packing Plan as PDF
    pdf_name = ""      # main.py: file name (invoice no.)
    pdf_only = False   # main.py: True -> skip Validate/Approve, only save the PDF
    skipped = False    # set True when the plan has neither Validate nor Approve (main.py then exits with code 3)

    VALIDATE = _btn("Validate")
    APPROVE = _btn("Approve")
    PRINT = ['button:has-text("Print / PDF")', 'a:has-text("Print / PDF")', '[role="button"]:has-text("Print / PDF")']
    PREVIEW_TAB = ['a:text-is("Preview")', '[role="tab"]:text-is("Preview")', 'li:text-is("Preview")', 'span:text-is("Preview")']
    # "Sign" pop-up that Nexus shows after Approve ("By clicking OK, you acknowledge signing the document")
    SIGN_OK = _btn("OK") + _btn("Ok") + [
        'button:text-matches("^\\s*ok\\s*$", "i")',
        'a:text-matches("^\\s*ok\\s*$", "i")',
        'input[type="button"][value="OK" i]',
        'input[type="submit"][value="OK" i]',
    ]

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

    def _open_preview_tab(self) -> None:
        """Some plans open on the wizard (Identification / Order Selection / Item Packing ... Preview tabs) instead of the
        Preview page. Validate / Approve / Print-PDF only exist on Preview, so click the Preview tab first."""
        ready = self.VALIDATE + self.APPROVE + self.PRINT
        if self._wait_until(ready, 6000, True):
            return                                           # already on the Preview page
        try:
            tab = self.first_visible(self.PREVIEW_TAB, timeout=6000)
        except RuntimeError:
            return                                           # no tab either - the normal "button not found" error follows
        self.log.info("Plan opened on another tab (not Preview) - clicking the Preview tab")
        tab.click()
        self.page.wait_for_load_state("domcontentloaded")
        if not self._wait_until(ready, 40000, True):
            self.log.info("Preview tab opened but it shows no Validate / Approve / Print button")

    def _log_plan_number(self) -> None:
        """Log 'PLAN_NUMBER=<n>' (read from 'Plan Ref Number' on the Preview page) - the UI writes it into the Excel."""
        try:
            m = re.search(r"Plan Ref Number\s*(\d{8,})", self.page_text(5000))
            if m:
                self.log.info(f"PLAN_NUMBER={m.group(1)}")
        except Exception:
            pass

    def _sign_if_asked(self) -> None:
        """After Approve Nexus may open the Sign pop-up. Click OK if it appears; if it does not (Approve went
        through without a signature) just carry on - nothing else to click."""
        waited = 0
        while waited < 15000:
            self.ensure_active()
            if self._visible(self.SIGN_OK):
                break
            if not self._visible(self.APPROVE):          # Approve already gone -> no signature needed
                self.log.info("No Sign pop-up - Approve needed no signature")
                return
            self.page.wait_for_timeout(300)
            waited += 300
        else:
            self.log.info("No Sign pop-up appeared - continuing")
            return
        ok = self.first_visible(self.SIGN_OK, timeout=5000)
        self.log.info("Sign pop-up: clicking OK")
        ok.click()
        self.page.wait_for_load_state("domcontentloaded")

    # ---- 9. Print / PDF > Print This Page > PDF file ---------------------
    def _save_pdf(self) -> None:
        try:
            self._save_pdf_inner()
        except Exception as e:
            raise RuntimeError(f"PDF step failed: {e}") from None

    def _save_pdf_inner(self) -> None:
        out_dir = Path(self.pdf_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", self.pdf_name or "packing_plan")
        out = out_dir / f"{safe}.pdf"
        ctx = self.page.context

        with self.timed("save_pdf"):
            # never let the browser open its own print dialog - we build the PDF ourselves
            ctx.add_init_script("window.print = () => {}")
            try:
                self.page.evaluate("window.print = () => {}")
            except Exception:
                pass

            menu = self.first_visible(
                ['button:has-text("Print / PDF")', 'a:has-text("Print / PDF")', '[role="button"]:has-text("Print / PDF")'],
                timeout=20000)
            self.log.info("Step 9: Print / PDF > Print This Page")
            menu.click()
            item = self.first_visible(
                ['a:text-is("Print This Page")', 'li:text-is("Print This Page")', ':text-is("Print This Page")'],
                timeout=10000)

            target = self.page
            try:
                with ctx.expect_page(timeout=15000) as info:    # "Print This Page" normally opens a new tab
                    item.click()
                target = info.value
                target.wait_for_load_state("load")
                target.wait_for_timeout(1500)
            except Exception:
                self.log.info("No new tab opened - printing the current page")

            try:
                try:
                    target.pdf(path=str(out), format="A4", print_background=True)
                except Exception as e1:
                    try:   # fallback: Chrome DevTools protocol
                        cdp = ctx.new_cdp_session(target)
                        data = cdp.send("Page.printToPDF", {"printBackground": True, "paperWidth": 8.27, "paperHeight": 11.69})
                        out.write_bytes(base64.b64decode(data["data"]))
                    except Exception:
                        raise RuntimeError(f"Could not create the PDF ({e1}). Run the robot headless.") from None
            finally:
                if target is not self.page:
                    try:
                        target.close()
                    except Exception:
                        pass

        if not out.exists() or out.stat().st_size < 1000:
            raise RuntimeError(f"PDF was not created or is empty: {out}")
        self.log.info(f"Packing Plan PDF saved: {out}")

    def run(self) -> None:
        # a confirm box ("Are you sure?") may follow a click - accept it and log it
        self.page.on("dialog", lambda d: (self.log.info(f"Nexus dialog: {d.message!r} - accepted"), d.accept()))

        self._open_preview_tab()   # plan opened on Identification / Item Packing ... -> go to Preview first
        self._log_plan_number()

        if not self.pdf_only and not self._visible(self.VALIDATE + self.APPROVE):
            # a plan needs Validate, Approve or both to continue; with neither there is nothing to do -> SKIP it
            type(self).skipped = True
            self.log.info("SKIPPED: no Validate and no Approve button on this plan (already approved, or not ready) - "
                          f"nothing done.\n{self.page_text(300)}")
            return

        if self.pdf_only:        # plan already validated/approved: only save the PDF
            self._save_pdf()
            return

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
            if self.pdf_dir:
                self._save_pdf()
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
            self._sign_if_asked()                        # Sign pop-up -> OK (skipped when there is none)
            if not self._wait_until(self.APPROVE, 60000, False):
                raise RuntimeError("Approve was clicked but the button is still there - the plan was NOT approved.\n"
                                   f"{self.page_text(600)}")
        self.log.info("Packing Plan validated and approved")
        if self.pdf_dir:
            self._save_pdf()
