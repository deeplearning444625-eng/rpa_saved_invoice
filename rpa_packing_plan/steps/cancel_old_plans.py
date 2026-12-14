"""Cancel every Packing Plan of an order EXCEPT the last one (bottom row of the Plans & Shipments table).

Flow:  Login > Applications > Orders > search ONE PO > open the order > read the Plan/Shipment list.
  - only 1 plan  -> SKIPPED, nothing is cancelled (main.py exits with code 3)
  - 2+ plans     -> from the TOP row down to the second-last row: open the plan, toolbar Cancel > Cancel Document
                    (same click logic as ValidateApproveStep._cancel_plan), go back to the order, next plan.
                    The last plan is kept.
Plans whose row already says Cancelled / Deleted are ignored (they count neither as 'to cancel' nor as 'the last one').

Log lines read by the dashboard:  PLAN_LIST=a,b,c   PLAN_CANCELLED=a   CANCELLED_PLANS=a,b   KEPT_PLAN=c
"""
from __future__ import annotations

import re

from steps.find_order import FindOrderStep, _plan_selectors
from steps.validate_approve import ValidateApproveStep

_TWELVE = ("a[string-length(normalize-space(.))=12 and "
           "translate(normalize-space(.),'0123456789','')='']")
PLAN_LINKS = [
    f"xpath=//*[normalize-space(text())='Plan/Shipment']/following::{_TWELVE}",
    f"xpath=//*[contains(normalize-space(text()),'Plans & Shipments')]/following::{_TWELVE}",
]
GONE = re.compile(r"cancel|delet", re.I)      # status text of a plan that is already cancelled / deleted


class CancelOldPlansStep(FindOrderStep):
    name = "Cancel old Packing Plans (keep the last one)"
    skipped = False          # main.py: True -> exit code 3 (only 1 plan, or nothing could be cancelled)

    def _list_plans(self) -> list[str]:
        """Plan numbers of the order, top to bottom, without the ones that are already cancelled / deleted."""
        self.first_visible(_plan_selectors(""), timeout=40000)        # wait for the plan table
        for sel in PLAN_LINKS:
            plans: list[str] = []
            for frame in self.page.frames:
                try:
                    loc = frame.locator(sel)
                    n = min(loc.count(), 200)
                except Exception:
                    continue
                for i in range(n):
                    a = loc.nth(i)
                    try:
                        if not a.is_visible():
                            continue
                        no = (a.inner_text() or "").strip()
                        row = a.locator("xpath=ancestor::tr[1]")
                        row_txt = row.inner_text(timeout=2000) if row.count() else ""
                    except Exception:
                        continue
                    if GONE.search(row_txt):
                        self.log.info(f"    plan {no} is already cancelled / deleted - ignored")
                        continue
                    if no and no not in plans:
                        plans.append(no)
            if plans:
                return plans
        return []

    def run(self):
        pos = [p for p in re.split(r"[,\s;]+", self.cfg.po_number) if p]
        if not pos:
            raise RuntimeError("No PO number. Set PO_NUMBER in .env or run: py main.py --po 4502361398")
        po = pos[0]
        if len(pos) > 1:
            self.log.warning(f"Orders search takes one PO at a time - using {po}")

        self._to_order_folder(po)
        folder_page = self.page
        plans = self._list_plans()
        self.log.info("PLAN_LIST=" + ",".join(plans))
        if len(plans) < 2:
            type(self).skipped = True
            self.log.info(f"SKIPPED: the order has {len(plans)} Packing Plan(s) - the last one is always kept, "
                          "so there is nothing to cancel.")
            return self.page

        keep, todo = plans[-1], plans[:-1]
        self.log.info(f"{len(plans)} Packing Plans found - cancelling {len(todo)} from the top, keeping the last: {keep}")
        cancelled: list[str] = []
        for n, no in enumerate(todo, 1):
            if n > 1:                                     # back to the order for the next plan
                self.page = folder_page
                self._to_order_folder(po)
            self.log.info(f"Plan {n}/{len(todo)}: opening {no}")
            try:
                link = self.first_visible([f"xpath=//a[normalize-space(.)='{no}']"], timeout=40000)
            except RuntimeError:
                self.log.info(f"    plan {no} is no longer in the list - skipped")
                continue
            new_tab = self.click_follow(link)
            if new_tab:
                self.page = new_tab
            va = ValidateApproveStep(self.page, self.cfg, self.log)
            va.back_to_applications = False               # this step navigates itself
            va._open_preview_tab()
            ValidateApproveStep.skipped = False
            va._cancel_plan()
            if ValidateApproveStep.skipped:               # no Cancel button on this plan
                ValidateApproveStep.skipped = False
                self.log.info(f"    plan {no} has no Cancel button - left as it is")
            else:
                cancelled.append(no)
                self.log.info(f"PLAN_CANCELLED={no}")
            if new_tab:
                try:
                    self.page.close()
                except Exception:
                    pass
                self.page = folder_page

        self.log.info("CANCELLED_PLANS=" + ",".join(cancelled))
        self.log.info(f"KEPT_PLAN={keep}")
        if not cancelled:
            type(self).skipped = True
            self.log.info("SKIPPED: no plan could be cancelled")
        else:
            self.log.info(f"[bold green]Cancelled {len(cancelled)} Packing Plan(s), kept {keep}[/bold green]")
        return self.page
