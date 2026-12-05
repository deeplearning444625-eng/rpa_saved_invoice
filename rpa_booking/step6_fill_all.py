"""
RPA Booking SMS - Step 6: fill the Commodity Description of the TOP PO of the booking
  (runs steps 1-4 like step 5, clicks the first PO of the table and fills it)

The text is  "INV.NO <invoice> DD:<dd-MMM-yyyy> SEASON:<season> <product1>/<product2>/..."
The products come from the PO list file (jobs/<invoice>_<time>.json), written by the "Packing Plan"
tab of the dashboard from the DESCRIPTION column of the Excel file: every different product is joined
with "/" (--no-combine-top = only the top PO's own product).
The error-list / next-PO loop was removed: only the top PO is filled.
After the fill it clicks Preview, waits for the booking summary page, then Submit and waits until the status shows Active
(--no-submit stops at Preview).
Optional --save-pdf: save the booking PDF from the Nexus side bar into --pdf-dir (default: pdfs/).
A top PO that is not in the file is NOT filled; it is listed at the end and the exit code is 1.

Run:
  python step6_fill_all.py 629575697369 --comment SC260540 --date 2026-12-17 --season FW27-SMS --jobfile jobs/SC260540.json
  add --list to only print the PO -> text table (no browser, no login)
  without --jobfile the top PO gets --product
"""
import json
import re
import sys

import step1_login as s1
import step3_select_plan as s3
import step4_identification as s4
import step5_edit_items as s5
import textfmt
from playwright.sync_api import sync_playwright, Error as PWError

SHOT_DIR = s1.SHOT_DIR


def build_parser():
    ap = s5.build_parser()
    ap.add_argument("--jobfile", default="", help="JSON with the PO -> product text list (from the dashboard)")
    ap.add_argument("--no-combine-top", action="store_true",
                    help="top PO gets its own product only (default: all products joined with '/')")
    ap.add_argument("--wait-active", action="store_true",
                    help="after Submit wait until the status is Active (default: go straight on, e.g. to the PDF)")
    ap.add_argument("--no-submit", action="store_true",
                    help="stop at the Preview page (do not Submit)")
    ap.add_argument("--list", action="store_true", help="print the PO -> text table and exit (no browser)")
    return ap


def load_texts(path: str) -> dict:
    """{PO: product text} from the job file."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return {str(po).strip(): str(prod).strip() for po, prod in data.get("pos", {}).items() if str(prod).strip()}


def commodity_text(args, product: str) -> str:
    return s5.commodity_text(args.invoice or args.comment, args.date, args.season, product,
                             getattr(args, "inv_prefix", "INV.NO"))


def top_product(args, texts, po):
    """Product text of the TOP PO: every different product joined with '/' (None = PO not in the file)."""
    if texts is None:
        return args.product
    if po not in texts:
        return None
    return textfmt.combine_products(texts.values()) if not args.no_combine_top else texts[po]


def fill_one(page, args, texts, po, report, top=False) -> None:
    """Fill the Commodity Description of the PO whose details are open (top = first row of the table)."""
    if top:
        product = top_product(args, texts, po)
    else:
        product = texts.get(po) if texts is not None else args.product
    if not product:
        print(f"PO {po}: NOT in the PO list file -> left empty")
        report["not_in_file"].append(po)
        return
    text = commodity_text(args, product)
    print(f"PO {po}: {text}")
    ok = s5.fill_commodity(page, text)
    s1.wait_until_idle(page, label=f"after commodity {po} ")
    s4.dismiss_ok_popups(page)
    report["filled" if ok else "mismatch"].append(po)


def new_report() -> dict:
    return dict(filled=[], mismatch=[], not_in_file=[], hit_limit=False, previewed=False, submitted=False, pdf=None)


def fill_all(page, args, texts, report=None) -> dict:
    """Top PO only (the error-list / next-PO step was removed). `report` is filled as we go,
    so the caller can still print the progress if a step raises."""
    report = new_report() if report is None else report

    s4.fill_identification(page, args)
    s4.next_to_edit_items(page)                     # Next -> Edit Items, OK on pop-ups
    s4.dismiss_ok_popups(page)
    s1.wait_until_idle(page, label="Edit Items ")

    # first PO of the table
    po = s5.click_first_po(page)
    if po is None:
        print("DEBUG visible text sample:", s5._lines(page)[:60])
        s3.fail(page, "po_not_found", "No PO number (10 digits under Order #) found on the page.")
    if po == "":
        s3.fail(page, "po_not_opened", "Clicked the first PO but its details did not open.")
    print(f"Clicked PO {po} -> details opened")
    s1.wait_until_idle(page, label="after selecting PO ")
    s4.dismiss_ok_popups(page)
    fill_one(page, args, texts, po, report, top=True)

    # Preview = the booking is saved: only when the top PO really holds the new text
    if po in report["filled"]:
        s5.click_preview(page)
        s5.wait_preview_done(page, args.preview_timeout)
        report["previewed"] = True
        if not args.no_submit:                      # Submit, wait until the status is Active
            s5.submit_and_wait_active(page, args.active_timeout, wait_active=args.wait_active)
            report["submitted"] = True
        if args.save_pdf:                           # optional: booking PDF from the Nexus side bar
            report["pdf"] = s5.save_booking_pdf(
                page, args.pdf_dir, f"{args.invoice or args.comment}_{s5.booking_no(page)}",
                item_pattern=args.pdf_item)
    else:
        print("Preview NOT clicked: the top PO was not filled correctly.")
    return report


def print_report(args, texts, report) -> bool:
    total = len(report["filled"]) + len(report["mismatch"]) + len(report["not_in_file"])
    print("\n==== Step 6 summary ====")
    print(f"Invoice {args.invoice or args.comment}: {len(report['filled'])} PO(s) filled, {total} opened")
    if report["not_in_file"]:
        print("NOT in the PO list file (left empty):", ", ".join(report["not_in_file"]))
    if report["mismatch"]:
        print("Text did not match after typing (check them in Nexus):", ", ".join(report["mismatch"]))
    print("Preview page reached (booking summary page)." if report["previewed"]
          else "Preview page NOT reached.")
    if not args.no_submit:
        print(("Submitted - status is Active." if args.wait_active else "Submit clicked (status not waited for).")
              if report["submitted"] else "Submit NOT done.")
    if args.save_pdf:
        print(f"Booking PDF saved: {report['pdf']}" if report["pdf"] else "Booking PDF NOT saved.")
    done = report["previewed"] and (report["submitted"] or args.no_submit) and (report["pdf"] or not args.save_pdf)
    return bool(done) and not (report["not_in_file"] or report["mismatch"])


def main() -> int:
    print("step6 version 6 (top PO -> Preview -> Submit -> Active -> optional PDF)")
    args = build_parser().parse_args()
    texts = None
    if args.jobfile:
        try:
            texts = load_texts(args.jobfile)
        except (OSError, ValueError) as e:
            print(f"Cannot read the PO list file {args.jobfile}: {e}")
            return 1
        if not texts:
            print(f"The PO list file {args.jobfile} has no PO.")
            return 1

    if args.list:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date) or not (args.invoice or args.comment):
            print("--list needs --comment and --date yyyy-MM-dd")
            return 1
        if texts and not args.no_combine_top:
            print("TOP PO (first row) ->", commodity_text(args, textfmt.combine_products(texts.values())))
        for po, product in (texts or {}).items():
            print(po, "->", commodity_text(args, product))
        print(f"{len(texts or {})} PO(s)")
        return 0

    if not s4.args_ok(args):
        return 1

    with sync_playwright() as p:
        browser, context, page = s4.open_session(p, args)
        try:                                            # let the page read/write the clipboard
            context.grant_permissions(["clipboard-read", "clipboard-write"])
        except PWError:
            pass
        report = new_report()
        try:
            fill_all(page, args, texts, report)
        finally:                                        # also when a step fails halfway: show what was done
            ok = print_report(args, texts, report)

        name = re.sub(r"[^A-Za-z0-9_-]+", "_", args.invoice or args.comment)
        page.screenshot(path=SHOT_DIR / f"after_step6_{name}.png", full_page=True)
        print(f"Step 6 done -> screenshots/after_step6_{name}.png")
        context.storage_state(path=s1.STATE_FILE)
        if not s1.HEADLESS:
            input("Press Enter to close the browser...")
        browser.close()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
