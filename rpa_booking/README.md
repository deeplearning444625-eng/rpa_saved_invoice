# RPA Booking SMS

## First time only
1. Install Python 3.10+ (tick "Add Python to PATH").
2. Double-click **setup.bat** (installs packages + Chromium, creates `.env`).
3. Open `.env` in Notepad and fill in `NEXUS_USER`, `NEXUS_PASS`, `INFOR_URL`. Keep `HEADLESS=false`.

## Every run
Double-click **run_step5.bat**, type the Packing Plan ref, comment and cargo ready date.
Step 5 runs steps 1-4 first (login, create booking, select plan, identification).
When it finishes press Enter in the window to close the browser.

Or from a terminal:
    python step5_edit_items.py 609537759987 --comment "Inv number" --date 2026-10-19
    optional: --invoice "Inv number" --season FW27-SMS --product "WOMEN'S T-SHIRT"

## Packing Plan upload (all invoices in one go)
Open the dashboard -> **Packing Plan** tab -> upload the Packing Plan Excel.
- One booking per **Inv No.**: plan = PACKING PLAN, comment = Inv No., date = Customer Request Date, season = Season-Order (FW27-SMS).
- Invoices with an empty PACKING PLAN cell cannot run: type the number in the table, tick **Run**.
- Step 6 (`step6_fill_all.py`) fills the Commodity Description of EVERY PO, each from its own DESCRIPTION
  (text before the fabric content). A PO that is not in the file is left empty and reported.
- Test one invoice first: untick the others. Check the texts in "Preview the Commodity Description texts".
- Without a browser: `python step6_fill_all.py <plan> --comment SC260541 --date 2026-12-17 --season FW27-SMS --jobfile jobs/<file>.json --list`
- The `jobs` folder holds the PO lists the dashboard writes. Add `jobs/` to `.gitignore`.

## If something goes wrong
- Login fails / session expired: double-click **run_login_again.bat**.
- Look in the `screenshots` folder (e.g. po_search_not_found.png) and copy the console lines that start with `DEBUG`.

## Individual steps
1. step1_login.py  2. step2_create_booking.py  3. step3_select_plan.py <plan_ref>
4. step4_identification.py <plan_ref> --comment "..." --date yyyy-MM-dd
5. step5_edit_items.py <plan_ref> --comment "..." --date yyyy-MM-dd
   (version 12: copies the PO from the error message and pastes it in the Line Items search box)

Never share or commit `.env` or `auth_state.json` (they hold your login / session).
