"""
Booking robot page (Infor Nexus: Vendor Booking by Packing Plan + Cancel bookings) for app_streamlit.py.

Files needed: this file + the folder rpa_booking/ next to it (step1..step6, step_cancel_booking, textfmt, dashboard).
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


@st.cache_data(show_spinner=False)
def _parse_plan(raw):
    return _engine().read_packing_plan(raw)


@st.cache_data(show_spinner=False)
def _parse_consignees(raw):
    return _engine().read_consignees(raw)


# ---------------------------------------------------------------- auto-refreshing parts (shown under all tabs)
@st.fragment(run_every=2)
def _batch_status():
    D = _engine()
    v = D.batch_view()
    if v["state"] == "none":
        return
    st.subheader(f"Batch: {v['state']}")
    icon = dict(waiting="⏳", running="🔄", done="✅", failed="❌", skipped="⏭")
    for i, r in enumerate(v["rows"], 1):
        line = f"{icon.get(r['state'], '')} {i}. {r['task']} - " + ", ".join(
            f"{k}={x}" for k, x in r["vals"].items() if k != "jobfile")
        if r.get("error"):
            line += f"  ({r['error']})"
        st.write(line)
    if v["state"] == "running" and st.button("■ Stop batch", key="bk_stop_batch"):
        D.stop_batch()


@st.fragment(run_every=1.5)
def _live_log():
    D = _engine()
    runs = sorted(D.RUNS.values(), key=lambda r: -r["started"])[:30]
    if not runs:
        st.caption("Nothing has run yet.")
        return
    ids = [r["id"] for r in runs]
    if st.session_state.get("bk_run_pick") not in ids:
        st.session_state["bk_run_pick"] = ids[0]
    cur = st.selectbox("Run", ids, key="bk_run_pick",
                       format_func=lambda i: f"{_fmt_time(D.RUNS[i]['started'])}  {D.RUNS[i]['title']}  "
                                             f"[{D.summary(D.RUNS[i])['status']}]")
    r = D.RUNS[cur]
    s = D.summary(r)
    c1, c2, c3 = st.columns([3, 1, 1])
    c1.code(r["cmd"], language="bash")
    c2.metric("Status", s["status"])
    if s["status"] == "running":
        if c3.button("■ Stop", key="bk_stop_run"):
            D.stop(r)
    else:
        c3.metric("Exit code", s["code"])
    if s["awaiting"]:
        reply = st.text_input("The script is waiting for input", key="bk_awaiting_in")
        if st.button("Send", key="bk_awaiting_send"):
            D.send(r, reply)
    st.code("\n".join(r["lines"][-400:]) or "(no output yet)", language=None)


# ---------------------------------------------------------------- the page
def render_booking(other_busy=False):
    st.title("🚢 Nexus Booking Robot")
    st.caption("Vendor Booking by Packing Plan: one booking per invoice (steps 1-6 incl. Commodity Description, Preview, "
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
        st.caption("Login: " + ("account 4 (NEXUS_USER_4)" if own_account else "default account (NEXUS_USER) - "
                                "set NEXUS_USER_4 / NEXUS_PASS_4 to use a separate account"))

    busy = is_busy()
    blocked = bool(missing) or other_busy
    if other_busy and not busy:
        st.warning("🚚 Another robot (PDF / Dispatch / Orders / Packing Plan) is running - Run is disabled here until it "
                   "finishes (the robots share the same Nexus session).")

    with st.expander("Options"):
        headless = st.checkbox("Headless browser", value=not IS_WINDOWS, key="bk_headless",
                               help="Must stay ON on a hosted server (no screen). Turn it off only on your own PC to "
                                    "watch the browser.")
        if not IS_WINDOWS:
            headless = True                   # a server has no screen

    tab_run, tab_batch, tab_plan, tab_shots = st.tabs(["Run a task", "Excel batch", "Packing Plan", "Screenshots"])

    # ----- single task
    with tab_run:
        groups = {}
        for t in D.TASKS:
            if not t.get("batch_only"):                   # step 6 needs a PO list file: only from the Packing Plan tab
                groups.setdefault(t["group"], []).append(t)
        c1, c2 = st.columns([1, 2])
        with c1:
            group = st.radio("Group", list(groups), horizontal=True, key="bk_group")
            task = st.selectbox("Task", groups[group], key="bk_task",
                                format_func=lambda t: (f"Step {t['step']} - " if t["step"] else "") + t["title"])
        with c2:
            st.caption(task["desc"])
            vals = _param_widgets(task, task["id"])
            if task.get("danger"):
                dry = vals.get("dry_run", True)
                if not dry:
                    st.warning("REAL RUN: bookings will be cancelled and this cannot be undone.")
                    typed = st.text_input("Type CANCEL to confirm", key="bk_cancel_confirm")
                    ok = typed.strip().upper() == "CANCEL"
                else:
                    ok = True
                vals["yes"] = not dry
            else:
                ok = True
            if st.button("▶ Run", type="primary", key="bk_run_task", disabled=not ok or blocked or busy):
                try:
                    st.session_state["bk_run_pick"] = D.start(task, vals, headless, True)
                    st.toast(f"Started: {task['title']}")
                except (ValueError, RuntimeError) as e:
                    st.error(str(e))

    # ----- excel batch
    with tab_batch:
        st.write("One Excel file for all jobs: a `booking` row runs steps 1-5, a `cancel` row cancels by PO.")
        st.download_button("⬇ Download template", D.make_xlsx(), "booking_jobs_template.xlsx",
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", key="bk_tpl")
        up = st.file_uploader("Upload filled template (.xlsx)", type=["xlsx"], key="bk_batch_file")
        if up is not None:
            try:
                rows, ignored = D.rows_for_master(D.read_xlsx(up.getvalue()))
            except Exception as e:
                rows, ignored = [], []
                st.error(f"Could not read the file: {e}")
            if rows:
                if ignored:
                    st.info("Ignored columns: " + ", ".join(ignored))
                st.dataframe(
                    [dict(row=i + 1, task=r["task"], **r["vals"], problem=r.get("error", "")) for i, r in enumerate(rows)],
                    use_container_width=True, hide_index=True)
                good = [r for r in rows if "error" not in r]
                bad = len(rows) - len(good)
                if bad:
                    st.warning(f"{bad} row(s) have problems and will be skipped.")
                b1, b2 = st.columns(2)
                dry_batch = b1.checkbox("Dry run for cancel rows (list only)", value=True, key="bk_batch_dry")
                stop_fail = b2.checkbox("Stop at the first failed row", value=True, key="bk_batch_stop")
                if not dry_batch and any(r["task"] == "cancel" for r in good):
                    st.warning("Cancel rows will REALLY cancel bookings.")
                    okb = st.text_input("Type CANCEL to confirm", key="bk_batch_confirm").strip().upper() == "CANCEL"
                else:
                    okb = True
                if st.button("▶ Run batch", type="primary", key="bk_batch_run",
                             disabled=not good or not okb or blocked or busy):
                    try:
                        D.start_batch(dict(rows=good, dry_run=dry_batch, headless=headless,
                                           auto_close=True, stop_on_fail=stop_fail))
                        st.toast("Batch started")
                    except (ValueError, RuntimeError) as e:
                        st.error(str(e))

    # ----- packing plan upload: one booking per Inv No., every PO filled
    with tab_plan:
        st.write("Upload one or more Packing Plan Excel files. Each **Inv No.** becomes one booking: Nexus steps 1-4, then the "
                 "Commodity Description of the **top PO** is filled with all the products of that invoice joined with /.")
        up_pp = st.file_uploader("Packing Plan file(s) (.xlsx)", type=["xlsx"], key="bk_pp_files",
                                 accept_multiple_files=True)
        up_cons = st.file_uploader("Consignee file(s) (.xls / .xlsx) - optional", type=["xls", "xlsx"],
                                   key="bk_cons_files", accept_multiple_files=True,
                                   help="One sheet per Customer No. The comment box becomes: Inv No. - consignee address. "
                                        "Without a consignee file the comment is only the Inv No.")
        consignees = None
        if up_cons:
            cparts, seen = [], set()
            for f in up_cons:
                data = f.getvalue()
                h = hashlib.md5(data).hexdigest()
                if h in seen:                                   # same file uploaded twice
                    continue
                seen.add(h)
                c, cerr = _parse_consignees(data)
                if cerr:
                    st.error(f"{f.name}: {cerr}")
                else:
                    cparts.append((f.name, c))
            if cparts:
                consignees, cnotes = D.merge_consignees(cparts)
                st.caption(f"{len(consignees)} consignee(s) loaded from {len(cparts)} file(s).")
                for n in cnotes:
                    st.warning(n)
        if up_pp:
            raw = b"".join(f.getvalue() for f in up_pp)         # only used to key the table below
            pparts, seen = [], set()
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
                    st.error(f"{f.name}: {ferr}")
                elif not fj:
                    st.warning(f"{f.name}: no invoice rows found (a row needs both Inv No. and PO Number).")
                else:
                    pparts.append((f.name, fj))
            jobs, pnotes = D.merge_plans(pparts)
            for n in pnotes:
                st.warning(n)
            if not jobs:
                if not pparts:
                    st.info("No usable Packing Plan file yet (see the messages above).")
            else:
                import pandas as pd
                by_inv = {j["invoice"]: j for j in jobs}
                o1, o2, o3 = st.columns(3)
                load_type = o1.text_input("Shipment load type", "LCL", key="bk_pp_load")
                same = o2.toggle("Same product text for every PO", value=False, key="bk_pp_same",
                                 help="Off: each PO uses its own DESCRIPTION (text before the fabric content).")
                fixed = o3.text_input("Product text", "WOMEN'S T-SHIRT", disabled=not same, key="bk_pp_fixed")
                fixed = fixed if same else ""
                submit = st.toggle("Submit the booking after Preview (wait until the status is Active)", value=True,
                                   key="bk_pp_submit",
                                   help="On: after the top PO is filled the robot clicks Preview, then Submit, and waits "
                                        "for the status Active. Off: it stops at the Preview page and you submit by hand.")
                save_pdf = st.toggle("Save the booking PDF (from the Nexus side bar, after Submit)", value=False,
                                     key="bk_pp_pdf",
                                     help="Saved in rpa_booking/pdfs as <invoice>_<booking no>.pdf")

                table = pd.DataFrame([dict(run=not D.job_problem(j, consignees=consignees), invoice=j["invoice"],
                                           customer=", ".join(j["customers"]), plan_ref=j["plan_ref"], date=j["date"],
                                           season=j["season"], pos=len(j["po_map"]), pcs=j["pcs"],
                                           comment=D.booking_comment(j, consignees)[0],
                                           file=", ".join(j.get("files", []))) for j in jobs])
                st.caption("Packing plan, date and season can be edited here. Tick Run for the invoices to book.")
                key_src = raw + b"".join(f.getvalue() for f in (up_cons or []))
                edited = st.data_editor(
                    table, hide_index=True, use_container_width=True,
                    disabled=["invoice", "customer", "pos", "pcs", "comment", "file"],
                    key="bk_pp_table_" + hashlib.md5(key_src).hexdigest()[:8],
                    column_config={"run": st.column_config.CheckboxColumn("Run"),
                                   "invoice": "Inv No.", "customer": "GPS Customer No.",
                                   "comment": st.column_config.TextColumn("Comment box text", width="large"),
                                   "plan_ref": st.column_config.TextColumn("Packing plan"),
                                   "date": st.column_config.TextColumn("Cargo ready (yyyy-mm-dd)"),
                                   "season": "Season", "pos": "POs", "pcs": "Pcs", "file": "Packing Plan file"})

                ready, problems, unticked = [], [], 0
                for r in edited.to_dict("records"):
                    j = dict(by_inv[r["invoice"]], plan_ref=_s(r["plan_ref"]), date=_s(r["date"]), season=_s(r["season"]))
                    prob = D.job_problem(j, load_type, consignees)
                    if not r["run"]:
                        unticked += bool(prob)
                    elif prob:
                        problems.append(f"{j['invoice']}: {prob}")
                    else:
                        ready.append(j)

                m1, m2, m3 = st.columns(3)
                m1.metric("Invoices in file", len(jobs),
                          f"{sum(len(j['po_map']) for j in jobs)} POs, {sum(j['pcs'] for j in jobs)} pcs",
                          delta_color="off")
                m2.metric("Ready to run", len(ready))
                m3.metric("POs / pcs to book", f"{sum(len(j['po_map']) for j in ready)} / {sum(j['pcs'] for j in ready)}")
                if unticked:
                    st.info(f"{unticked} invoice(s) cannot run yet (no Packing Plan number in the file). "
                            "Type the number in the table and tick Run.")
                for line in problems:
                    st.warning(line + "  (ticked, so it will be skipped)")
                for j in ready:
                    for n in j["notes"]:
                        st.warning(f"{j['invoice']}: {n}")

                if consignees:
                    with st.expander("Full comment box texts (what will be typed in Nexus)", expanded=True):
                        for j in jobs:
                            text, prob = D.booking_comment(j, consignees)
                            st.markdown(f"**{_md(j['invoice'])}**: ⚠️ {_md(prob)}" if prob else _md(text))

                with st.expander("Preview the Commodity Description texts"):
                    pick = st.selectbox("Invoice", list(by_inv), key="bk_pp_pick")
                    st.dataframe([dict(PO=po, text=t) for po, t in D.preview_texts(by_inv[pick], fixed)],
                                 use_container_width=True, hide_index=True)

                if submit:
                    st.warning("This robot **creates and submits** real bookings in Infor Nexus. Test one invoice first "
                               "(untick the others) or switch Submit off to stop at the Preview page.")
                stop_fail = st.checkbox("Stop at the first failed invoice", value=True, key="bk_pp_stop")
                if st.button(f"▶ Run {len(ready)} invoice(s)" + ("" if submit else " (stop at Preview)"),
                             type="primary", key="bk_pp_run", disabled=not ready or blocked or busy):
                    try:
                        D.start_batch(dict(rows=D.plan_rows(ready, load_type, fixed, consignees, submit, save_pdf),
                                           dry_run=True, headless=headless, auto_close=True, stop_on_fail=stop_fail))
                        st.toast("Batch started")
                    except (ValueError, RuntimeError, OSError) as e:
                        st.error(str(e))

    # ----- screenshots
    with tab_shots:
        shots = sorted(D.SHOTS.glob("*.png"), key=lambda f: -f.stat().st_mtime)[:12] if D.SHOTS.exists() else []
        if st.button("Refresh", key="bk_shots_refresh"):
            st.rerun()
        if not shots:
            st.caption("No screenshots yet. They appear here after a task runs.")
        cols = st.columns(3)
        for i, f in enumerate(shots):
            with cols[i % 3]:
                st.image(str(f), caption=f"{f.name} ({_fmt_time(f.stat().st_mtime)})")

    # ----- progress + live log (all tabs)
    _batch_status()
    st.divider()
    st.subheader("Live log")
    _live_log()
