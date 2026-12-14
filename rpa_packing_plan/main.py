"""RPA Create Packing Plan - entry point.  Run:  python main.py [--headless]"""
import argparse
import json
import sys
import time
from datetime import datetime

from rich.markup import escape
from core.browser import open_page
from core.config import Settings
from core.logger import get_logger
from steps.login import LoginStep
from steps.navigate import NavigateToPackingPlanStep
from steps.order_search import OrderSelectionStep, NextNextStep
from steps.find_order import FindOrderStep
from steps.item_packing import ItemPackingStep
from steps.invoice_packing import InvoicePackingStep
from steps.validate_approve import ValidateApproveStep
from steps.cancel_old_plans import CancelOldPlansStep

# Errors that retrying can never fix - stop immediately.
FATAL = ("Gross Weight shows", "must be numbers", "must be bigger", "No PO number", "No Pkg Code", "not found in the dropdown", "No order found", "not found in the Item Packing grid", "Carton file", "No orders found", "Login failed", "has been closed", "closed",
         # after Preview the plan already exists: a retry would create a SECOND Packing Plan, so never retry these
         "Validate was clicked", "Approve was clicked", "Validate button", "Approve button",
         "PDF step failed",
         # cancel flow: the plan may already be deleted, never click Cancel again on a retry
         "Cancel was clicked", "NOT cancelled", "Cancel Document")

# Add future steps here, in order.
# Flows: pick with --flow. "orders" is the default.
FLOWS = {
    "orders": [LoginStep, FindOrderStep, NextNextStep, ItemPackingStep],
    "print-scan-ship": [LoginStep, NavigateToPackingPlanStep, OrderSelectionStep],  # skipped by default
    # one run = one invoice: Login > Applications > Print-Scan-Ship > Create Packing Plan > Order selection (all POs)
    # > for every carton: Item Packing ... UPDATE > Order Selection > Next > Next ... > Preview
    "invoice": [LoginStep, NavigateToPackingPlanStep, OrderSelectionStep, InvoicePackingStep],
    # validate an EXISTING plan: Login > Applications > Orders > search ONE PO of the invoice > open the order > open the
    # Packing Plan (--plan, else the first plan with status New) > Validate [> Approve with --approve]
    "validate": [LoginStep, FindOrderStep, ValidateApproveStep],
    # cancel EVERY plan of the order except the last one (bottom row); an order with only 1 plan is skipped
    "cancel-old": [LoginStep, CancelOldPlansStep],
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--headless", action="store_true", help="run without a visible browser")
    ap.add_argument("--po", help="PO number(s), comma separated (overrides PO_NUMBER in .env)")
    ap.add_argument("--flow", choices=list(FLOWS), default=None, help="which step sequence to run (default: invoice with --cartons-file, else orders)")
    ap.add_argument("--cartons-file", help="invoice flow: JSON file with the cartons of ONE invoice [{no,pos,pkg,nw,gw,qty}]")
    ap.add_argument("--pkg", help="Pkg Code (TAC52) or box size (40x28x20 cm); overrides PKG_CODE in .env")
    ap.add_argument("--nw", help="Net weight (default 0.2); Net Net Weight is always the same value")
    ap.add_argument("--gw", help="Gross weight (default 0.8)")
    ap.add_argument("--plan", help="Plan/Shipment number to open (default: first plan with status New)")
    ap.add_argument("--only-pos", help="comma separated POs: tick only these rows on the Item Packing page (one carton of a multi-carton invoice)")
    ap.add_argument("--validate-approve", action="store_true",
                    help="invoice flow: after Preview also click Validate and then Approve in Nexus")
    ap.add_argument("--approve", action="store_true",
                    help="validate flow: after Validate also click Approve (without it the robot stops after Validate)")
    ap.add_argument("--pdf-dir", help="validate flow: also save the Packing Plan as PDF into this folder")
    ap.add_argument("--invoice", default="", help="validate flow: file name (invoice no.) for the PDF")
    ap.add_argument("--combine-name", default="Packing_Plans_COMBINED",
                    help="validate flow: name of the ONE combined PDF kept in --pdf-dir next to the single PDFs "
                         "(rebuilt after every saved PDF; empty string = do not build it)")
    ap.add_argument("--pdf-only", action="store_true",
                    help="validate flow: skip Validate/Approve, only save the PDF (plan already validated/approved)")
    ap.add_argument("--cancel", action="store_true",
                    help="validate flow: CANCEL (delete) the Packing Plan instead of validating it "
                         "(toolbar Cancel > Cancel Document). Cannot be combined with --approve / --pdf-dir / --pdf-only")
    ap.add_argument("--cancel-old", action="store_true",
                    help="cancel ALL Packing Plans of the order from the top row down, but KEEP the last one "
                         "(an order with only 1 plan is skipped). Cannot be combined with --cancel / --approve / --pdf-*")
    ap.add_argument("--fresh", action="store_true", help="ignore saved session")
    args = ap.parse_args()

    if args.pdf_only and not args.pdf_dir:
        print("--pdf-only needs --pdf-dir")
        return 2

    if args.cancel_old:
        # the dashboard always passes "--flow validate", so that (or none / cancel-old) is fine
        if args.flow not in (None, "validate", "cancel-old"):
            print("--cancel-old only works with the validate / cancel-old flow")
            return 2
        if args.cancel or args.approve or args.pdf_dir or args.pdf_only or args.plan:
            print("--cancel-old cannot be combined with --cancel, --approve, --pdf-dir, --pdf-only or --plan")
            return 2
        args.flow = "cancel-old"
    if args.cancel:
        if args.flow not in (None, "validate"):
            print("--cancel only works with the validate flow")
            return 2
        if args.approve or args.pdf_dir or args.pdf_only:
            print("--cancel cannot be combined with --approve, --pdf-dir or --pdf-only")
            return 2
        args.flow = "validate"

    cfg = Settings.load()
    if args.headless:
        object.__setattr__(cfg, "headless", True)
    if args.po:
        object.__setattr__(cfg, "po_number", args.po)
    if args.pkg:
        object.__setattr__(cfg, "pkg_code", args.pkg)
    if args.nw:
        object.__setattr__(cfg, "net_weight", args.nw)
    if args.gw:
        object.__setattr__(cfg, "gross_weight", args.gw)
    if args.plan:
        object.__setattr__(cfg, "plan_number", args.plan)
    if args.only_pos:
        object.__setattr__(cfg, "only_pos", args.only_pos)
    flow = args.flow or ("invoice" if args.cartons_file else "orders")
    if flow == "invoice":
        if not args.cartons_file:
            print("The invoice flow needs --cartons-file")
            return 2
        try:
            cartons = json.loads(open(args.cartons_file, encoding="utf-8").read())
            all_pos = list(dict.fromkeys(p for c in cartons for p in c["pos"]))
        except Exception as e:
            print(f"Carton file could not be read: {e}")
            return 2
        object.__setattr__(cfg, "cartons_file", args.cartons_file)
        object.__setattr__(cfg, "po_number", ",".join(all_pos))  # every PO of the invoice goes into the Order(s) box
    ValidateApproveStep.approve = bool(args.approve) if flow == "validate" else True   # validate flow: Approve is optional
    if flow == "validate":
        FindOrderStep.stop_at_plan = True      # stop on the plan page: 7/7 is Validate > Approve, not Add/Remove
        FindOrderStep.name = "Step 2 - Find order (Orders > PO > Apply > icon > Plan/Shipment)"
        ValidateApproveStep.pdf_dir = args.pdf_dir
        ValidateApproveStep.pdf_name = args.invoice
        ValidateApproveStep.pdf_only = bool(args.pdf_only)
        ValidateApproveStep.combine_name = args.combine_name
        ValidateApproveStep.cancel = bool(args.cancel)     # cancel mode: only click Cancel > Cancel Document
    steps = list(FLOWS[flow])
    if args.validate_approve:
        if flow != "invoice":
            print("--validate-approve only works with the invoice flow")
            return 2
        steps.append(ValidateApproveStep)   # steps 7-8: Validate, then Approve
    if args.fresh and cfg.session_file.exists():
        cfg.session_file.unlink()

    log = get_logger(cfg.logs_dir)
    if not cfg.po_number:
        if sys.stdin.isatty():
            entered = input("Enter PO number (e.g. 4502361398): ").strip()
            object.__setattr__(cfg, "po_number", entered)
        if not cfg.po_number:
            log.error("No PO number. Add PO_NUMBER=... to .env, or run: py main.py --po 4502361398")
            return 2
    if flow == "orders" and not cfg.pkg_code:
        if sys.stdin.isatty():
            entered = input("Enter Pkg Code (e.g. TAC52, or box size like 40x28x20 cm): ").strip()
            object.__setattr__(cfg, "pkg_code", entered)
        if not cfg.pkg_code:
            log.error("No Pkg Code. Add PKG_CODE=TAC52 to .env, or run: py main.py --pkg TAC52")
            return 2
    log.info(f"Loaded user: {cfg.username[:2]}***{cfg.username[-2:]} (password length {len(cfg.password)})")
    log.info("[bold cyan]RPA Create Packing Plan[/bold cyan] started")

    for attempt in range(1, cfg.retries + 2):
        try:
            with open_page(cfg) as page:
                try:
                    for step_cls in steps:
                        step = step_cls(page, cfg, log)
                        log.info(f"[bold]>> {step.name}[/bold]")
                        page = step.run() or page  # a step may switch to a new tab
                except Exception:
                    try:  # never let a failed screenshot hide the real error
                        shot = cfg.shots_dir / f"error_{datetime.now():%Y%m%d_%H%M%S}.png"
                        page.screenshot(path=str(shot), full_page=True)
                        log.error(f"Screenshot saved: {shot}")
                    except Exception:
                        log.error("Could not take a screenshot (the browser window was closed?)")
                    raise
            if flow == "cancel-old" and CancelOldPlansStep.skipped:
                log.info("[bold yellow]Skipped - the order has only 1 Packing Plan (nothing to cancel)[/bold yellow]")
                return 3
            if flow == "validate" and ValidateApproveStep.skipped:
                log.info("[bold yellow]Skipped - no Cancel button on the plan[/bold yellow]" if args.cancel else "[bold yellow]Skipped - no Validate / Approve button on the plan[/bold yellow]")
                return 3          # 3 = skipped (not a failure)
            log.info("[bold green]All steps completed[/bold green]")
            return 0
        except Exception as e:
            log.error(f"Attempt {attempt} failed: {escape(str(e))}")
            if attempt > cfg.retries or any(m in str(e) for m in FATAL):
                return 1
            time.sleep(2 * attempt)
    return 1


if __name__ == "__main__":
    sys.exit(main())
