"""
Booking robot page (Infor Nexus: Vendor Booking by Packing Plan + Cancel bookings) for app_streamlit.py.

Files needed: this file + the folder rpa_booking/ next to it (step1..step6, step_cancel_booking, textfmt, dashboard).
Layout: left = inputs (numbered steps, one tab per input type), right = progress, results, saved PDFs, log.
Login: NEXUS_USER_4 / NEXUS_PASS_4 (falls back to NEXUS_USER / NEXUS_PASS) and INFOR_URL, in .env or Streamlit Secrets."""
Booking robot page (Infor Nexus: Vendor Booking by Packing Plan + Cancel bookings) for app_streamlit.py.

Files needed: this file + the folder rpa_booking/ next to it (step1..step6, step_cancel_booking, textfmt, dashboard).
Layout: left = inputs (numbered steps, one tab per input type), right = progress, results, saved PDFs, log.
Login: NEXUS_USER_4 / NEXUS_PASS_4 (falls back to NEXUS_USER / NEXUS_PASS) and INFOR_URL, in .env or Streamlit Secrets.
Optional: SEASON, PRODUCT_DESC, AUTO_CONFIRM_POPUP.

app_streamlit.py uses:
    from booking_page import render_booking, is_busy
    render_booking(other_busy=...)
"""
import hashlib
import importlib.util
import os
import re
import sys
from datetime import datetime
from pathlib import Path

import streamlit as st
from dotenv import dotenv_values

BASE = Path(__file__).parent
FOLDER = BASE / "rpa_booking"
IS_WINDOWS = os.name == "nt"
_MOD = "booking_dashboard"


# ---------------------------------------------------------------- engine (rpa_booking/dashboard.py)
def _engine():
    """Load rpa_booking/dashboard.py once. It stays in sys.modules, so its RUNS / BATCH survive Streamlit reruns."""
    if _MOD in sys.modules:
        return sys.modules[_MOD]
    if not (FOLDER / "dashboard.py").exists():
        raise FileNotFoundError(f"Folder not found: {FOLDER} (copy the rpa_booking folder next to this app)")
    spec = importlib.util.spec_from_file_location(_MOD, FOLDER / "dashboard.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_MOD] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(_MOD, None)
        raise
    return mod


def is_busy():
    """True while a booking task or batch is running (the other robots share the same Nexus session)."""
    D = sys.modules.get(_MOD)
    if D is None:
        return False
    try:
        if any(r["code"] is None for r in list(D.RUNS.values())):
            return True
        b = D.BATCH.get("cur")
        return bool(b and b["state"] == "running")
    except Exception:
        return False


# ---------------------------------------------------------------- config
def _env_file():
    vals = dotenv_values(BASE / ".env")
    vals.update(dotenv_values(FOLDER / ".env"))          # nearest .env wins (same as the step scripts)
    return vals


def _cfg(name, default=""):
    """Environment / Streamlit Secrets first (the host copies Secrets into os.environ), then .env files."""
    return os.getenv(name) or _env_file().get(name) or default


def _login_env():
    """Settings for the booking robot only. Passed to its subprocesses, os.environ is not changed,
    so the other robots keep using their own accounts."""
    user, pw = _cfg("NEXUS_USER_4"), _cfg("NEXUS_PASS_4")
    own = bool(user and pw)
    if not own:
        user, pw = _cfg("NEXUS_USER"), _cfg("NEXUS_PASS")
    env = {"NEXUS_USER": user, "NEXUS_PASS": pw, "INFOR_URL": _cfg("INFOR_URL")}
    for k in ("SEASON", "PRODUCT_DESC", "AUTO_CONFIRM_POPUP"):
        if _cfg(k):
            env[k] = _cfg(k)
    return {k: v for k, v in env.items() if v}, own


# ---------------------------------------------------------------- small helpers
PDF_DIR = FOLDER / "pdfs"
_STATE = dict(waiting="⏳ Waiting", running="🔄 Running", done="✅ Done", failed="❌ Failed", skipped="⏭ Skipped")


def _fmt_time(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S") if ts else "-"


def _md(t):
    """Escape markdown characters so an address is shown exactly as it will be typed."""
    return re.sub(r"([\\`*_{}\[\]()#+!|<>~$])", r"\\\1", str(t))


def _s(v):
    return "" if v is None or v != v else str(v).strip()          # None / NaN -> ""


def _param_widgets(task, key):
    vals = {}
    for p in task["params"]:
        if p.get("hidden"):
            continue
        k = f"bk_{key}_{p['name']}"
        if p["kind"] == "flag":
            vals[p["name"]] = st.checkbox(p["label"], value=bool(p.get("default")), key=k)
        else:
            label = p["label"] + (" *" if p.get("required") else "")
            vals[p["name"]] = st.text_input(label, value=p.get("default", "") or "",
                                            placeholder=p.get("ph", ""), key=k)
    return vals


def _why_disabled(*pairs):
    """One line under a Run button that says why it is grey. pairs = (condition, reason)."""
    reasons = [txt for cond, txt in pairs if cond]
    if reasons:
        st.caption("⛔ Run is disabled: " + "; ".join(reasons) + ".")


def _group_by_message(items):
    """[(file name, message)] -> {message: [file names]}: the same message for 3 files is shown once."""
    out = {}
    for name, msg in items:
        out.setdefault(msg, []).append(name)
    return out


def _show_grouped(items, show):
    for msg, names in _group_by_message(items).items():
        show(f"{msg}  \n**File(s):** {', '.join(names)}")


@st.cache_data(show_spinner=False)
def _parse_plan(raw):
    return _engine().read_packing_plan(raw)


@st.cache_data(show_spinner=False)
def _parse_consignees(raw):
    return _engine().read_consignees(raw)


def _note(lines):
    """The most useful single line of a failed run (an error / warning line, else the last line)."""
    for l in reversed(lines):
        if re.search(r"error|fail|not found|warning|could not|cannot|not saved", l, re.I):
            return l.strip()[:140]
    return next((l.strip()[:140] for l in reversed(lines) if l.strip()), "")


def _row_result(D, i, row):
    """One line of the results table for a batch row."""
    run = D.RUNS.get(row.get("run_id"))
    lines = run["lines"] if run else []
    vals = row["vals"]
    item = str(vals.get("invoice") or vals.get("comment") or vals.get("po") or vals.get("plan_ref") or "")[:40]
    want_pdf = bool(vals.get("save_pdf"))
    saved = next((l.split(":", 1)[1].strip() for l in reversed(lines) if l.startswith("Booking PDF saved:")), "")
    submitted = any(l.startswith(("Submitted - status", "Submit clicked")) for l in lines)
    result = _STATE.get(row["state"], row["state"])
    if row["state"] == "failed" and submitted and want_pdf and not saved:
        result = "⚠ Submitted, PDF not saved"          # the booking exists in Nexus: do NOT run it again
    pdf = "—"
    if want_pdf:
        pdf = "✅ " + Path(saved).name if saved else ("❌ not saved" if row["state"] in ("done", "failed") else "")
    note = row.get("error") or (_note(lines) if row["state"] == "failed" else "")
    return {"#": i, "Item": item, "Result": result, "PDF": pdf, "Note": note}


# ---------------------------------------------------------------- right column: progress / PDFs / log (auto-refresh)
@st.fragment(run_every=2)
def _progress_panel():
    D = _engine()
    v = D.batch_view()
    if v["state"] == "none":
        runs = sorted(D.RUNS.values(), key=lambda r: -r["started"])
        st.subheader("Progress")
        if not runs:
            st.caption("Nothing has run yet. Progress, results and the log appear here.")
        else:
            r = runs[0]
            s = D.summary(r)
            (st.info if s["status"] == "running" else st.success if s["status"] == "done" else st.error)(
                f"{r['title']}: {s['status']}" + (f" (exit code {s['code']})" if s["code"] not in (None, 0) else ""))
        return
    rows = v["rows"]
    total = len(rows)
    finished = sum(r["state"] in ("done", "failed", "skipped") for r in rows)
    cur = next((i for i, r in enumerate(rows, 1) if r["state"] == "running"), None)
    st.subheader("Progress")
    label = (f"Working on: {_row_result(D, cur, rows[cur - 1])['Item']}  ({cur}/{total})" if cur
             else f"{finished}/{total} finished")
    st.progress(finished / total if total else 0.0, text=label)
    failed = sum(r["state"] == "failed" for r in rows)
    if v["state"] == "running":
        st.info("🟢 Booking robot is running…")
        if st.button("■ Stop batch", key="bk_stop_batch"):
            D.stop_batch()
    elif v["state"] == "stopped":
        st.warning("Stopped (a row failed or you pressed Stop). The remaining rows were skipped.")
    else:
        (st.success if not failed else st.error)(
            "Finished - all rows done." if not failed else f"Finished - {failed} row(s) failed, see the table.")
    st.dataframe([_row_result(D, i, r) for i, r in enumerate(rows, 1)], hide_index=True, use_container_width=True,
                 column_config={"#": st.column_config.NumberColumn(width="small"),
                                "Note": st.column_config.TextColumn(width="large")})
    if any(_row_result(D, i, r)["Result"].startswith("⚠") for i, r in enumerate(rows, 1)):
        st.caption("⚠ = the booking was submitted in Nexus but its PDF could not be saved: check it in Nexus, "
                   "do not book that invoice again.")


@st.fragment(run_every=5)
def _pdf_panel():
    files = sorted(PDF_DIR.glob("*.pdf"), key=lambda f: -f.stat().st_mtime)[:8] if PDF_DIR.exists() else []
    if not files:
        return
    with st.expander(f"📄 Saved booking PDFs ({len(files)} latest)"):
        for f in files:
            a, b = st.columns([3, 1])
            a.write(f"{f.name}  ·  {f.stat().st_size / 1024:,.0f} KB  ·  {_fmt_time(f.stat().st_mtime)}")
            b.download_button("Download", f.read_bytes(), file_name=f.name, mime="application/pdf",
                              key=f"bk_dl_{f.name}")


@st.fragment(run_every=1.5)
def _log_panel():
    D = _engine()
    runs = sorted(D.RUNS.values(), key=lambda r: -r["started"])[:30]
    if not runs:
        return
    any_running = any(r["code"] is None for r in runs)
    with st.expander("Live log", expanded=any_running):
        ids = [r["id"] for r in runs]
        if st.session_state.get("bk_run_pick") not in ids:
            st.session_state["bk_run_pick"] = ids[0]
        cur = st.selectbox("Run", ids, key="bk_run_pick",
                           format_func=lambda i: f"{_fmt_time(D.RUNS[i]['started'])}  {D.RUNS[i]['title']}  "
                                                 f"[{D.summary(D.RUNS[i])['status']}]")
        r = D.RUNS[cur]
        s = D.summary(r)
        c1, c2 = st.columns([3, 1])
        c1.caption(f"Status: **{s['status']}**" + (f" · exit code {s['code']}" if s["code"] is not None else ""))
        if s["status"] == "running" and c2.button("■ Stop", key="bk_stop_run"):
            D.stop(r)
        if s["awaiting"]:
            reply = st.text_input("The script is waiting for input", key="bk_awaiting_in")
            if st.button("Send", key="bk_awaiting_send"):
                D.send(r, reply)
        st.code("\n".join(r["lines"][-40:]) or "(no output yet)", language=None)
        st.download_button("⬇ Full log", "\n".join(r["lines"]), file_name=f"booking_log_{cur}.txt",
                           key="bk_log_dl")


# ---------------------------------------------------------------- the page
def render_booking(other_busy=False):
    st.title("🚢 Nexus Booking Robot")
    st.caption("Vendor Booking by Packing Plan: one booking per invoice (steps 1-6, Commodity Description, Preview, "
               "Submit) - and cancel bookings by PO.")

    try:
        D = _engine()
    except Exception as e:
        st.error(f"Could not load the booking robot: {e}")
        return

    env, own_account = _login_env()
    D.EXTRA_ENV.clear()
    D.EXTRA_ENV.update(env)
    missing = [k for k in ("NEXUS_USER", "NEXUS_PASS", "INFOR_URL") if not env.get(k)]
    if missing:
        st.error("Missing settings: " + ", ".join(missing) + "  (`.env` next to this app, or Secrets on Streamlit Cloud). "
                 "Use NEXUS_USER_4 / NEXUS_PASS_4 for a separate booking account, plus INFOR_URL.")
    else:
        st.caption("👤 " + ("Account 4 (NEXUS_USER_4)" if own_account else "Default account (NEXUS_USER)")
                   + "  ·  🌐 INFOR_URL set")
    if other_busy and not is_busy():
        st.warning("🚚 Another robot (PDF / Dispatch / Orders / Packing Plan) is running - Run is disabled here until it "
                   "finishes (the robots share the same Nexus session).")
    blocked = bool(missing) or other_busy
    block_reasons = [(bool(missing), "settings missing: " + ", ".join(missing)),
                     (other_busy, "another robot is running")]

    left, right = st.columns([1.7, 1], gap="large")

    # ================================================================ left: inputs
    with left:
        with st.expander("More options"):
            headless = st.checkbox("Headless browser", value=not IS_WINDOWS, key="bk_headless",
                                   help="Must stay ON on a hosted server (no screen). Turn it off only on your own PC "
                                        "to watch the browser.")
            if not IS_WINDOWS:
                headless = True                   # a server has no screen

        tab_plan, tab_batch, tab_run = st.tabs(["📋 Packing Plan", "📑 Excel batch", "🔧 Single task / Cancel"])

        # ------------------------------------------------ packing plan upload
        with tab_plan:
            st.subheader("1 · Upload files")
            st.caption("Each **Inv No.** becomes one booking: Nexus steps 1-4, then the Commodity Description of the "
                       "**top PO** is filled with all products of that invoice joined with /.")
            up_pp = st.file_uploader("Packing Plan file(s) (.xlsx)", type=["xlsx"], key="bk_pp_files",
                                     accept_multiple_files=True)
            up_cons = st.file_uploader("Consignee file(s) (.xls / .xlsx) - optional", type=["xls", "xlsx"],
                                       key="bk_cons_files", accept_multiple_files=True,
                                       help="One sheet per Customer No. The comment box becomes: Inv No. + consignee "
                                            "address. Without a consignee file the comment is only the Inv No.")
            consignees = None
            if up_cons:
                cparts, seen, errs = [], set(), []
                for f in up_cons:
                    data = f.getvalue()
                    h = hashlib.md5(data).hexdigest()
                    if h in seen:                                   # same file uploaded twice
                        continue
                    seen.add(h)
                    c, cerr = _parse_consignees(data)
                    if cerr:
                        errs.append((f.name, cerr))
                    else:
                        cparts.append((f.name, c))
                _show_grouped(errs, st.error)                       # the same message for 3 files = ONE box
                if cparts:
                    consignees, cnotes = D.merge_consignees(cparts)
                    st.caption(f"✅ {len(consignees)} consignee(s) loaded from {len(cparts)} file(s).")
                    if cnotes:
                        st.warning("\n".join(f"- {n}" for n in cnotes))
            if not up_pp:
                st.info("Upload the Packing Plan file(s) to continue.")
            else:
                raw = b"".join(f.getvalue() for f in up_pp)         # only used to key the table below
                pparts, seen, errs, empties = [], set(), [], []
                for f in up_pp:
                    data = f.getvalue()
                    h = hashlib.md5(data).hexdigest()
                    if h in seen:                                   # same file uploaded twice
                        continue
                    seen.add(h)
                    try:
                        fj, ferr = _parse_plan(data)
                    except Exception as e:
                        fj, ferr = [], f"Could not read the file: {e}"
                    if ferr:
                        errs.append((f.name, ferr))
                    elif not fj:
                        empties.append((f.name, "No invoice rows found (a row needs both Inv No. and PO Number)."))
                    else:
                        pparts.append((f.name, fj))
                _show_grouped(errs, st.error)
                _show_grouped(empties, st.warning)
                jobs, pnotes = D.merge_plans(pparts)
                if pnotes:
                    st.warning("\n".join(f"- {n}" for n in pnotes))
                if jobs:
                    import pandas as pd
                    by_inv = {j["invoice"]: j for j in jobs}

                    # ---- 2 · options
                    st.subheader("2 · Options")
                    o1, o2 = st.columns(2)
                    load_type = o1.text_input("Shipment load type", "LCL", key="bk_pp_load")
                    same = o2.toggle("Same product text for every PO", value=False, key="bk_pp_same",
                                     help="Off: each PO uses its own DESCRIPTION (text before the fabric content).")
                    fixed = o2.text_input("Product text", "WOMEN'S T-SHIRT", disabled=not same, key="bk_pp_fixed")
                    fixed = fixed if same else ""
                    submit = o1.toggle("Submit after Preview (wait for Active)", value=True, key="bk_pp_submit",
                                       help="On: after the top PO is filled the robot clicks Preview, then Submit, and "
                                            "waits for the status Active. Off: it stops at the Preview page and you "
                                            "submit by hand.")
                    save_pdf = o1.toggle("Save the booking PDF after Submit", value=False, key="bk_pp_pdf",
                                         help="Saved in rpa_booking/pdfs as <invoice>_<booking no>.pdf and listed on the "
                                              "right with a Download button.")

                    # ---- 3 · check
                    st.subheader("3 · Check the invoices")
                    summary_box = st.container()                    # filled below, once the ticked rows are known
                    key_src = raw + b"".join(f.getvalue() for f in (up_cons or []))
                    pp_key = hashlib.md5(key_src).hexdigest()[:8]
                    if st.session_state.get("bk_pp_file") != pp_key:          # other files: start fresh
                        st.session_state.update(bk_pp_file=pp_key, bk_pp_ver=0, bk_pp_mode="ready", bk_pp_last={})
                    sa, sb, _sp = st.columns([1, 1, 2])
                    if sa.button("☑ Select all ready", key="bk_pp_selall",
                                 help="Tick Run for every invoice that can run (the others stay unticked)."):
                        st.session_state.update(bk_pp_mode="ready", bk_pp_ver=st.session_state["bk_pp_ver"] + 1)
                    if sb.button("☐ Clear all", key="bk_pp_clear", help="Untick every invoice."):
                        st.session_state.update(bk_pp_mode="none", bk_pp_ver=st.session_state["bk_pp_ver"] + 1)
                    mode, last = st.session_state["bk_pp_mode"], st.session_state["bk_pp_last"]

                    def eff(j):                                     # the job with the plan / date / season typed in the table
                        return dict(j, **last[j["invoice"]]) if j["invoice"] in last else j

                    probs = {j["invoice"]: D.job_problem(eff(j), load_type, consignees) for j in jobs}
                    table = pd.DataFrame([dict(
                        run=(mode == "ready" and not probs[j["invoice"]]),
                        status=("✅ Ready" if not probs[j["invoice"]] else "⚠ " + probs[j["invoice"]]),
                        invoice=j["invoice"], plan_ref=eff(j)["plan_ref"], date=eff(j)["date"], season=eff(j)["season"],
                        pos=len(j["po_map"]), pcs=j["pcs"]) for j in jobs])
                    st.caption("Tick **Run** for the invoices to book. Packing plan, date and season can be edited here.")
                    edited = st.data_editor(
                        table, hide_index=True, use_container_width=True,
                        disabled=["status", "invoice", "pos", "pcs"],
                        key=f"bk_pp_table_{pp_key}_{st.session_state['bk_pp_ver']}",
                        column_config={"run": st.column_config.CheckboxColumn("Run", width="small"),
                                       "status": st.column_config.TextColumn("Status", width="medium"),
                                       "invoice": st.column_config.TextColumn("Inv No.", width="small"),
                                       "plan_ref": st.column_config.TextColumn("Packing plan", width="medium"),
                                       "date": st.column_config.TextColumn("Cargo ready", width="small",
                                                                           help="yyyy-mm-dd"),
                                       "season": st.column_config.TextColumn("Season", width="small"),
                                       "pos": st.column_config.NumberColumn("POs", width="small"),
                                       "pcs": st.column_config.NumberColumn("Pcs", width="small")})

                    ready, problems, unticked = [], [], 0
                    for r in edited.to_dict("records"):
                        j = dict(by_inv[r["invoice"]], plan_ref=_s(r["plan_ref"]), date=_s(r["date"]),
                                 season=_s(r["season"]))
                        prob = D.job_problem(j, load_type, consignees)
                        if not r["run"]:
                            unticked += bool(prob)
                        elif prob:
                            problems.append(f"**{j['invoice']}**: {prob}")
                        else:
                            ready.append(j)

                    st.session_state["bk_pp_last"] = {r["invoice"]: dict(plan_ref=_s(r["plan_ref"]), date=_s(r["date"]),
                                                                          season=_s(r["season"]))
                                                      for r in edited.to_dict("records")}
                    n_ticked = int(edited["run"].sum())
                    with summary_box:
                        m1, m2, m3 = st.columns(3)
                        m1.metric("Invoices in file", len(jobs))
                        m2.metric("Ready to run", f"{len(ready)} of {n_ticked} ticked")
                        m3.metric("POs / pcs to book",
                                  f"{sum(len(j['po_map']) for j in ready)} / {sum(j['pcs'] for j in ready)}")
                    if problems:                                    # ONE box for all ticked invoices that cannot run
                        st.warning("These invoices are ticked but will be **skipped**:\n\n"
                                   + "\n".join(f"- {t}" for t in problems))
                    if unticked:
                        st.info(f"{unticked} invoice(s) cannot run yet - see the Status column "
                                "(e.g. type the Packing Plan number in the table, then tick Run).")
                    notes = [f"**{j['invoice']}**: {n}" for j in ready for n in j["notes"]]
                    if notes:
                        with st.expander(f"ℹ Notes for the ready invoices ({len(notes)})"):
                            st.markdown("\n".join(f"- {n}" for n in notes))
                    if consignees:
                        with st.expander("Full comment box texts (what will be typed in Nexus)"):
                            for j in jobs:
                                text, prob = D.booking_comment(j, consignees)
                                st.markdown(f"**{_md(j['invoice'])}**: ⚠️ {_md(prob)}" if prob else _md(text))
                    with st.expander("Commodity Description texts + source files"):
                        pick = st.selectbox("Invoice", list(by_inv), key="bk_pp_pick")
                        st.dataframe([dict(PO=po, text=t) for po, t in D.preview_texts(by_inv[pick], fixed)],
                                     use_container_width=True, hide_index=True)
                        st.caption("Packing Plan file: " + ", ".join(by_inv[pick].get("files", []))
                                   + "  ·  GPS Customer No.: " + (", ".join(by_inv[pick]["customers"]) or "-"))

                    # ---- 4 · run
                    st.subheader("4 · Run")
                    if submit:
                        st.warning("This robot **creates and submits** real bookings in Infor Nexus. Test one invoice "
                                   "first (untick the others), or switch Submit off to stop at the Preview page.")
                    stop_fail = st.checkbox("Stop at the first failed invoice", value=True, key="bk_pp_stop")
                    if st.button(f"▶ Run {len(ready)} invoice(s)" + ("" if submit else " (stop at Preview)"),
                                 type="primary", key="bk_pp_run", disabled=not ready or blocked):
                        try:
                            D.start_batch(dict(rows=D.plan_rows(ready, load_type, fixed, consignees, submit, save_pdf),
                                               dry_run=True, headless=headless, auto_close=True,
                                               stop_on_fail=stop_fail))
                            st.toast("Batch started - progress is on the right")
                        except (ValueError, RuntimeError, OSError) as e:
                            st.error(str(e))
                    _why_disabled((not ready, "no invoice is ticked and ready"), *block_reasons)

        # ------------------------------------------------ excel batch
        with tab_batch:
            st.subheader("1 · Template and upload")
            st.caption("One Excel file for all jobs: a `booking` row runs steps 1-5, a `cancel` row cancels by PO.")
            st.download_button("⬇ Download template", D.make_xlsx(), "booking_jobs_template.xlsx",
                               "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", key="bk_tpl")
            up = st.file_uploader("Filled template (.xlsx)", type=["xlsx"], key="bk_batch_file")
            good, okb, dry_batch, stop_fail_b = [], True, True, True
            if up is not None:
                st.subheader("2 · Check the rows")
                try:
                    rows, ignored = D.rows_for_master(D.read_xlsx(up.getvalue()))
                except Exception as e:
                    rows, ignored = [], []
                    st.error(f"Could not read the file: {e}")
                if rows:
                    if ignored:
                        st.info("Ignored columns: " + ", ".join(ignored))
                    st.dataframe(
                        [dict(row=i + 1, task=r["task"], **r["vals"], problem=r.get("error", ""))
                         for i, r in enumerate(rows)], use_container_width=True, hide_index=True)
                    good = [r for r in rows if "error" not in r]
                    if len(rows) - len(good):
                        st.warning(f"{len(rows) - len(good)} row(s) have problems and will be skipped.")
                    st.subheader("3 · Run")
                    b1, b2 = st.columns(2)
                    dry_batch = b1.checkbox("Dry run for cancel rows (list only)", value=True, key="bk_batch_dry")
                    stop_fail_b = b2.checkbox("Stop at the first failed row", value=True, key="bk_batch_stop")
                    if not dry_batch and any(r["task"] == "cancel" for r in good):
                        st.markdown(":red[**Cancel rows will REALLY cancel bookings. This cannot be undone.**]")
                        okb = st.text_input("Type CANCEL to confirm", key="bk_batch_confirm").strip().upper() == "CANCEL"
                    if st.button("▶ Run batch", type="primary", key="bk_batch_run",
                                 disabled=not good or not okb or blocked):
                        try:
                            D.start_batch(dict(rows=good, dry_run=dry_batch, headless=headless,
                                               auto_close=True, stop_on_fail=stop_fail_b))
                            st.toast("Batch started - progress is on the right")
                        except (ValueError, RuntimeError) as e:
                            st.error(str(e))
                    _why_disabled((not good, "no valid row"), (not okb, "type CANCEL to confirm"), *block_reasons)

        # ------------------------------------------------ single task / cancel
        with tab_run:
            groups = {}
            for t in D.TASKS:
                if not t.get("batch_only"):                   # step 6 needs a PO list file: only from the Packing Plan tab
                    groups.setdefault(t["group"], []).append(t)
            st.subheader("1 · Choose the task")
            group = st.radio("Group", list(groups), horizontal=True, key="bk_group")
            task = st.selectbox("Task", groups[group], key="bk_task",
                                format_func=lambda t: (f"Step {t['step']} - " if t["step"] else "") + t["title"])
            st.caption(task["desc"])
            st.subheader("2 · Settings")
            vals = _param_widgets(task, task["id"])
            st.subheader("3 · Run")
            ok = True
            if task.get("danger"):
                st.markdown(":red[**Danger task:** a real run cancels bookings and cannot be undone. "
                            "Dry run is ON by default.]")
                dry = vals.get("dry_run", True)
                if not dry:
                    typed = st.text_input("Type CANCEL to confirm", key="bk_cancel_confirm")
                    ok = typed.strip().upper() == "CANCEL"
                vals["yes"] = not dry
            if st.button("▶ Run", type="primary", key="bk_run_task", disabled=not ok or blocked):
                try:
                    st.session_state["bk_run_pick"] = D.start(task, vals, headless, True)
                    st.toast(f"Started: {task['title']} - progress is on the right")
                except (ValueError, RuntimeError) as e:
                    st.error(str(e))
            _why_disabled((not ok, "type CANCEL to confirm the real run"), *block_reasons)

    # ================================================================ right: progress, results, PDFs, log, screenshots
    with right:
        _progress_panel()
        _pdf_panel()
        _log_panel()
        with st.expander("🖼 Latest screenshots"):
            shots = sorted(D.SHOTS.glob("*.png"), key=lambda f: -f.stat().st_mtime)[:4] if D.SHOTS.exists() else []
            if st.button("Refresh", key="bk_shots_refresh"):
                st.rerun()
            if not shots:
                st.caption("No screenshots yet. They appear here after a task runs.")
            for f in shots:
                st.image(str(f), caption=f"{f.name} ({_fmt_time(f.stat().st_mtime)})")
Optional: SEASON, PRODUCT_DESC, AUTO_CONFIRM_POPUP.

app_streamlit.py uses:
    from booking_page import render_booking, is_busy
    render_booking(other_busy=...)
"""
import hashlib
import importlib.util
import os
import re
import sys
from datetime import datetime
from pathlib import Path

import streamlit as st
from dotenv import dotenv_values

BASE = Path(__file__).parent
FOLDER = BASE / "rpa_booking"
IS_WINDOWS = os.name == "nt"
_MOD = "booking_dashboard"


# ---------------------------------------------------------------- engine (rpa_booking/dashboard.py)
def _engine():
    """Load rpa_booking/dashboard.py once. It stays in sys.modules, so its RUNS / BATCH survive Streamlit reruns."""
    if _MOD in sys.modules:
        return sys.modules[_MOD]
    if not (FOLDER / "dashboard.py").exists():
        raise FileNotFoundError(f"Folder not found: {FOLDER} (copy the rpa_booking folder next to this app)")
    spec = importlib.util.spec_from_file_location(_MOD, FOLDER / "dashboard.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_MOD] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(_MOD, None)
        raise
    return mod


def is_busy():
    """True while a booking task or batch is running (the other robots share the same Nexus session)."""
    D = sys.modules.get(_MOD)
    if D is None:
        return False
    try:
        if any(r["code"] is None for r in list(D.RUNS.values())):
            return True
        b = D.BATCH.get("cur")
        return bool(b and b["state"] == "running")
    except Exception:
        return False


# ---------------------------------------------------------------- config
def _env_file():
    vals = dotenv_values(BASE / ".env")
    vals.update(dotenv_values(FOLDER / ".env"))          # nearest .env wins (same as the step scripts)
    return vals


def _cfg(name, default=""):
    """Environment / Streamlit Secrets first (the host copies Secrets into os.environ), then .env files."""
    return os.getenv(name) or _env_file().get(name) or default


def _login_env():
    """Settings for the booking robot only. Passed to its subprocesses, os.environ is not changed,
    so the other robots keep using their own accounts."""
    user, pw = _cfg("NEXUS_USER_4"), _cfg("NEXUS_PASS_4")
    own = bool(user and pw)
    if not own:
        user, pw = _cfg("NEXUS_USER"), _cfg("NEXUS_PASS")
    env = {"NEXUS_USER": user, "NEXUS_PASS": pw, "INFOR_URL": _cfg("INFOR_URL")}
    for k in ("SEASON", "PRODUCT_DESC", "AUTO_CONFIRM_POPUP"):
        if _cfg(k):
            env[k] = _cfg(k)
    return {k: v for k, v in env.items() if v}, own


# ---------------------------------------------------------------- small helpers
PDF_DIR = FOLDER / "pdfs"
_STATE = dict(waiting="⏳ Waiting", running="🔄 Running", done="✅ Done", failed="❌ Failed", skipped="⏭ Skipped")


def _fmt_time(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S") if ts else "-"


def _md(t):
    """Escape markdown characters so an address is shown exactly as it will be typed."""
    return re.sub(r"([\\`*_{}\[\]()#+!|<>~$])", r"\\\1", str(t))


def _s(v):
    return "" if v is None or v != v else str(v).strip()          # None / NaN -> ""


def _param_widgets(task, key):
    vals = {}
    for p in task["params"]:
        if p.get("hidden"):
            continue
        k = f"bk_{key}_{p['name']}"
        if p["kind"] == "flag":
            vals[p["name"]] = st.checkbox(p["label"], value=bool(p.get("default")), key=k)
        else:
            label = p["label"] + (" *" if p.get("required") else "")
            vals[p["name"]] = st.text_input(label, value=p.get("default", "") or "",
                                            placeholder=p.get("ph", ""), key=k)
    return vals


def _why_disabled(*pairs):
    """One line under a Run button that says why it is grey. pairs = (condition, reason)."""
    reasons = [txt for cond, txt in pairs if cond]
    if reasons:
        st.caption("⛔ Run is disabled: " + "; ".join(reasons) + ".")


def _group_by_message(items):
    """[(file name, message)] -> {message: [file names]}: the same message for 3 files is shown once."""
    out = {}
    for name, msg in items:
        out.setdefault(msg, []).append(name)
    return out


def _show_grouped(items, show):
    for msg, names in _group_by_message(items).items():
        show(f"{msg}  \n**File(s):** {', '.join(names)}")


@st.cache_data(show_spinner=False)
def _parse_plan(raw):
    return _engine().read_packing_plan(raw)


@st.cache_data(show_spinner=False)
def _parse_consignees(raw):
    return _engine().read_consignees(raw)


def _note(lines):
    """The most useful single line of a failed run (an error / warning line, else the last line)."""
    for l in reversed(lines):
        if re.search(r"error|fail|not found|warning|could not|cannot|not saved", l, re.I):
            return l.strip()[:140]
    return next((l.strip()[:140] for l in reversed(lines) if l.strip()), "")


def _row_result(D, i, row):
    """One line of the results table for a batch row."""
    run = D.RUNS.get(row.get("run_id"))
    lines = run["lines"] if run else []
    vals = row["vals"]
    item = str(vals.get("invoice") or vals.get("comment") or vals.get("po") or vals.get("plan_ref") or "")[:40]
    want_pdf = bool(vals.get("save_pdf"))
    saved = next((l.split(":", 1)[1].strip() for l in reversed(lines) if l.startswith("Booking PDF saved:")), "")
    submitted = any(l.startswith(("Submitted - status", "Submit clicked")) for l in lines)
    result = _STATE.get(row["state"], row["state"])
    if row["state"] == "failed" and submitted and want_pdf and not saved:
        result = "⚠ Submitted, PDF not saved"          # the booking exists in Nexus: do NOT run it again
    pdf = "—"
    if want_pdf:
        pdf = "✅ " + Path(saved).name if saved else ("❌ not saved" if row["state"] in ("done", "failed") else "")
    note = row.get("error") or (_note(lines) if row["state"] == "failed" else "")
    return {"#": i, "Item": item, "Result": result, "PDF": pdf, "Note": note}


# ---------------------------------------------------------------- right column: progress / PDFs / log (auto-refresh)
@st.fragment(run_every=2)
def _progress_panel():
    D = _engine()
    v = D.batch_view()
    if v["state"] == "none":
        runs = sorted(D.RUNS.values(), key=lambda r: -r["started"])
        st.subheader("Progress")
        if not runs:
            st.caption("Nothing has run yet. Progress, results and the log appear here.")
        else:
            r = runs[0]
            s = D.summary(r)
            (st.info if s["status"] == "running" else st.success if s["status"] == "done" else st.error)(
                f"{r['title']}: {s['status']}" + (f" (exit code {s['code']})" if s["code"] not in (None, 0) else ""))
        return
    rows = v["rows"]
    total = len(rows)
    finished = sum(r["state"] in ("done", "failed", "skipped") for r in rows)
    cur = next((i for i, r in enumerate(rows, 1) if r["state"] == "running"), None)
    st.subheader("Progress")
    label = (f"Working on: {_row_result(D, cur, rows[cur - 1])['Item']}  ({cur}/{total})" if cur
             else f"{finished}/{total} finished")
    st.progress(finished / total if total else 0.0, text=label)
    failed = sum(r["state"] == "failed" for r in rows)
    if v["state"] == "running":
        st.info("🟢 Booking robot is running…")
        if st.button("■ Stop batch", key="bk_stop_batch"):
            D.stop_batch()
    elif v["state"] == "stopped":
        st.warning("Stopped (a row failed or you pressed Stop). The remaining rows were skipped.")
    else:
        (st.success if not failed else st.error)(
            "Finished - all rows done." if not failed else f"Finished - {failed} row(s) failed, see the table.")
    st.dataframe([_row_result(D, i, r) for i, r in enumerate(rows, 1)], hide_index=True, use_container_width=True,
                 column_config={"#": st.column_config.NumberColumn(width="small"),
                                "Note": st.column_config.TextColumn(width="large")})
    if any(_row_result(D, i, r)["Result"].startswith("⚠") for i, r in enumerate(rows, 1)):
        st.caption("⚠ = the booking was submitted in Nexus but its PDF could not be saved: check it in Nexus, "
                   "do not book that invoice again.")


@st.fragment(run_every=5)
def _pdf_panel():
    files = sorted(PDF_DIR.glob("*.pdf"), key=lambda f: -f.stat().st_mtime)[:8] if PDF_DIR.exists() else []
    if not files:
        return
    with st.expander(f"📄 Saved booking PDFs ({len(files)} latest)"):
        for f in files:
            a, b = st.columns([3, 1])
            a.write(f"{f.name}  ·  {f.stat().st_size / 1024:,.0f} KB  ·  {_fmt_time(f.stat().st_mtime)}")
            b.download_button("Download", f.read_bytes(), file_name=f.name, mime="application/pdf",
                              key=f"bk_dl_{f.name}")


@st.fragment(run_every=1.5)
def _log_panel():
    D = _engine()
    runs = sorted(D.RUNS.values(), key=lambda r: -r["started"])[:30]
    if not runs:
        return
    any_running = any(r["code"] is None for r in runs)
    with st.expander("Live log", expanded=any_running):
        ids = [r["id"] for r in runs]
        if st.session_state.get("bk_run_pick") not in ids:
            st.session_state["bk_run_pick"] = ids[0]
        cur = st.selectbox("Run", ids, key="bk_run_pick",
                           format_func=lambda i: f"{_fmt_time(D.RUNS[i]['started'])}  {D.RUNS[i]['title']}  "
                                                 f"[{D.summary(D.RUNS[i])['status']}]")
        r = D.RUNS[cur]
        s = D.summary(r)
        c1, c2 = st.columns([3, 1])
        c1.caption(f"Status: **{s['status']}**" + (f" · exit code {s['code']}" if s["code"] is not None else ""))
        if s["status"] == "running" and c2.button("■ Stop", key="bk_stop_run"):
            D.stop(r)
        if s["awaiting"]:
            reply = st.text_input("The script is waiting for input", key="bk_awaiting_in")
            if st.button("Send", key="bk_awaiting_send"):
                D.send(r, reply)
        st.code("\n".join(r["lines"][-40:]) or "(no output yet)", language=None)
        st.download_button("⬇ Full log", "\n".join(r["lines"]), file_name=f"booking_log_{cur}.txt",
                           key="bk_log_dl")


# ---------------------------------------------------------------- the page
def render_booking(other_busy=False):
    st.title("🚢 Nexus Booking Robot")
    st.caption("Vendor Booking by Packing Plan: one booking per invoice (steps 1-6, Commodity Description, Preview, "
               "Submit) - and cancel bookings by PO.")

    try:
        D = _engine()
    except Exception as e:
        st.error(f"Could not load the booking robot: {e}")
        return

    env, own_account = _login_env()
    D.EXTRA_ENV.clear()
    D.EXTRA_ENV.update(env)
    missing = [k for k in ("NEXUS_USER", "NEXUS_PASS", "INFOR_URL") if not env.get(k)]
    if missing:
        st.error("Missing settings: " + ", ".join(missing) + "  (`.env` next to this app, or Secrets on Streamlit Cloud). "
                 "Use NEXUS_USER_4 / NEXUS_PASS_4 for a separate booking account, plus INFOR_URL.")
    else:
        st.caption("👤 " + ("Account 4 (NEXUS_USER_4)" if own_account else "Default account (NEXUS_USER)")
                   + "  ·  🌐 INFOR_URL set")
    if other_busy and not is_busy():
        st.warning("🚚 Another robot (PDF / Dispatch / Orders / Packing Plan) is running - Run is disabled here until it "
                   "finishes (the robots share the same Nexus session).")
    blocked = bool(missing) or other_busy
    block_reasons = [(bool(missing), "settings missing: " + ", ".join(missing)),
                     (other_busy, "another robot is running")]

    left, right = st.columns([1.7, 1], gap="large")

    # ================================================================ left: inputs
    with left:
        with st.expander("More options"):
            headless = st.checkbox("Headless browser", value=not IS_WINDOWS, key="bk_headless",
                                   help="Must stay ON on a hosted server (no screen). Turn it off only on your own PC "
                                        "to watch the browser.")
            if not IS_WINDOWS:
                headless = True                   # a server has no screen

        tab_plan, tab_batch, tab_run = st.tabs(["📋 Packing Plan", "📑 Excel batch", "🔧 Single task / Cancel"])

        # ------------------------------------------------ packing plan upload
        with tab_plan:
            st.subheader("1 · Upload files")
            st.caption("Each **Inv No.** becomes one booking: Nexus steps 1-4, then the Commodity Description of the "
                       "**top PO** is filled with all products of that invoice joined with /.")
            up_pp = st.file_uploader("Packing Plan file(s) (.xlsx)", type=["xlsx"], key="bk_pp_files",
                                     accept_multiple_files=True)
            up_cons = st.file_uploader("Consignee file(s) (.xls / .xlsx) - optional", type=["xls", "xlsx"],
                                       key="bk_cons_files", accept_multiple_files=True,
                                       help="One sheet per Customer No. The comment box becomes: Inv No. + consignee "
                                            "address. Without a consignee file the comment is only the Inv No.")
            consignees = None
            if up_cons:
                cparts, seen, errs = [], set(), []
                for f in up_cons:
                    data = f.getvalue()
                    h = hashlib.md5(data).hexdigest()
                    if h in seen:                                   # same file uploaded twice
                        continue
                    seen.add(h)
                    c, cerr = _parse_consignees(data)
                    if cerr:
                        errs.append((f.name, cerr))
                    else:
                        cparts.append((f.name, c))
                _show_grouped(errs, st.error)                       # the same message for 3 files = ONE box
                if cparts:
                    consignees, cnotes = D.merge_consignees(cparts)
                    st.caption(f"✅ {len(consignees)} consignee(s) loaded from {len(cparts)} file(s).")
                    if cnotes:
                        st.warning("\n".join(f"- {n}" for n in cnotes))
            if not up_pp:
                st.info("Upload the Packing Plan file(s) to continue.")
            else:
                raw = b"".join(f.getvalue() for f in up_pp)         # only used to key the table below
                pparts, seen, errs, empties = [], set(), [], []
                for f in up_pp:
                    data = f.getvalue()
                    h = hashlib.md5(data).hexdigest()
                    if h in seen:                                   # same file uploaded twice
                        continue
                    seen.add(h)
                    try:
                        fj, ferr = _parse_plan(data)
                    except Exception as e:
                        fj, ferr = [], f"Could not read the file: {e}"
                    if ferr:
                        errs.append((f.name, ferr))
                    elif not fj:
                        empties.append((f.name, "No invoice rows found (a row needs both Inv No. and PO Number)."))
                    else:
                        pparts.append((f.name, fj))
                _show_grouped(errs, st.error)
                _show_grouped(empties, st.warning)
                jobs, pnotes = D.merge_plans(pparts)
                if pnotes:
                    st.warning("\n".join(f"- {n}" for n in pnotes))
                if jobs:
                    import pandas as pd
                    by_inv = {j["invoice"]: j for j in jobs}

                    # ---- 2 · options
                    st.subheader("2 · Options")
                    o1, o2 = st.columns(2)
                    load_type = o1.text_input("Shipment load type", "LCL", key="bk_pp_load")
                    same = o2.toggle("Same product text for every PO", value=False, key="bk_pp_same",
                                     help="Off: each PO uses its own DESCRIPTION (text before the fabric content).")
                    fixed = o2.text_input("Product text", "WOMEN'S T-SHIRT", disabled=not same, key="bk_pp_fixed")
                    fixed = fixed if same else ""
                    submit = o1.toggle("Submit after Preview (wait for Active)", value=True, key="bk_pp_submit",
                                       help="On: after the top PO is filled the robot clicks Preview, then Submit, and "
                                            "waits for the status Active. Off: it stops at the Preview page and you "
                                            "submit by hand.")
                    save_pdf = o1.toggle("Save the booking PDF after Submit", value=False, key="bk_pp_pdf",
                                         help="Saved in rpa_booking/pdfs as <invoice>_<booking no>.pdf and listed on the "
                                              "right with a Download button.")

                    # ---- 3 · check
                    st.subheader("3 · Check the invoices")
                    summary_box = st.container()                    # filled below, once the ticked rows are known
                    table = pd.DataFrame([dict(
                        run=not D.job_problem(j, consignees=consignees),
                        status=("✅ Ready" if not D.job_problem(j, consignees=consignees)
                                else "⚠ " + D.job_problem(j, consignees=consignees)),
                        invoice=j["invoice"], plan_ref=j["plan_ref"], date=j["date"], season=j["season"],
                        pos=len(j["po_map"]), pcs=j["pcs"]) for j in jobs])
                    st.caption("Tick **Run** for the invoices to book. Packing plan, date and season can be edited here.")
                    key_src = raw + b"".join(f.getvalue() for f in (up_cons or []))
                    edited = st.data_editor(
                        table, hide_index=True, use_container_width=True,
                        disabled=["status", "invoice", "pos", "pcs"],
                        key="bk_pp_table_" + hashlib.md5(key_src).hexdigest()[:8],
                        column_config={"run": st.column_config.CheckboxColumn("Run", width="small"),
                                       "status": st.column_config.TextColumn("Status", width="medium"),
                                       "invoice": st.column_config.TextColumn("Inv No.", width="small"),
                                       "plan_ref": st.column_config.TextColumn("Packing plan", width="medium"),
                                       "date": st.column_config.TextColumn("Cargo ready", width="small",
                                                                           help="yyyy-mm-dd"),
                                       "season": st.column_config.TextColumn("Season", width="small"),
                                       "pos": st.column_config.NumberColumn("POs", width="small"),
                                       "pcs": st.column_config.NumberColumn("Pcs", width="small")})

                    ready, problems, unticked = [], [], 0
                    for r in edited.to_dict("records"):
                        j = dict(by_inv[r["invoice"]], plan_ref=_s(r["plan_ref"]), date=_s(r["date"]),
                                 season=_s(r["season"]))
                        prob = D.job_problem(j, load_type, consignees)
                        if not r["run"]:
                            unticked += bool(prob)
                        elif prob:
                            problems.append(f"**{j['invoice']}**: {prob}")
                        else:
                            ready.append(j)

                    with summary_box:
                        m1, m2, m3 = st.columns(3)
                        m1.metric("Invoices in file", len(jobs))
                        m2.metric("Ready to run", len(ready))
                        m3.metric("POs / pcs to book",
                                  f"{sum(len(j['po_map']) for j in ready)} / {sum(j['pcs'] for j in ready)}")
                    if problems:                                    # ONE box for all ticked invoices that cannot run
                        st.warning("These invoices are ticked but will be **skipped**:\n\n"
                                   + "\n".join(f"- {t}" for t in problems))
                    if unticked:
                        st.info(f"{unticked} invoice(s) cannot run yet - see the Status column "
                                "(e.g. type the Packing Plan number in the table, then tick Run).")
                    notes = [f"**{j['invoice']}**: {n}" for j in ready for n in j["notes"]]
                    if notes:
                        with st.expander(f"ℹ Notes for the ready invoices ({len(notes)})"):
                            st.markdown("\n".join(f"- {n}" for n in notes))
                    if consignees:
                        with st.expander("Full comment box texts (what will be typed in Nexus)"):
                            for j in jobs:
                                text, prob = D.booking_comment(j, consignees)
                                st.markdown(f"**{_md(j['invoice'])}**: ⚠️ {_md(prob)}" if prob else _md(text))
                    with st.expander("Commodity Description texts + source files"):
                        pick = st.selectbox("Invoice", list(by_inv), key="bk_pp_pick")
                        st.dataframe([dict(PO=po, text=t) for po, t in D.preview_texts(by_inv[pick], fixed)],
                                     use_container_width=True, hide_index=True)
                        st.caption("Packing Plan file: " + ", ".join(by_inv[pick].get("files", []))
                                   + "  ·  GPS Customer No.: " + (", ".join(by_inv[pick]["customers"]) or "-"))

                    # ---- 4 · run
                    st.subheader("4 · Run")
                    if submit:
                        st.warning("This robot **creates and submits** real bookings in Infor Nexus. Test one invoice "
                                   "first (untick the others), or switch Submit off to stop at the Preview page.")
                    stop_fail = st.checkbox("Stop at the first failed invoice", value=True, key="bk_pp_stop")
                    if st.button(f"▶ Run {len(ready)} invoice(s)" + ("" if submit else " (stop at Preview)"),
                                 type="primary", key="bk_pp_run", disabled=not ready or blocked):
                        try:
                            D.start_batch(dict(rows=D.plan_rows(ready, load_type, fixed, consignees, submit, save_pdf),
                                               dry_run=True, headless=headless, auto_close=True,
                                               stop_on_fail=stop_fail))
                            st.toast("Batch started - progress is on the right")
                        except (ValueError, RuntimeError, OSError) as e:
                            st.error(str(e))
                    _why_disabled((not ready, "no invoice is ticked and ready"), *block_reasons)

        # ------------------------------------------------ excel batch
        with tab_batch:
            st.subheader("1 · Template and upload")
            st.caption("One Excel file for all jobs: a `booking` row runs steps 1-5, a `cancel` row cancels by PO.")
            st.download_button("⬇ Download template", D.make_xlsx(), "booking_jobs_template.xlsx",
                               "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", key="bk_tpl")
            up = st.file_uploader("Filled template (.xlsx)", type=["xlsx"], key="bk_batch_file")
            good, okb, dry_batch, stop_fail_b = [], True, True, True
            if up is not None:
                st.subheader("2 · Check the rows")
                try:
                    rows, ignored = D.rows_for_master(D.read_xlsx(up.getvalue()))
                except Exception as e:
                    rows, ignored = [], []
                    st.error(f"Could not read the file: {e}")
                if rows:
                    if ignored:
                        st.info("Ignored columns: " + ", ".join(ignored))
                    st.dataframe(
                        [dict(row=i + 1, task=r["task"], **r["vals"], problem=r.get("error", ""))
                         for i, r in enumerate(rows)], use_container_width=True, hide_index=True)
                    good = [r for r in rows if "error" not in r]
                    if len(rows) - len(good):
                        st.warning(f"{len(rows) - len(good)} row(s) have problems and will be skipped.")
                    st.subheader("3 · Run")
                    b1, b2 = st.columns(2)
                    dry_batch = b1.checkbox("Dry run for cancel rows (list only)", value=True, key="bk_batch_dry")
                    stop_fail_b = b2.checkbox("Stop at the first failed row", value=True, key="bk_batch_stop")
                    if not dry_batch and any(r["task"] == "cancel" for r in good):
                        st.markdown(":red[**Cancel rows will REALLY cancel bookings. This cannot be undone.**]")
                        okb = st.text_input("Type CANCEL to confirm", key="bk_batch_confirm").strip().upper() == "CANCEL"
                    if st.button("▶ Run batch", type="primary", key="bk_batch_run",
                                 disabled=not good or not okb or blocked):
                        try:
                            D.start_batch(dict(rows=good, dry_run=dry_batch, headless=headless,
                                               auto_close=True, stop_on_fail=stop_fail_b))
                            st.toast("Batch started - progress is on the right")
                        except (ValueError, RuntimeError) as e:
                            st.error(str(e))
                    _why_disabled((not good, "no valid row"), (not okb, "type CANCEL to confirm"), *block_reasons)

        # ------------------------------------------------ single task / cancel
        with tab_run:
            groups = {}
            for t in D.TASKS:
                if not t.get("batch_only"):                   # step 6 needs a PO list file: only from the Packing Plan tab
                    groups.setdefault(t["group"], []).append(t)
            st.subheader("1 · Choose the task")
            group = st.radio("Group", list(groups), horizontal=True, key="bk_group")
            task = st.selectbox("Task", groups[group], key="bk_task",
                                format_func=lambda t: (f"Step {t['step']} - " if t["step"] else "") + t["title"])
            st.caption(task["desc"])
            st.subheader("2 · Settings")
            vals = _param_widgets(task, task["id"])
            st.subheader("3 · Run")
            ok = True
            if task.get("danger"):
                st.markdown(":red[**Danger task:** a real run cancels bookings and cannot be undone. "
                            "Dry run is ON by default.]")
                dry = vals.get("dry_run", True)
                if not dry:
                    typed = st.text_input("Type CANCEL to confirm", key="bk_cancel_confirm")
                    ok = typed.strip().upper() == "CANCEL"
                vals["yes"] = not dry
            if st.button("▶ Run", type="primary", key="bk_run_task", disabled=not ok or blocked):
                try:
                    st.session_state["bk_run_pick"] = D.start(task, vals, headless, True)
                    st.toast(f"Started: {task['title']} - progress is on the right")
                except (ValueError, RuntimeError) as e:
                    st.error(str(e))
            _why_disabled((not ok, "type CANCEL to confirm the real run"), *block_reasons)

    # ================================================================ right: progress, results, PDFs, log, screenshots
    with right:
        _progress_panel()
        _pdf_panel()
        _log_panel()
        with st.expander("🖼 Latest screenshots"):
            shots = sorted(D.SHOTS.glob("*.png"), key=lambda f: -f.stat().st_mtime)[:4] if D.SHOTS.exists() else []
            if st.button("Refresh", key="bk_shots_refresh"):
                st.rerun()
            if not shots:
                st.caption("No screenshots yet. They appear here after a task runs.")
            for f in shots:
                st.image(str(f), caption=f"{f.name} ({_fmt_time(f.stat().st_mtime)})")
