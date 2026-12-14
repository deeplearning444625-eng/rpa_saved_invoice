"""
Steps 7-8 of the Packing Plan robot: on "Packing Plan - Preview" click Validate, wait until the button
turns into Approve, click Approve.

Runs AFTER the Preview step (the page must show the Packing Plan - Preview toolbar:
Links | Validate | Cancel | Edit | Refresh Order | Excel | Print / PDF).
Safe to run again: if the plan is already validated (Approve is showing) Validate is skipped.

Cancel mode: with cancel = True (main.py: --flow cancel) the robot skips Validate/Approve/PDF and clicks the toolbar
Cancel button on the Preview page (confirming the Nexus "are you sure" box), then checks the plan is cancelled.
It never cancels unless cancel = True, and a plan that has no Cancel button (already cancelled) is SKIPPED.

Optional PDF (main.py sets pdf_dir / pdf_name / pdf_only): after Validate/Approve the robot clicks
Print / PDF > Print This Page and saves the "Packing Plan - Print Options" page as <pdf_dir>/<pdf_name>.pdf.
With pdf_only it skips Validate/Approve and only saves the PDF (for plans that are already approved).

Combined PDF: after every saved PDF the robot also (re)builds ONE combined file in the same folder
(<pdf_dir>/<combine_name>.pdf = every other PDF in the folder, sorted by file name, with a bookmark per file).
Set combine_name = "" (main.py: --combine-name "") to switch it off.

PDF note: "Print This Page" does NOT open a new tab. Nexus shows an in-page pop-up (modal) that holds the
print view in an iframe. Printing the main page therefore gives the whole Preview page plus a clipped
pop-up. The robot now finds that iframe, opens its URL in its own tab and prints only that.
"""
from __future__ import annotations

import base64
import os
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
    combine_name = "Packing_Plans_COMBINED"   # main.py --combine-name; "" = do not build the combined PDF
    cancel = False     # main.py: True -> only CANCEL the plan (toolbar Cancel button); no Validate/Approve/PDF
    back_to_applications = True   # after a cancel click Applications so the next invoice starts from the menu
    skipped = False    # set True when the plan has neither Validate nor Approve (main.py then exits with code 3)

    VALIDATE = _btn("Validate")
    APPROVE = _btn("Approve")
    CANCEL = _btn("Cancel")
    # "Cancel Document" pop-up (Notes optional, option "Delete this Packing Plan." pre-selected).
    # text-is = exact text, so the neighbour button "Do NOT Cancel Document" is never matched.
    CANCEL_CONFIRM = _btn("Cancel Document")
    # top-bar link used to go back to the Applications menu (the loop over the next invoice starts there)
    APPLICATIONS = ['a:text-is("Applications")', '[role="menuitem"]:text-is("Applications")',
                    'button:text-is("Applications")', 'span:text-is("Applications")']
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

    def _plan_text_all(self) -> str:
        """Visible text of the page and all its frames (the PO Summary can be in a frame)."""
        parts = []
        for fr in self.page.frames:
            try:
                parts.append(fr.inner_text("body", timeout=5000))
            except Exception:
                continue
        return "\n".join(parts)

    def _log_plan_number(self) -> None:
        """Log 'PLAN_NUMBER=<n>' (read from 'Plan Ref Number' on the Preview page) - the UI writes it into the Excel.
        Also log 'PLAN_POS=<po>,<po>,...' = the POs inside THIS plan (PO Summary table). An invoice with more than 100 POs
        is created as 2 plans (Split run); the UI uses PLAN_POS to write each plan number only on its own PO rows."""
        try:
            m = re.search(r"Plan Ref Number\s*(\d{8,})", self.page_text(5000))
            if m:
                self.log.info(f"PLAN_NUMBER={m.group(1)}")
        except Exception:
            pass
        try:
            txt = self._plan_text_all()
            a = txt.find("PO Summary")
            b = txt.find("Package Detail", a if a >= 0 else 0)
            section = txt[a:b] if a >= 0 and b > a else txt
            pos = list(dict.fromkeys(re.findall(r"(?m)^\s*(\d{10})\b", section)))
            if pos:
                self.log.info("PLAN_POS=" + ",".join(pos))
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

    # ---- Cancel the packing plan -----------------------------------------
    def _toolbar_cancel(self):
        """The toolbar Cancel button (Links | Validate | Cancel | Edit ...), or None. Only looked for on the main page,
        so a 'Cancel' inside a pop-up (Sign / confirm box) is never mistaken for it."""
        for sel in self.CANCEL:
            try:
                loc = self.page.main_frame.locator(sel)
                for i in range(min(loc.count(), 10)):
                    if loc.nth(i).is_visible():
                        return loc.nth(i)
            except Exception:
                continue
        return None

    def _cancel_plan(self) -> None:
        with self.timed("cancel"):
            btn = self._toolbar_cancel()
            if btn is None:
                type(self).skipped = True
                self.log.info("SKIPPED: no Cancel button on this plan (already cancelled, or not cancellable) - "
                              f"nothing done.\n{self.page_text(300)}")
                return
            self.log.info("Cancel mode: clicking Cancel")
            btn.click()
            self.page.wait_for_load_state("domcontentloaded")
            # "Cancel Document" pop-up: leave the default option (Delete this Packing Plan.) and click Cancel Document
            try:
                ok = self.first_visible(self.CANCEL_CONFIRM, timeout=15000)
            except RuntimeError:
                raise RuntimeError("Cancel was clicked but the 'Cancel Document' pop-up never appeared.\n"
                                   f"{self.page_text(400)}") from None
            self.log.info("Cancel Document pop-up: clicking Cancel Document")
            ok.click()
            self.page.wait_for_load_state("domcontentloaded")
            # success = Validate/Approve are gone or the page says cancelled
            done = False
            waited = 0
            while waited < 30000 and not done:
                self.ensure_active()
                txt = self._plan_text_all()
                done = (not self._visible(self.VALIDATE + self.APPROVE)) or bool(re.search(r"cancell?ed", txt, re.I))
                if not done:
                    self.page.wait_for_timeout(500)
                    waited += 500
            if not done:
                raise RuntimeError("Cancel was clicked but the plan still shows Validate / Approve - "
                                   f"it was NOT cancelled.\n{self.page_text(600)}")
        self.log.info("Packing Plan cancelled")
        if self.back_to_applications:
            try:
                self.first_visible(self.APPLICATIONS, timeout=10000).click()
                self.page.wait_for_load_state("domcontentloaded")
                self.log.info("Back on Applications - ready for the next invoice")
            except Exception as e:
                self.log.info(f"Could not click Applications ({e}) - the next invoice step navigates itself")

    # ---- 9. Print / PDF > Print This Page > PDF file ---------------------
    def _find_print_frame(self, timeout_ms: int):
        """Return the iframe of the 'Print This Page' pop-up (the one that contains 'Print Options'), or None."""
        waited = 0
        while waited < timeout_ms:
            self.ensure_active()
            for fr in self.page.frames:
                if fr == self.page.main_frame:
                    continue
                try:
                    if "Print Options" in fr.inner_text("body", timeout=1000):
                        return fr
                except Exception:
                    continue
            self.page.wait_for_timeout(500)
            waited += 500
        return None

    def _check_pdf(self, out: Path) -> None:
        """Fail loudly if the saved PDF is the Preview page instead of the Print Options page.
        Needs 'pypdf' (pip install pypdf); if it is not installed the check is skipped."""
        try:
            from pypdf import PdfReader
        except Exception:
            self.log.info("pypdf not installed - PDF content check skipped (pip install pypdf)")
            return
        try:
            text = "\n".join((p.extract_text() or "") for p in PdfReader(str(out)).pages)
        except Exception as e:
            self.log.info(f"PDF content check skipped (could not read the PDF: {e})")
            return
        if "Print Options" not in text or "Packing Plan - Preview" in text:
            raise RuntimeError("saved PDF is not the 'Packing Plan - Print Options' page "
                               "(it looks like the Preview page / a clipped pop-up)")

    def _combine_pdfs(self, out_dir: Path) -> None:
        """(Re)build ONE combined PDF with every other PDF in out_dir (sorted by name, one bookmark per file).
        Written to a temp file and then swapped in, so a half-written combined file never exists.
        A problem here only logs a warning - the single PDF is already saved and must not be lost."""
        if not self.combine_name:
            return
        try:
            from pypdf import PdfReader, PdfWriter
        except Exception:
            self.log.warning("pypdf not installed - combined PDF not updated (pip install pypdf)")
            return
        try:
            cname = re.sub(r"[^A-Za-z0-9_.-]", "_", self.combine_name)
            combined = out_dir / f"{cname}.pdf"
            files = sorted((f for f in out_dir.glob("*.pdf") if f.name.lower() != combined.name.lower()),
                           key=lambda f: f.name.lower())
            writer = PdfWriter()
            used = 0
            for f in files:
                try:
                    reader = PdfReader(str(f))
                    start = len(writer.pages)
                    for pg in reader.pages:
                        writer.add_page(pg)
                    writer.add_outline_item(f.stem, start)
                    used += 1
                except Exception as e:
                    self.log.warning(f"Combined PDF: skipped unreadable file {f.name}: {e}")
            if not used:
                return
            tmp = out_dir / f"{cname}.tmp"
            with open(tmp, "wb") as fh:
                writer.write(fh)
            os.replace(tmp, combined)
            self.log.info(f"Combined PDF updated: {combined} ({used} file(s), {len(writer.pages)} page(s))")
        except Exception as e:
            self.log.warning(f"Combined PDF could not be built: {e}")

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

            target = None
            try:     # some Nexus builds open a new tab - give it a short chance (was 15 s, now 3 s)
                with ctx.expect_page(timeout=3000) as info:
                    item.click()
                target = info.value
                target.wait_for_load_state("load")
                target.wait_for_timeout(1500)
                self.log.info("Print This Page opened a new tab")
            except Exception:
                target = None    # normal case: Nexus opens an in-page pop-up with an iframe

            if target is None:
                frame = self._find_print_frame(20000)
                if frame is None:
                    raise RuntimeError("Print This Page was clicked but the print view (Print Options) never appeared")
                url = frame.url or ""
                self.log.info(f"Print view found in a pop-up iframe - printing only that: {url[:120]}")
                target = ctx.new_page()          # same context = same login cookies
                if url.startswith("http"):
                    target.goto(url, wait_until="load")
                else:                            # about:blank / srcdoc fallback
                    target.set_content(frame.content())
                target.wait_for_timeout(1500)

            try:
                try:
                    target.pdf(path=str(out), format="A4", print_background=True,
                               margin={"top": "10mm", "bottom": "10mm", "left": "8mm", "right": "8mm"})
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
        self._check_pdf(out)
        self.log.info(f"Packing Plan PDF saved: {out}")
        self._combine_pdfs(out_dir)

    def run(self) -> None:
        # a confirm box ("Are you sure?") may follow a click - accept it and log it
        self.page.on("dialog", lambda d: (self.log.info(f"Nexus dialog: {d.message!r} - accepted"), d.accept()))

        self._open_preview_tab()   # plan opened on Identification / Item Packing ... -> go to Preview first
        self._log_plan_number()

        if self.cancel:          # cancel mode: nothing else is done
            self._cancel_plan()
            return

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
