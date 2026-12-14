"""
Streamlit page for the Infor Nexus PACKING PLAN robot (rpa_packing_plan).

Used by app_streamlit.py:

    from packing_plan_page import render_packing_plan, is_busy
    render_packing_plan(other_busy=...)

Needs the folder `rpa_packing_plan/` (the project from rpa_packing_plan.zip) next to app_streamlit.py.
All logic (job queue, runner, Excel transform, health checks) comes from rpa_packing_plan/dashboard/backend.py -
the same code the standalone Flask dashboard uses, so both UIs always agree.
"""
from __future__ import annotations

import importlib.util
import io
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st
from openpyxl import load_workbook

BASE = Path(__file__).parent
PK_DIR = BASE / "rpa_packing_plan"
BACKEND_FILE = PK_DIR / "dashboard" / "backend.py"
BACKEND_NAME = "pk_backend"
IS_WINDOWS = os.name == "nt"

STATUS_ICON = {"queued": "⏳ queued", "running": "🟢 running", "done": "✅ done", "failed": "❌ failed",
               "stopped": "⏹ stopped", "invalid": "⚠️ invalid"}


# What the Create robot does in Infor Nexus for every invoice (Validate / Approve / PDF: see the 'Validate / PDF' tab).
PROCESS_STEPS = [
    ("1", "Applications menu", "Open **Applications** in the top bar."),
    ("2", "Orders", "Choose **Orders** (column *Sourcing*)."),
    ("3", "Search the order", "Type the order / PO number in the **Order** box."),
    ("4", "Apply", "Click **Apply** to filter the list."),
    ("5", "Open the order", "Click the folder icon at the start of the order row."),
    ("6", "Open the Packing Plan", "Under *Plans & Shipments*, click the plan number (Type = Packing Plan)."),
]


# ---------------------------------------------------------------- backend (loaded once per server process)
@st.cache_resource(show_spinner="Starting the Packing Plan engine...")
def _backend():
    """The backend creates the job database and ONE background runner thread, so it must exist only once."""
    if BACKEND_NAME in sys.modules:
        return sys.modules[BACKEND_NAME]
    spec = importlib.util.spec_from_file_location(BACKEND_NAME, BACKEND_FILE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[BACKEND_NAME] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(BACKEND_NAME, None)
        raise
    return mod


def is_busy() -> bool:
    """True while the packing robot has work in progress. Never loads the backend by itself (cheap for other pages)."""
    if _VAL_RUNNER is not None and _VAL_RUNNER.running:
        return True
    m = sys.modules.get(BACKEND_NAME)
    if m is None:
        return False
    try:
        return m.runner.state() != "idle"
    except Exception:
        return False


# ---------------------------------------------------------------- helpers
def _parse_raw(bk, raw: bytes) -> dict:
    """Raw buyer packing plan -> cartons. If the fixed header names do not match, AI (if set up) looks for the columns."""
    res = bk.tf.parse_packing_plan(raw)
    if str(res.get("error", "")).startswith("No header row found"):
        ready, why = bk.ai.status()
        if ready:
            try:
                m = bk.ai.map_columns(raw)
                r2 = bk.tf.parse_packing_plan(raw, m) if m else {"error": "AI could not find the columns"}
                if not r2.get("error"):
                    r2["warnings"] = [f"AI found the columns in sheet '{m['sheet']}', header row {m['header_row']} "
                                      "- check the preview before you queue"] + r2.get("warnings", [])
                    res = r2
            except Exception as e:  # noqa: BLE001
                res["error"] += f" (AI column search failed: {e})"
        else:
            res["error"] += f" Tip: {why[0].lower() + why[1:]} so AI can read other layouts."
    return res


def _lines_txt(lines) -> str:
    """'4502480858: 10,20,30' for a carton that holds only some lines of a PO (the PO is split over 2+ cartons)."""
    if not lines:
        return ""
    return "; ".join(f"{po}: {','.join(str(x) for x in ls)}" for po, ls in dict(lines).items())


def _cartons_df(res: dict, only_problems: bool) -> pd.DataFrame:
    rows = []
    for inv in res["invoices"]:
        for c in inv["cartons"]:
            bad = bool(c["errors"])
            if only_problems and not (bad or c["warnings"]):
                continue
            rows.append({
                "invoice": inv["invoice"], "carton": str(c["no"]), "POs": len(c["pos"]),
                "PO lines": _lines_txt(c.get("lines")),
                "size": c["size"], "TAC": c["tac"], "qty": c["qty"], "NW": c["nw"], "GW": c["gw"],
                "check": ("❌ " + "; ".join(c["errors"])) if bad else
                         (("⚠️ " + "; ".join(c["warnings"])) if c["warnings"] else "✅ OK"),
            })
    return pd.DataFrame(rows)


def _jobs_df(bk, jobs: list[dict]) -> pd.DataFrame:
    rows = []
    for j in jobs:
        t = j.get("timings") or {}
        rows.append({
            "id": j["id"], "invoice": j.get("invoice") or "", "cartons": j.get("carton") or "",
            "POs": j.get("po_count", 0), "pkg": j.get("pkg") or "", "NW": j.get("nw") or "", "GW": j.get("gw") or "",
            "customer": j.get("customer") or "", "country": j.get("country") or "",
            "status": STATUS_ICON.get(j["status"], j["status"]),
            "seconds": t.get("total", ""), "message": j.get("message") or "",
        })
    return pd.DataFrame(rows)


def _shot_path(bk, jid: int):
    r = bk.q("SELECT shot FROM jobs WHERE id=?", (jid,))
    if r and r[0]["shot"]:
        p = Path(r[0]["shot"])
        p = (p if p.is_absolute() else bk.ROOT / p).resolve()
        if p.is_file() and (bk.ROOT / "screenshots").resolve() in p.parents:   # only our own screenshots folder
            return p
    return None


def _read_log(bk, jid: int) -> str:
    p = bk.JOB_LOGS / f"job_{jid}.log"
    return p.read_text("utf-8", errors="replace") if p.exists() else ""


def _show_health(h: dict):
    icon = {"ok": "🟢", "off": "⚪", "warn": "🟠", "bad": "🔴"}
    for c in h["checks"]:
        line = f"{icon[c['state']]} **{c['label']}** - {c['detail']}"
        if c["hint"]:
            line += f"  \n&nbsp;&nbsp;&nbsp;&nbsp;↳ {c['hint']}"
        st.markdown(line)
    st.caption(f"Checked {h['checked_at']}")


# ---------------------------------------------------------------- the page
def _render_create(other_busy: bool = False):

    if not BACKEND_FILE.exists():
        st.error(f"The Packing Plan project was not found. Put the folder `rpa_packing_plan` (from rpa_packing_plan.zip) "
                 f"next to app_streamlit.py - expected `{BACKEND_FILE}`.")
        return
    need = ["rpa_worker.py", "main.py", "core/config.py", "core/browser.py", "core/step.py", "core/logger.py",
            "core/progress.py", "core/gateway.py", "core/session_guard.py", "core/__init__.py", "steps/__init__.py",
            "steps/login.py", "steps/navigate.py", "steps/order_search.py", "steps/invoice_packing.py",
            "steps/item_packing.py", "steps/find_order.py", "steps/validate_approve.py", "config/carton_map.json"]
    missing = [f for f in need if not (PK_DIR / f).exists()]
    if missing:
        st.error("The `rpa_packing_plan` folder is incomplete - these files are missing: " + ", ".join(f"`{m}`" for m in missing)
                 + ". Copy the WHOLE project folder (e.g. from the zip) into your repo / app folder, and make sure "
                   "they are committed (check .gitignore).")
        return
    try:
        bk = _backend()
    except Exception as e:  # noqa: BLE001
        st.error(f"The Packing Plan engine could not start: {e}")
        return
    if not hasattr(bk, "split_note"):   # an old backend.py is still loaded (cached in this server process)
        st.error("The page is new but the Packing Plan engine in memory is the OLD one, so Split run cannot work. "
                 "1) Check that the new `backend.py` is saved as `rpa_packing_plan/dashboard/backend.py` "
                 "(not next to app_streamlit.py).  2) Reboot the app (Manage app > Reboot) so the engine is loaded again.")
        return

    state = bk.runner.state()
    busy = state != "idle"                      # running / pausing / stopping / ready (between two jobs)
    settings = bk.load_settings()
    env = bk.env_status()
    if not env["credentials"]:
        st.error("Nexus login is missing: set NEXUS_USER_3 / NEXUS_PASS_3 in `.env` "
                 "next to this app, or in Secrets on Streamlit Cloud.")

    left, right = st.columns([1, 1.4], gap="large")

    # ================================================================ left: packing plan, options, run
    with left:
        st.subheader("1 · Packing plan")
        src = st.radio("Source", ["Raw buyer packing plan", "Bot template (Excel)"], horizontal=True,
                       key="pk_src", disabled=busy or other_busy)

        if src == "Raw buyer packing plan":
            up = st.file_uploader("Buyer's packing plan (.xlsx) - cartons, sizes and weights are found automatically",
                                  type=["xlsx", "xlsm"], key="pk_raw", disabled=busy or other_busy)
            if up is not None:
                key = f"{up.name}-{up.size}"
                if st.session_state.get("pk_raw_key") != key:             # parse only once, not on every refresh
                    raw = up.getvalue()
                    bk.UPLOADS.mkdir(parents=True, exist_ok=True)
                    (bk.UPLOADS / f"{datetime.now():%Y%m%d_%H%M%S}_raw_{Path(up.name).name}").write_bytes(raw)
                    with st.spinner("Reading the packing plan..."):
                        res = _parse_raw(bk, raw)
                    res["filename"] = Path(up.name).name
                    st.session_state.update(pk_raw_key=key, pk_res=res, pk_queued_msg=None)
            else:
                for k in ("pk_raw_key", "pk_res"):
                    st.session_state.pop(k, None)

            res = st.session_state.get("pk_res")
            if res and res.get("error"):
                st.error(res["error"])
            elif res:
                t = res["totals"]
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("Invoices", t["invoices"])
                m2.metric("Ready", t["invoices_ok"])
                m3.metric("Cartons", t["cartons"])
                m4.metric("Problems", t["problems"])
                st.caption(f"Sheet `{res['sheet']}`, header row {res['header_row']}. "
                           + ("Columns: " + ", ".join(f"{k} = {v}" for k, v in res["columns"].items())
                              if res.get("columns") else ""))
                for w in res.get("warnings", [])[:6]:
                    st.warning(w)
                if len(res.get("warnings", [])) > 6:
                    with st.expander(f"{len(res['warnings']) - 6} more warnings"):
                        for w in res["warnings"][6:]:
                            st.write("• " + w)
                only_p = st.checkbox("Show only cartons with a problem or a note", value=t["problems"] > 0,
                                     key="pk_only_problems")
                df = _cartons_df(res, only_p)
                if df.empty:
                    st.success("Every carton is OK.")
                else:
                    st.dataframe(df, hide_index=True, use_container_width=True)
                if t["invoices_problem"]:
                    st.info(f"{t['invoices_problem']} invoice(s) have a problem carton and will NOT be queued - the robot "
                            "ends an invoice with Preview, so a half-packed invoice must never run. Fix the packing plan "
                            "(or add the missing size to `rpa_packing_plan/config/carton_map.json`) and upload it again.")
                c1, c2 = st.columns(2)
                if c1.button(f"➕ Queue {t['invoices_ok']} ready invoice(s)", type="primary", key="pk_queue_raw",
                             use_container_width=True, disabled=busy or other_busy or t["invoices_ok"] == 0):
                    rows = bk.tf.to_bot_rows(res, only_ok=True)
                    out = bk.insert_jobs(rows, datetime.now().strftime("%Y%m%d_%H%M%S"), res["filename"])
                    st.session_state["pk_queued_msg"] = (
                        f"Queued {out['added']} job(s) ({out['cartons']} cartons)" + bk.split_note(out)
                        + (f" - {out['invalid']} not queued (see the queue: invalid)" if out["invalid"] else ""))
                    st.rerun()
                c2.download_button("⬇ Bot template", bk.build_template(bk.tf.to_bot_rows(res)),
                                   file_name=Path(res["filename"]).stem + "_bot_template.xlsx",
                                   mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                   key="pk_dl_tpl", use_container_width=True,
                                   help="Check or edit the cartons in Excel first, then upload it as 'Bot template'.")
        else:
            up = st.file_uploader("Bot template (.xlsx) with PO Number + Pkg Code columns", type=["xlsx", "xlsm"],
                                  key="pk_tpl", disabled=busy or other_busy)
            st.download_button("⬇ Blank template", bk.build_template(), file_name="packing_plan_template.xlsx",
                               mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", key="pk_dl_blank")
            if up is not None:
                key = f"{up.name}-{up.size}"
                if st.session_state.get("pk_tpl_key") != key:
                    raw = up.getvalue()
                    bk.UPLOADS.mkdir(parents=True, exist_ok=True)
                    (bk.UPLOADS / f"{datetime.now():%Y%m%d_%H%M%S}_{Path(up.name).name}").write_bytes(raw)
                    rows, err = bk.parse_excel(raw)
                    st.session_state.update(pk_tpl_key=key, pk_tpl_rows=rows, pk_tpl_err=err, pk_tpl_name=Path(up.name).name,
                                            pk_queued_msg=None)
                if st.session_state.get("pk_tpl_err"):
                    st.error(st.session_state["pk_tpl_err"])
                else:
                    rows = st.session_state.get("pk_tpl_rows", [])
                    st.success(f"{len(rows)} row(s) read - rows with the same Invoice No. are the cartons of one invoice")
                    st.dataframe(pd.DataFrame([{k: r.get(k, "") for k in
                                                ("invoice", "carton", "po", "lines", "pkg", "nw", "gw", "customer", "country")}
                                               for r in rows]), hide_index=True, use_container_width=True)
                    if st.button(f"➕ Queue {len(rows)} row(s)", type="primary", key="pk_queue_tpl",
                                 disabled=busy or other_busy or not rows):
                        out = bk.insert_jobs(rows, datetime.now().strftime("%Y%m%d_%H%M%S"), st.session_state["pk_tpl_name"])
                        st.session_state["pk_queued_msg"] = (
                            f"Queued {out['added']} job(s) ({out['cartons']} cartons)" + bk.split_note(out)
                            + (f" - {out['invalid']} invalid (see the queue)" if out["invalid"] else ""))
                        st.rerun()
            else:
                for k in ("pk_tpl_key", "pk_tpl_rows", "pk_tpl_err"):
                    st.session_state.pop(k, None)

        if st.session_state.get("pk_queued_msg"):
            st.success(st.session_state["pk_queued_msg"])

        with st.expander("Add one carton by hand"):
            with st.form("pk_manual", clear_on_submit=True):
                f1, f2 = st.columns(2)
                m_po = f1.text_input("PO number(s), comma separated")
                m_pkg = f2.text_input("Pkg Code (TAC52) or size (40x28x20 cm)")
                f3, f4 = st.columns(2)
                m_nw = f3.text_input("Net weight kg (default 0.2)")
                m_gw = f4.text_input("Gross weight kg (default 0.8)")
                m_lines = st.text_input("PO lines (only if a PO is split over 2+ cartons)", placeholder="4502480858:10+20+30")
                if st.form_submit_button("Add to queue", disabled=busy or other_busy):
                    row = {"po": bk.clean_cell(m_po), "pkg": bk.clean_cell(m_pkg), "nw": bk.clean_cell(m_nw),
                           "gw": bk.clean_cell(m_gw), "row_no": None,
                           "lines": bk.clean_cell(m_lines)}
                    err = bk.validate(row["po"], row["pkg"], row["nw"], row["gw"], "")
                    if err:
                        st.error(err)
                    else:
                        out = bk.insert_jobs([row], datetime.now().strftime("%Y%m%d_%H%M%S"), "manual")
                        (st.error if out["invalid"] else st.success)(
                            "Duplicate - this PO is already in the queue" if out["invalid"] else "Added to the queue")

        # ---------------------------------------------------------- options
        st.subheader("2 · Options")
        o_stop = st.checkbox("Pause when a job fails", value=settings["stop_on_fail"], disabled=busy, key="pk_o_stop")
        o_fresh = st.checkbox("Fresh Nexus login on the next Start", value=settings["fresh_login"], disabled=busy,
                              key="pk_o_fresh")
        o_rerun = st.checkbox("Rerun failed jobs once after the whole queue has finished", value=settings.get("rerun_failed", True),
                              disabled=busy, key="pk_o_rerun")
        o_speed = st.checkbox("Check internet speed before Start", value=settings["speed_check"], disabled=busy,
                              key="pk_o_speed")
        o_split = st.checkbox("Split run: invoices with more than 100 POs are queued as 2 runs (part 2 starts after part 1 is done)",
                              value=settings.get("split_run", False), disabled=busy, key="pk_o_split",
                              help="Off: every invoice is one run. On: when you queue an invoice with more than 100 POs it becomes "
                                   "2 rows, e.g. SC260530 [1/2] and [2/2], each its own Packing Plan. Part 2 only "
                                   "starts after part 1 is Done (a carton and its POs are never split). Tick it "
                                   "BEFORE you queue the invoice. Invoices with 100 POs or fewer are not affected.")
        with st.expander("More"):
            o_head = st.checkbox("Headless browser", value=settings["headless"], disabled=busy, key="pk_o_head")
        if not IS_WINDOWS:
            o_head = True                       # a server has no screen
        new = dict(headless=bool(o_head), stop_on_fail=o_stop, fresh_login=o_fresh, speed_check=o_speed, rerun_failed=o_rerun,
               split_run=o_split, validate_approve=False)   # Validate/Approve/PDF now live on the 'Validate / PDF' tab
        if not busy and any(bool(settings.get(k)) != v for k, v in new.items()):
            bk.save_settings(new)
        if not new["headless"]:
            st.caption("The robot browser opens on this PC's screen. Leave it alone while a job runs.")

        # ---------------------------------------------------------- run
        st.subheader("3 · Run")
        counts = {k: 0 for k in ("queued", "running", "done", "failed", "stopped", "invalid")}
        for j in bk.q("SELECT status FROM jobs"):
            counts[j["status"]] = counts.get(j["status"], 0) + 1
        st.warning("This robot **creates and fills Packing Plans in Infor Nexus** (it ends each invoice with Preview). "
                   "Try one invoice first. Validate / Approve / PDF: use the **Validate / PDF** tab.")
        with st.expander("What the robot does in Nexus (step by step)"):
            for n, title, text in PROCESS_STEPS:
                st.markdown(f"🟢 **{n}. {title}** - {text}")
            st.caption("Validate, Approve and PDF are on the 'Validate / PDF' tab.")
        if other_busy:
            st.caption("Another robot is running - wait for it to finish (they share the same Nexus account).")
        c1, c2, c3 = st.columns(3)
        if c1.button("▶ Start", type="primary", key="pk_start", use_container_width=True,
                     disabled=busy or other_busy or counts["queued"] == 0 or not env["credentials"]):
            warn = ""
            if settings.get("speed_check", True):
                with st.spinner("Checking the internet connection (3-10 s)..."):
                    sp = bk.speed_test()
                if sp["state"] == "bad":
                    st.session_state["pk_start_msg"] = ("error", f"Internet is too slow or offline ({sp['message']}). Fix the "
                                                         "connection, or untick 'Check internet speed before Start'.")
                    st.rerun()
                warn = sp["message"] if sp["state"] == "warn" else ""
            bk.runner.start()
            st.session_state["pk_start_msg"] = ("warning", f"Slow connection ({warn}) - the robot may time out.") if warn else None
            st.rerun()
        if c2.button("⏸ Pause after job", key="pk_pause", use_container_width=True, disabled=not busy):
            bk.runner.pause()
            st.rerun()
        if c3.button("■ Stop now", key="pk_stop", use_container_width=True, disabled=not busy):
            bk.runner.stop()
            time.sleep(1)
            st.rerun()
        msg = st.session_state.get("pk_start_msg")
        if msg:
            (st.error if msg[0] == "error" else st.warning)(msg[1])

        with st.expander("Health check"):
            hc1, hc2 = st.columns(2)
            if hc1.button("Run health check", key="pk_health_btn", use_container_width=True):
                st.session_state["pk_health"] = bk.health()
            if hc2.button("Test internet speed", key="pk_speed_btn", use_container_width=True):
                with st.spinner("Testing..."):
                    bk.speed_test()
                st.session_state["pk_health"] = bk.health()
            if st.session_state.get("pk_health"):
                _show_health(st.session_state["pk_health"])
            else:
                st.caption("Checks packages, browser, login, carton sizes, Nexus connection and AI.")

    # ================================================================ right: progress, queue, details
    with right:
        st.subheader("Progress")
        with bk.runner.lock:
            prog = dict(bk.runner.progress)
            cur = bk.runner.cur_id
        if busy:
            label = prog.get("label") or "Starting..."
            extra = f" · {prog['carton']}" if prog.get("carton") else ""
            st.progress(min(max(prog.get("pct", 0), 0), 100) / 100,
                        text=f"Job #{cur}: {label}{extra}" if cur else "Waiting for the next job...")
            if prog.get("sub"):
                st.caption(prog["sub"])
            st.info({"running": "🟢 Packing robot is running…", "pausing": "⏸ Pausing after this job…",
                     "stopping": "■ Stopping…", "ready": "🟢 Starting the next job…"}.get(state, state))
        else:
            n_done, n_fail = counts["done"], counts["failed"] + counts["stopped"]
            if n_done or n_fail or counts["queued"]:
                st.caption(f"Idle · {counts['queued']} queued · {n_done} done · {n_fail} failed or stopped")
            else:
                st.caption("Nothing in the queue yet - upload a packing plan on the left.")

        if cur:
            with st.expander(f"Live log - job #{cur}", expanded=True):
                st.code("\n".join(_read_log(bk, cur).splitlines()[-40:]) or "(no log yet)", language="text")

        st.subheader("Queue")
        jobs = [bk.job_view(j) for j in bk.q("SELECT * FROM jobs ORDER BY id DESC LIMIT 300")]
        k = st.columns(6)
        for col, name in zip(k, ("queued", "running", "done", "failed", "stopped", "invalid")):
            col.metric(name, counts.get(name, 0))
        if jobs:
            # "Select all" ticks every invoice that can be removed, then untick the ones you want to keep.
            removable = ("queued", "invalid", "failed", "stopped")
            st.session_state.setdefault("pk_sel_ver", 0)
            st.session_state.setdefault("pk_sel_default", False)
            sa, sb, _sp = st.columns([1, 1, 2])
            if sa.button("☑ Select all", key="pk_sel_all", use_container_width=True):
                st.session_state["pk_sel_default"] = True
                st.session_state["pk_sel_ver"] += 1
                st.rerun()
            if sb.button("☐ Select none", key="pk_sel_none", use_container_width=True):
                st.session_state["pk_sel_default"] = False
                st.session_state["pk_sel_ver"] += 1
                st.rerun()
            df = _jobs_df(bk, jobs)
            df.insert(0, "remove", [bool(st.session_state["pk_sel_default"]) and j["status"] in removable for j in jobs])
            edited = st.data_editor(
                df, hide_index=True, use_container_width=True, key=f"pk_ed_{st.session_state['pk_sel_ver']}",
                disabled=[c for c in df.columns if c != "remove"],
                column_config={"remove": st.column_config.CheckboxColumn("remove", default=False,
                                                                         help="Tick = remove this invoice from the queue")})
            flags = edited["remove"].tolist()
            sel_ids = [jobs[i]["id"] for i in range(min(len(jobs), len(flags))) if flags[i]]
            status_of = {j["id"]: j["status"] for j in jobs}
            sel_ok = [i for i in sel_ids if status_of.get(i) in removable]
            if sel_ids and len(sel_ok) < len(sel_ids):
                st.caption(f"{len(sel_ids) - len(sel_ok)} ticked row(s) are running or done and will be kept.")
            elif not sel_ids:
                st.caption("Click Select all, then untick the invoices you want to keep - or tick single rows.")
            if st.button(f"🗑 Remove selected ({len(sel_ok)})", key="pk_rm_sel", use_container_width=True,
                         disabled=not sel_ok):
                for i in sel_ok:
                    bk.x("DELETE FROM jobs WHERE id=?", (i,))
                    (bk.JOB_LOGS / f"job_{i}.log").unlink(missing_ok=True)
                st.session_state["pk_sel_default"] = False
                st.session_state["pk_sel_ver"] += 1
                st.rerun()
            b1, b2, b3, b4 = st.columns(4)
            if b1.button("↻ Retry failed", key="pk_retry_all", use_container_width=True,
                         disabled=busy or not (counts["failed"] or counts["stopped"])):
                bk.x("UPDATE jobs SET status='queued', message='', finished=NULL WHERE status IN ('failed','stopped')")
                st.rerun()
            for col, (which, label) in zip((b2, b3, b4), (("finished", "Clear done"), ("problems", "Clear problems"),
                                                          ("queued", "Clear queued"))):
                if col.button(label, key=f"pk_clear_{which}", use_container_width=True, disabled=busy):
                    sets = {"finished": ("done",), "problems": ("failed", "stopped", "invalid"), "queued": ("queued",)}[which]
                    ids = [r["id"] for r in bk.q(f"SELECT id FROM jobs WHERE status IN ({','.join('?' * len(sets))})", sets)]
                    for i in ids:
                        bk.x("DELETE FROM jobs WHERE id=?", (i,))
                        (bk.JOB_LOGS / f"job_{i}.log").unlink(missing_ok=True)
                    st.rerun()

            # ------------------------------------------------------ one job in detail
            st.subheader("Job details")
            by_id = {j["id"]: j for j in jobs}
            pick = st.selectbox("Job", list(by_id), key="pk_pick", format_func=lambda i: (
                f"#{i} · {by_id[i].get('invoice') or by_id[i]['po'][:20]} · {STATUS_ICON.get(by_id[i]['status'], by_id[i]['status'])}"))
            j = by_id.get(pick)
            if j:
                if j.get("message"):
                    (st.error if j["status"] in ("failed", "invalid") else st.info)(j["message"])
                t_log, t_cart, t_shot, t_time = st.tabs(["Log", "Cartons", "Screenshot", "Timing"])
                with t_log:
                    lg = _read_log(bk, j["id"])
                    st.code("\n".join(lg.splitlines()[-120:]) or "(no log)", language="text")
                    if lg:
                        st.download_button("⬇ Full log", lg, file_name=f"job_{j['id']}.log", key=f"pk_dllog_{j['id']}")
                with t_cart:
                    if j["cartons"]:
                        st.dataframe(pd.DataFrame([{"carton": c.get("no"), "POs": len(c.get("pos", [])),
                                                    "PO lines": _lines_txt(c.get("lines")), "pkg": c.get("pkg"), "NW": c.get("nw"),
                                                    "GW": c.get("gw"), "qty": c.get("qty")} for c in j["cartons"]]),
                                     hide_index=True, use_container_width=True)
                    else:
                        st.caption("No carton data.")
                with t_shot:
                    sp = _shot_path(bk, j["id"])
                    if sp:
                        st.image(str(sp))
                    else:
                        st.caption("No screenshot for this job.")
                with t_time:
                    if j["timings"]:
                        st.dataframe(pd.DataFrame([{"phase": lbl, "seconds": j["timings"].get(k_)}
                                                   for k_, lbl in bk.PHASES if k_ in j["timings"]]),
                                     hide_index=True, use_container_width=True)
                    else:
                        st.caption("No timing yet.")

                a1, a2, a3, a4 = st.columns(4)
                if a1.button("↻ Re-run", key="pk_rerun", use_container_width=True,
                             disabled=j["status"] not in ("failed", "stopped", "done") or j["status"] == "running"):
                    bk.x("UPDATE jobs SET status='queued', message='', finished=NULL WHERE id=?", (j["id"],))
                    st.rerun()
                if a2.button("🗑 Delete", key="pk_del", use_container_width=True, disabled=j["status"] == "running"):
                    bk.x("DELETE FROM jobs WHERE id=?", (j["id"],))
                    (bk.JOB_LOGS / f"job_{j['id']}.log").unlink(missing_ok=True)
                    st.rerun()
                if a3.button("⏭ Skip invoice", key="pk_skip", use_container_width=True,
                             disabled=not j.get("invoice") or j["status"] == "running",
                             help="Remove every not-yet-successful job of this invoice."):
                    ids = [r["id"] for r in bk.q(
                        "SELECT id FROM jobs WHERE invoice IN (?,?,?) AND status IN ('queued','invalid','failed','stopped')",
                        (bk.base_invoice(j["invoice"]), bk.base_invoice(j["invoice"]) + " [1/2]",
                         bk.base_invoice(j["invoice"]) + " [2/2]"))]
                    for i in ids:
                        bk.x("DELETE FROM jobs WHERE id=?", (i,))
                        (bk.JOB_LOGS / f"job_{i}.log").unlink(missing_ok=True)
                    st.rerun()
                ai_ready, ai_why = bk.ai.status()
                if a4.button("🤖 Explain (AI)", key="pk_ai", use_container_width=True,
                             disabled=j["status"] not in ("failed", "stopped") or not ai_ready,
                             help="" if ai_ready else ai_why):
                    cache = st.session_state.setdefault("pk_ai_cache", {})
                    ck = (j["id"], j.get("finished"))
                    if ck not in cache:
                        with st.spinner("Asking AI..."):
                            try:
                                cache[ck] = bk.ai.explain_failure(_read_log(bk, j["id"]) or (j.get("message") or ""),
                                                                  _shot_path(bk, j["id"]), os.getenv("AI_LANG", "en"))
                            except Exception as e:  # noqa: BLE001
                                cache[ck] = f"AI request failed: {e}"
                    st.session_state["pk_ai_show"] = ck
                ck = st.session_state.get("pk_ai_show")
                if ck and ck[0] == j["id"] and ck in st.session_state.get("pk_ai_cache", {}):
                    st.info(st.session_state["pk_ai_cache"][ck])

            with st.expander("Timing by PO count (average / max seconds)"):
                ts = bk.timing_summary()
                for g in ts.values():
                    st.markdown(f"**{g['label']}** · {g['jobs']} job(s)")
                    if g["phases"]:
                        st.dataframe(pd.DataFrame([{"phase": lbl, "n": g["phases"][k_]["n"], "avg s": g["phases"][k_]["avg"],
                                                    "max s": g["phases"][k_]["max"]}
                                                   for k_, lbl in bk.PHASES if k_ in g["phases"]]),
                                     hide_index=True, use_container_width=True)
        else:
            st.caption("The queue is empty.")

    if busy:                                       # auto-refresh while the robot is running
        time.sleep(1.5)
        st.rerun()


# ================================================================ "Validate plans": pick ONE PO per invoice -> Validate
# ---------------------------------------------------------------- write the Nexus plan number back into the buyer's Excel
def _col_idx(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n


def _col_letters(idx: int) -> str:
    s = ""
    while idx:
        idx, r = divmod(idx - 1, 26)
        s = chr(65 + r) + s
    return s


def _xlsx_sheet_path(zf, sheet_index: int) -> str:
    """Path of the n-th worksheet xml inside the .xlsx (workbook order)."""
    wb = zf.read("xl/workbook.xml").decode("utf-8")
    rels = zf.read("xl/_rels/workbook.xml.rels").decode("utf-8")
    ids = re.findall(r'<sheet\b[^>]*?\br:id="([^"]+)"', wb)
    rid = ids[sheet_index]
    for m in re.finditer(r"<Relationship\b[^>]*>", rels):
        tag = m.group(0)
        if re.search(r'\bId="%s"' % re.escape(rid), tag):
            target = re.search(r'\bTarget="([^"]+)"', tag).group(1)
            return target.lstrip("/") if target.startswith("/") else "xl/" + target
    raise KeyError("worksheet part not found")


def _plan_col_styles(xml: str, col: str, hrow: int) -> set[str]:
    """Style ids used by the cells of the plan column below the header ('0' when a cell has none)."""
    out = {"0"}
    for m in re.finditer(r'<c\b[^>]*?\br="%s(\d+)"([^>]*?)(?:/>|>.*?</c>)' % col, xml, re.S):
        if int(m.group(1)) > hrow:
            sm = re.search(r'\bs="(\d+)"', m.group(0)[: m.group(0).index(">") + 1])
            out.add(sm.group(1) if sm else "0")
    return out


def _numfmt_zero_styles(styles_xml: str, bases: set[str]):
    """Append a copy of each base cell style with number format '0' (plain whole number, no 6.29E+11).
    Returns (new styles.xml, {base style id: new style id})."""
    m = re.search(r"<cellXfs\b[^>]*>(.*?)</cellXfs>", styles_xml, re.S)
    if not m:
        raise ValueError("no cellXfs")
    xfs = re.findall(r"<xf\b[^>]*?(?:/>|>.*?</xf>)", m.group(1), re.S)
    mapping, clones = {}, []
    for b in sorted(bases, key=int):
        xf = xfs[int(b)]
        i = xf.index(">")
        tag, rest = xf[: i + 1], xf[i + 1:]
        selfclose = tag.endswith("/>")
        if selfclose:
            tag = tag[:-2].rstrip()
        tag = re.sub(r'\s(numFmtId|applyNumberFormat)="[^"]*"', "", tag)
        tag = tag.replace("<xf", '<xf numFmtId="1" applyNumberFormat="1"', 1) + ("/>" if selfclose else ">")
        mapping[b] = str(len(xfs) + len(clones))
        clones.append(tag + rest)
    new_block = m.group(0).replace("</cellXfs>", "".join(clones) + "</cellXfs>")
    new_block = re.sub(r'(<cellXfs\b[^>]*?\bcount=")\d+(")', lambda k: f"{k.group(1)}{len(xfs) + len(clones)}{k.group(2)}", new_block, count=1)
    return styles_xml.replace(m.group(0), new_block), mapping


def _patch_plan_cells(xml: str, col: str, targets: dict[int, str], hrow: int = 1, smap: dict[str, str] | None = None) -> str:
    """Put a number into cell <col><row> for every row in `targets`, editing the sheet XML text directly so that
    everything else in the workbook (shapes, styles, filters, links) stays byte-for-byte as it was."""
    ci = _col_idx(col)
    sm = re.search(r'<c\b[^>]*?\br="%s\d+"[^>]*?\bs="(\d+)"' % col, xml)
    default_s = sm.group(1) if sm else None
    smap = smap or {}
    sty = lambda s: smap.get(s or "0", s)      # noqa: E731  old style id -> style with number format '0'
    done: set[int] = set()

    def cell_xml(rnum: int, style: str | None, value: str) -> str:
        s = f' s="{style}"' if style else ""
        return f'<c r="{col}{rnum}"{s}><v>{value}</v></c>'

    def patch_row(m):
        rowxml = m.group(0)
        rnum = int(re.search(r'\br="(\d+)"', rowxml[: rowxml.index(">") + 1]).group(1))
        if rnum not in targets:
            if smap and rnum > hrow:                     # an existing plan number: just show it as a plain number
                cm = re.search(r'<c\b[^>]*?\br="%s%d"[^>]*?(?:/>|>.*?</c>)' % (col, rnum), rowxml, re.S)
                if cm and "<v>" in cm.group(0):
                    c = cm.group(0)
                    i = c.index(">")
                    tag = c[: i + 1]
                    sm_ = re.search(r'\bs="(\d+)"', tag)
                    tag = (re.sub(r'\bs="\d+"', f's="{sty(sm_.group(1))}"', tag) if sm_
                           else tag.replace(f'r="{col}{rnum}"', f'r="{col}{rnum}" s="{sty(None)}"', 1))
                    rowxml = rowxml.replace(c, tag + c[i + 1:], 1)
            return rowxml
        done.add(rnum)
        if "</row>" not in rowxml:                       # self-closing <row .../>
            head, body = rowxml[:-2].rstrip() + ">", ""
        else:
            i = rowxml.index(">")
            head, body = rowxml[: i + 1], rowxml[i + 1: -len("</row>")]
        for cm in re.finditer(r"<c\b[^>]*?(?:/>|>.*?</c>)", body, re.S):
            c = cm.group(0)
            ref = re.search(r'\br="([A-Z]+)\d+"', c).group(1)
            if ref == col:                               # replace the existing cell, keep its style
                st_ = re.search(r'\bs="(\d+)"', c[: c.index(">") + 1])
                body = body[: cm.start()] + cell_xml(rnum, sty(st_.group(1) if st_ else default_s), targets[rnum]) + body[cm.end():]
                return head + body + "</row>"
            if _col_idx(ref) > ci:                       # first cell to the right -> insert before it
                body = body[: cm.start()] + cell_xml(rnum, sty(default_s), targets[rnum]) + body[cm.start():]
                return head + body + "</row>"
        return head + body + cell_xml(rnum, sty(default_s), targets[rnum]) + "</row>"

    xml = re.sub(r"<row\b[^>]*?(?:/>|>.*?</row>)", patch_row, xml, flags=re.S)
    for rnum in sorted(set(targets) - done):             # a row that has no <row> element at all
        new = f'<row r="{rnum}">{cell_xml(rnum, sty(default_s), targets[rnum])}</row>'
        nxt = next((m for m in re.finditer(r'<row\b[^>]*?\br="(\d+)"', xml) if int(m.group(1)) > rnum), None)
        pos = nxt.start() if nxt else xml.index("</sheetData>")
        xml = xml[:pos] + new + xml[pos:]
    return xml


def _xlsx_write_plans(raw: bytes, plans: dict[str, str], split_plans: dict[str, list] | None = None):
    """Write each invoice's Nexus plan number into the 'PACKING PLAN' column of the buyer's Excel, on every row of that
    invoice (including the blank separator rows between its cartons, like the sheet already does).
    split_plans = {invoice: [(plan_no, {po, ...}), ...]} is for invoices that were created as 2 Packing Plans (Split
    run): each plan number is written only on the rows of the POs that are in THAT plan (the blank separator rows
    between cartons follow the carton above them).
    Returns (new_xlsx_bytes, report_rows, error)."""
    import zipfile
    try:
        wb = load_workbook(io.BytesIO(raw), data_only=True)
    except Exception as e:  # noqa: BLE001
        return b"", [], f"Excel could not be read: {e}"
    hit = None
    for si, ws in enumerate(wb.worksheets):
        for n, row in enumerate(ws.iter_rows(min_row=1, max_row=15, values_only=True), start=1):
            names = [_norm(c) for c in row]
            if "invno" in names and "ponumber" in names:
                hit = (si, ws, n, names.index("invno") + 1, names.index("packingplan") + 1 if "packingplan" in names else 0,
                       names.index("ponumber") + 1)
                break
        if hit:
            break
    if not hit:
        return b"", [], "No header row with 'Inv No.' and 'PO Number' found."
    si, ws, hrow, c_inv, c_plan, c_po = hit
    if not c_plan:
        return b"", [], "The sheet has no 'PACKING PLAN' column."
    blocks: dict[str, list[int]] = {}
    for r in range(hrow + 1, ws.max_row + 1):
        inv = _cell(ws.cell(r, c_inv).value)
        if inv:
            b = blocks.setdefault(inv, [r, r])
            b[1] = r
    targets: dict[int, str] = {}
    report = []
    for inv, plan in plans.items():
        if inv not in blocks:
            report.append({"invoice": inv, "plan": plan, "rows": 0, "note": "invoice not found in the Excel"})
            continue
        a, b = blocks[inv]
        rows = [r for r in range(a, b + 1) if not _cell(ws.cell(r, c_inv).value) or _cell(ws.cell(r, c_inv).value) == inv]
        old = {_cell(ws.cell(r, c_plan).value) for r in rows} - {""}
        for r in rows:
            targets[r] = plan
        note = "written" if not old or old == {plan} else f"replaced {', '.join(sorted(old))}"
        if old == {plan}:
            note = "already there"
        report.append({"invoice": inv, "plan": plan, "rows": len(rows), "note": note})
    for inv, parts in (split_plans or {}).items():                # invoice created as 2 Packing Plans
        if inv not in blocks:
            report.append({"invoice": inv, "plan": " / ".join(p_ for p_, _ in parts), "rows": 0,
                           "note": "invoice not found in the Excel"})
            continue
        a, b = blocks[inv]
        rows = [r for r in range(a, b + 1) if not _cell(ws.cell(r, c_inv).value) or _cell(ws.cell(r, c_inv).value) == inv]
        cnt = {p_: 0 for p_, _ in parts}
        cur, unmatched = None, 0
        for r in rows:
            po = _cell(ws.cell(r, c_po).value)
            if po:
                cur = next((p_ for p_, pset in parts if po in pset), None)
                if cur is None:
                    unmatched += 1
            if cur:                                           # blank separator rows follow the carton above
                targets[r] = cur
                cnt[cur] += 1
        for p_, _ in parts:
            report.append({"invoice": f"{inv} [{[x for x, _ in parts].index(p_) + 1}/{len(parts)}]", "plan": p_,
                           "rows": cnt[p_], "note": "written" if cnt[p_] else "no row of this plan found in the Excel"})
        if unmatched:
            report.append({"invoice": inv, "plan": "", "rows": unmatched,
                           "note": f"{unmatched} PO row(s) are in none of the 2 plans - left empty"})
    if not targets:
        return b"", report, "None of the invoices was found in the Excel."
    zin = zipfile.ZipFile(io.BytesIO(raw))
    sheet_part = _xlsx_sheet_path(zin, si)
    col = _col_letters(c_plan)
    sheet_xml = zin.read(sheet_part).decode("utf-8")
    styles_xml, smap = None, {}
    try:                                                  # plan column shown as a plain number (629575697369, not 6.29576E+11)
        styles_xml, smap = _numfmt_zero_styles(zin.read("xl/styles.xml").decode("utf-8"), _plan_col_styles(sheet_xml, col, hrow))
    except Exception:  # noqa: BLE001
        styles_xml, smap = None, {}
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == sheet_part:
                data = _patch_plan_cells(sheet_xml, col, targets, hrow, smap).encode("utf-8")
            elif item.filename == "xl/styles.xml" and styles_xml:
                data = styles_xml.encode("utf-8")
            zout.writestr(item, data)
    return out.getvalue(), report, ""

SPLIT_PO_LIMIT = 100        # Create tab "Split run": an invoice with MORE than this many POs becomes 2 Packing Plans
HISTORY_FILE = PK_DIR / "validate_history.json"
_HIST_LOCK = threading.Lock()


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(name))


def _hist_load() -> dict:
    try:
        import json
        return json.loads(HISTORY_FILE.read_text("utf-8")) if HISTORY_FILE.exists() else {}
    except Exception:  # noqa: BLE001
        return {}


def _plan_from_log(bk, invoice: str) -> str:
    """Packing Plan number the robot opened for this invoice (PLAN_NUMBER=... or 'Plan/Shipment: ...' in its log)."""
    try:
        lt = (bk.JOB_LOGS / f"validate_{_safe(invoice)}.log").read_text("utf-8", errors="replace")
        pm = re.findall(r"PLAN_NUMBER=(\d{8,})", lt) or re.findall(r"Plan/Shipment:\s*(\d{8,})", lt)
        return pm[-1] if pm else ""
    except Exception:  # noqa: BLE001
        return ""


def _pos_from_log(bk, invoice: str) -> list:
    """POs that are inside the Packing Plan the robot opened (PLAN_POS=... in its log)."""
    try:
        lt = (bk.JOB_LOGS / f"validate_{_safe(invoice)}.log").read_text("utf-8", errors="replace")
        pm = re.findall(r"PLAN_POS=([0-9,]+)", lt)
        return [x for x in pm[-1].split(",") if x] if pm else []
    except Exception:  # noqa: BLE001
        return []


def _hist_add(invoice: str, status: str, mode: str, plan: str = "", pos: list | None = None) -> None:
    """Remember that an invoice was run (so the UI can ask before running it again) and its Packing Plan number."""
    import json
    with _HIST_LOCK:
        h = _hist_load()
        h[invoice] = {"when": datetime.now().strftime("%Y-%m-%d %H:%M"), "status": status, "mode": mode, "plan": plan, "pos": list(pos or [])}
        try:
            HISTORY_FILE.write_text(json.dumps(h, ensure_ascii=False, indent=1), "utf-8")
        except Exception:  # noqa: BLE001
            pass


def _last_run(bk, invoice: str) -> dict | None:
    """Earlier successful run of this invoice: from the history file, else from an old robot log that finished OK."""
    h = _hist_load().get(invoice)
    if h and h.get("status") == "done":
        return dict(h, plan=h.get("plan") or _plan_from_log(bk, invoice), pos=h.get("pos") or _pos_from_log(bk, invoice))
    lp = bk.JOB_LOGS / f"validate_{_safe(invoice)}.log"
    try:
        lt_ = lp.read_text("utf-8", errors="replace") if lp.exists() else ""
        if lt_ and "All steps completed" in lt_ and "Packing Plan cancelled" not in lt_:
            return {"when": datetime.fromtimestamp(lp.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
                    "status": "done", "mode": "earlier run", "plan": _plan_from_log(bk, invoice),
                    "pos": _pos_from_log(bk, invoice)}
    except Exception:  # noqa: BLE001
        pass
    return None


class _ValRunner:
    """Runs `main.py --flow validate` once per invoice, one after the other, in a background thread."""

    def __init__(self):
        self.lock = threading.Lock()
        self.items: list[dict] = []
        self.running = False
        self.stop_flag = False
        self.proc = None

    def start(self, bk, items: list[dict], approve: bool, headless: bool, pdf_dir: str = "", pdf_only: bool = False,
              cancel: bool = False, cancel_old: bool = False):
        with self.lock:
            if self.running:
                return
            self.items = [dict(i, status="queued", message="", seconds="") for i in items]
            self.running, self.stop_flag = True, False
        threading.Thread(target=self._loop, args=(bk, approve, headless, pdf_dir, pdf_only, cancel, cancel_old), daemon=True).start()

    def stop(self):
        with self.lock:
            self.stop_flag = True
            p = self.proc
        if p is not None and p.poll() is None:
            try:
                p.terminate()
            except Exception:  # noqa: BLE001
                pass

    def _set(self, it: dict, **kw):
        with self.lock:
            it.update(kw)

    def _loop(self, bk, approve: bool, headless: bool, pdf_dir: str = "", pdf_only: bool = False, cancel: bool = False,
              cancel_old: bool = False):
        try:
            try:
                bk.ensure_bot_deps(lambda *_: None)
            except Exception:  # noqa: BLE001
                pass
            env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1", "COLUMNS": "260",
                   "NO_COLOR": "1", "TERM": "dumb"}
            ansi = getattr(bk, "ANSI", re.compile(r"\x1b\[[0-9;]*[A-Za-z]"))
            for it in list(self.items):
                if self.stop_flag:
                    self._set(it, status="stopped")
                    continue
                self._set(it, status="running")
                cmd = [sys.executable, "-u", str(bk.ROOT / "main.py"), "--flow", "validate", "--po", it["po"]]
                if it.get("plan") and not cancel_old:
                    cmd += ["--plan", it["plan"]]
                if cancel_old:                  # cancel every plan of the order except the last one
                    cmd.append("--cancel-old")
                elif cancel:                    # cancel mode: only Cancel > Cancel Document (no Approve / PDF)
                    cmd.append("--cancel")
                else:
                    if approve:
                        cmd.append("--approve")
                    if pdf_dir:
                        cmd += ["--pdf-dir", pdf_dir, "--invoice", it.get("pdf_name") or it["invoice"]]
                    if pdf_only:
                        cmd.append("--pdf-only")
                if headless:
                    cmd.append("--headless")
                log_path = bk.JOB_LOGS / f"validate_{re.sub(r'[^A-Za-z0-9_.-]', '_', it['invoice'])}.log"
                t0, last_err = time.monotonic(), ""
                try:
                    kw = {"start_new_session": True} if os.name != "nt" else {}
                    proc = subprocess.Popen(cmd, cwd=bk.ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                            stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", **kw)
                    with self.lock:
                        self.proc = proc
                    with open(log_path, "w", encoding="utf-8") as f:
                        f.write("$ " + " ".join(cmd[2:]) + "\n")
                        for raw in proc.stdout:  # type: ignore[union-attr]
                            line = ansi.sub("", raw.rstrip("\r\n"))
                            f.write(line + "\n")
                            f.flush()
                            if " failed:" in line or "ERROR" in line:
                                last_err = line
                    rc = proc.wait()
                except Exception as e:  # noqa: BLE001
                    rc, last_err = 1, f"Could not start the robot: {e}"
                secs = round(time.monotonic() - t0, 1)
                try:
                    lt = log_path.read_text("utf-8", errors="replace")
                    pm = re.findall(r"PLAN_NUMBER=(\d{8,})", lt) or re.findall(r"Plan/Shipment:\s*(\d{8,})", lt)
                    if pm:
                        self._set(it, plan_no=pm[-1])
                    pp = re.findall(r"PLAN_POS=([0-9,]+)", lt)
                    if pp:
                        self._set(it, plan_pos=[x for x in pp[-1].split(",") if x])
                except Exception:  # noqa: BLE001
                    pass
                if self.stop_flag and rc != 0:
                    self._set(it, status="stopped", message="Stopped", seconds=secs)
                elif rc == 3:
                    self._set(it, status="skipped", seconds=secs,
                              message="Skipped - only 1 Packing Plan, nothing to cancel" if cancel_old
                              else "Skipped - no Cancel button on the plan" if cancel
                              else "Skipped - no Validate / Approve button on the plan")
                elif rc == 0 and (cancel or cancel_old):
                    msg = "Cancelled (plan deleted)"
                    if cancel_old:
                        try:
                            lt2 = log_path.read_text("utf-8", errors="replace")
                            cp = re.findall(r"CANCELLED_PLANS=([0-9,]*)", lt2)
                            kp = re.findall(r"KEPT_PLAN=(\d+)", lt2)
                            nc = len([x for x in (cp[-1] if cp else "").split(",") if x])
                            msg = f"Cancelled {nc} old plan(s), kept {kp[-1] if kp else '?'}"
                        except Exception:  # noqa: BLE001
                            pass
                    self._set(it, status="cancelled", seconds=secs, message=msg)
                    _hist_add(it["invoice"], "cancelled", msg, it.get("plan_no", ""), it.get("plan_pos"))
                elif rc == 0:
                    if pdf_only:
                        msg = "PDF saved"
                    else:
                        msg = "Validated + approved" if approve else "Validated"
                        if pdf_dir:
                            msg += " + PDF"
                    self._set(it, status="done", seconds=secs, message=msg)
                    _hist_add(it["invoice"], "done", msg, it.get("plan_no", ""), it.get("plan_pos"))
                else:
                    self._set(it, status="failed", seconds=secs, message=(last_err or "See the log")[-300:])
        finally:
            with self.lock:
                self.running, self.proc = False, None


_VAL_RUNNER: _ValRunner | None = None


_VAL_RUNNER_VERSION = 8   # bump when _ValRunner's methods/signatures change: st.cache_resource would otherwise keep the OLD object


@st.cache_resource
def _val_runner_cached(version: int) -> _ValRunner:
    return _ValRunner()


def _val_runner() -> _ValRunner:
    global _VAL_RUNNER
    _VAL_RUNNER = _val_runner_cached(_VAL_RUNNER_VERSION)
    return _VAL_RUNNER


def _norm(v) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(v or "").lower())


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _read_validate_list(raw: bytes):
    """Buyer packing plan (.xlsx) -> one row per invoice: invoice, all POs, the plan number if the file has one.
    Needs the columns 'Inv No.' and 'PO Number'; 'PACKING PLAN' (the Nexus plan number) is optional."""
    wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    inv: dict[str, dict] = {}
    for ws in wb.worksheets:
        hdr = None
        for n, row in enumerate(ws.iter_rows(values_only=True)):
            if hdr is None:
                if n > 15:
                    break
                names = [_norm(c) for c in row]
                if "invno" in names and "ponumber" in names:
                    hdr = {"inv": names.index("invno"), "po": names.index("ponumber"),
                           "plan": names.index("packingplan") if "packingplan" in names else None}
                continue
            g = lambda i: row[i] if i is not None and i < len(row) else None  # noqa: E731
            no, po = _cell(g(hdr["inv"])), _cell(g(hdr["po"]))
            if not no or not po:
                continue
            d = inv.setdefault(no, {"invoice": no, "pos": [], "plan": ""})
            if po not in d["pos"]:
                d["pos"].append(po)
            plan = _cell(g(hdr["plan"]))
            if not d["plan"] and plan.isdigit() and len(plan) >= 6:
                d["plan"] = plan
        if hdr:
            break
    if not inv:
        return [], "No rows found - the sheet needs the columns 'Inv No.' and 'PO Number'."
    return list(inv.values()), ""


VAL_ICON = {"queued": "⏳ queued", "running": "🟢 running", "done": "✅ done", "failed": "❌ failed", "stopped": "⏹ stopped",
            "skipped": "⏭ skipped", "cancelled": "🗑 cancelled"}


def _render_validate(other_busy: bool = False):
    st.subheader("Validate existing Packing Plans")
    st.caption("For every invoice the robot takes ONE PO, finds its order in Infor Nexus (Applications → Orders → search → "
               "open the order), opens the Packing Plan and clicks **Validate**. Nothing is created or changed except the "
               "validation.")
    if not BACKEND_FILE.exists():
        st.error(f"The Packing Plan project was not found - expected `{BACKEND_FILE}`.")
        return
    main_py = PK_DIR / "main.py"
    if not (PK_DIR / "steps" / "validate_approve.py").exists() or '"validate"' not in (
            main_py.read_text("utf-8", errors="replace") if main_py.exists() else ""):
        st.error("The engine does not have the Validate flow yet. Copy the new `main.py` and `steps/validate_approve.py` "
                 "into `rpa_packing_plan/`, then reboot the app.")
        return
    try:
        bk = _backend()
    except Exception as e:  # noqa: BLE001
        st.error(f"The Packing Plan engine could not start: {e}")
        return
    engine_has_cancel = "--cancel" in main_py.read_text("utf-8", errors="replace")
    vr = _val_runner()
    running = vr.running
    blocked = (bk.runner.state() != "idle") or other_busy
    if not bk.env_status()["credentials"]:
        st.error("Nexus login is missing: set NEXUS_USER_3 / NEXUS_PASS_3 in `.env` or in Secrets.")
    if blocked and not running:
        st.caption("Another robot is running - wait for it to finish (they share the same Nexus account).")

    ups = st.file_uploader("Buyer's packing plan(s) (.xlsx) - select one or several files; the invoices and their POs are read automatically",
                           type=["xlsx", "xlsm"], accept_multiple_files=True, key="pk_v_ups", disabled=running or blocked)
    if ups:
        key = tuple((f.name, f.size) for f in ups)
        if st.session_state.get("pk_v_key") != key:
            files: dict[str, bytes] = {}
            rows_all: list[dict] = []
            warns: list[str] = []
            seen: dict[str, str] = {}
            for f in ups:
                fname = f.name
                if fname in files:                                    # same file name twice -> keep both
                    stem, dot, ext = fname.rpartition(".")
                    n = 2
                    while f"{stem} ({n}).{ext}" in files:
                        n += 1
                    fname = f"{stem} ({n}).{ext}"
                raw_ = f.getvalue()
                rws, err_ = _read_validate_list(raw_)
                if err_:
                    warns.append(f"{f.name}: {err_}")
                    continue
                files[fname] = raw_
                for r_ in rws:
                    if r_["invoice"] in seen:
                        warns.append(f"Invoice {r_['invoice']} is in both '{seen[r_['invoice']]}' and '{fname}' - "
                                     f"only the first one is used.")
                        continue
                    seen[r_["invoice"]] = fname
                    r_["file"] = fname
                    rows_all.append(r_)
            st.session_state.update(pk_v_key=key, pk_v_rows=rows_all, pk_v_warn=warns, pk_v_files=files,
                                    pk_v_err="" if rows_all else "No invoices found in the uploaded file(s).")
            st.session_state.pop("pk_v_pending", None)
            for k in ("pk_v_xl_key", "pk_v_xl", "pk_v_xl_saved", "pk_v_xl_dest"):
                st.session_state.pop(k, None)
    else:
        for k in ("pk_v_key", "pk_v_rows", "pk_v_err", "pk_v_warn", "pk_v_files", "pk_v_xl_key", "pk_v_xl",
                  "pk_v_xl_saved", "pk_v_xl_dest"):
            st.session_state.pop(k, None)

    for w_ in st.session_state.get("pk_v_warn") or []:
        st.warning(w_)

    items: list[dict] = []
    split_on = False
    if st.session_state.get("pk_v_err"):
        st.error(st.session_state["pk_v_err"])
    elif st.session_state.get("pk_v_rows"):
        rows = st.session_state["pk_v_rows"]
        big = [r for r in rows if len(r["pos"]) > SPLIT_PO_LIMIT]
        if big:
            split_on = st.checkbox(
                f"Split run was used: invoices with more than {SPLIT_PO_LIMIT} POs have 2 Packing Plans - validate both "
                f"({len(big)} invoice(s) here)", value=bool(bk.load_settings().get("split_run", False)),
                disabled=running, key="pk_v_split",
                help="The Create tab's 'Split run' makes 2 Packing Plans for an invoice with more than 100 POs "
                     "(SC260530 [1/2] and [2/2]). Each plan holds different POs, so one PO search cannot reach both: "
                     "the robot searches the FIRST PO of the invoice for part 1 and the LAST PO for part 2 (part 2 "
                     "holds the later cartons). Each part is validated, approved and saved as its own PDF "
                     "(<invoice>_1of2.pdf, <invoice>_2of2.pdf). Off: one PO per invoice, as before.")
        entries: list[dict] = []
        for r in rows:
            if split_on and len(r["pos"]) > SPLIT_PO_LIMIT:
                for k, po in ((1, r["pos"][0]), (2, r["pos"][-1])):
                    entries.append(dict(label=f"{r['invoice']} [{k}/2]", base=r["invoice"], pdf=f"{r['invoice']}_{k}of2",
                                        file=r["file"], npo=len(r["pos"]), po=po, plan=""))   # plan: open the one with status New
            else:
                entries.append(dict(label=r["invoice"], base=r["invoice"], pdf=r["invoice"], file=r["file"],
                                    npo=len(r["pos"]), po=r["pos"][0], plan=r["plan"]))
        meta = {e["label"]: e for e in entries}
        n_files = len({r["file"] for r in rows})
        st.success(f"{len(rows)} invoice(s) found in {n_files} file(s)" +
                   (f" - {len(entries)} Packing Plan(s) to validate (split invoices count twice)" if split_on else "") +
                   ". The first PO of each invoice is used - change it in the table if you "
                   "want another one. Leave 'plan' empty to open the first plan with status New.")
        def _ran_txt(inv):
            lr = _last_run(bk, inv)
            return (f"✅ {lr['when']} ({lr['mode']})" + (f" · plan {lr['plan']}" if lr.get("plan") else "")) if lr else ""
        df = pd.DataFrame([{"run": True, "invoice": e["label"], "file": e["file"], "already run": _ran_txt(e["label"]),
                            "POs": e["npo"], "PO to search": e["po"], "plan": e["plan"]} for e in entries])
        ed = st.data_editor(df, hide_index=True, use_container_width=True, key=f"pk_v_ed_{int(split_on)}",
                            disabled=["invoice", "file", "already run", "POs"] if not running else list(df.columns),
                            column_config={"run": st.column_config.CheckboxColumn("run"),
                                           "PO to search": st.column_config.TextColumn("PO to search"),
                                           "plan": st.column_config.TextColumn("plan", help="Nexus plan number (optional)")})
        for _, r in ed.iterrows():
            po = _cell(r["PO to search"])
            if r["run"] and po:
                e = meta.get(_cell(r["invoice"]), {})
                items.append({"invoice": _cell(r["invoice"]), "po": po, "plan": _cell(r["plan"]),
                              "base": e.get("base", _cell(r["invoice"])), "pdf_name": e.get("pdf", _cell(r["invoice"]))})

    do_cancel = st.checkbox("Cancel (delete) these Packing Plans instead of validating", value=False,
                            disabled=running or not engine_has_cancel, key="pk_v_cancel",
                            help="Nexus: Cancel > Cancel Document (option 'Delete this Packing Plan.'). The plan is deleted - "
                                 "use it to remove wrong plans before you create them again.")
    if not engine_has_cancel:
        st.caption("Cancel needs the new `main.py` and `steps/validate_approve.py` in `rpa_packing_plan/`.")
    cancel_ok = False
    do_old = False
    if do_cancel:
        scope = st.radio("Which Packing Plans?",
                         ["Only the plan found (first with status New, or the plan no. in the table)",
                          "All plans of the order, from the top - KEEP the last one (an order with 1 plan is skipped)"],
                         index=0, disabled=running, key="pk_v_cancel_scope")
        do_old = str(scope).startswith("All plans")
        st.error("Cancel DELETES Packing Plans in Nexus (Cancel > Cancel Document > Delete this Packing Plan). "
                 "It cannot be undone. Try one invoice first.")
        cancel_ok = st.checkbox(f"Yes, I'm sure - delete Packing Plan(s) of {len(items)} invoice(s)", value=False,
                                disabled=running, key="pk_v_cancel_ok")
    pdf_only = (not do_cancel) and st.checkbox("Only save PDF (plan is already validated / approved)", value=False,
                                               disabled=running, key="pk_v_pdfonly",
                                               help="Skips Validate and Approve - just Print / PDF > Print This Page > PDF.")
    do_pdf = (not do_cancel) and (pdf_only or st.checkbox("Also save the Packing Plan as PDF", value=False, disabled=running,
                                                          key="pk_v_pdf", help="Nexus: Print / PDF > Print This Page. Saved as <invoice>.pdf"))
    pdf_dir = ""
    if do_pdf:
        pdf_dir = st.text_input("PDF folder", value=str(PK_DIR / "pdf_out"), disabled=running, key="pk_v_pdfdir").strip()
    do_approve = False
    if not pdf_only and not do_cancel:
        do_approve = st.checkbox("Also click Approve after Validate", value=False, disabled=running, key="pk_v_approve",
                                 help="Off: the robot stops after Validate. On: it also clicks Approve - final in Nexus.")
    if do_approve:
        st.warning("Approve is final in Nexus. Try one invoice first.")
    settings = bk.load_settings()
    headless = (not IS_WINDOWS) or bool(settings.get("headless"))
    c1, c2 = st.columns(2)
    label = (f"🗑 Cancel old Packing Plans of {len(items)} invoice(s) (keep the last)" if do_cancel and do_old else
             f"🗑 Cancel {len(items)} Packing Plan(s)" if do_cancel else
             f"▶ Save PDF for {len(items)} invoice(s)" if pdf_only else f"▶ Validate {len(items)} invoice(s)")
    if c1.button(label, type="primary", key="pk_v_start", use_container_width=True,
                 disabled=running or blocked or not items or not bk.env_status()["credentials"] or (do_pdf and not pdf_dir)
                 or (do_cancel and not cancel_ok)):
        job = dict(items=items, approve=do_approve, headless=headless, pdf_dir=pdf_dir if do_pdf else "", pdf_only=pdf_only,
                   cancel=do_cancel, cancel_old=do_cancel and do_old)
        if not do_cancel and any(_last_run(bk, i["invoice"]) for i in items):
            st.session_state["pk_v_pending"] = job          # ask first - see the confirmation box below
        else:
            st.session_state.pop("pk_v_pending", None)
            vr.start(bk, job["items"], job["approve"], job["headless"], job["pdf_dir"], job["pdf_only"], job.get("cancel", False), job.get("cancel_old", False))
            st.rerun()
    if c2.button("■ Stop", key="pk_v_stop", use_container_width=True, disabled=not running):
        vr.stop()
        time.sleep(1)
        st.rerun()

    pend = st.session_state.get("pk_v_pending")
    if pend and running:
        st.session_state.pop("pk_v_pending", None)
    elif pend:
        dups = {i["invoice"]: _last_run(bk, i["invoice"]) for i in pend["items"]}
        dups = {k: v for k, v in dups.items() if v}
        fresh = [i for i in pend["items"] if i["invoice"] not in dups]
        with st.container(border=True):
            st.warning(f"⚠️ {len(dups)} of {len(pend['items'])} invoice(s) already ran. Run them again?")
            st.dataframe(pd.DataFrame([{"invoice": k, "last run": v["when"], "result": v["mode"]} for k, v in dups.items()]),
                         hide_index=True, use_container_width=True)
            b1, b2, b3 = st.columns(3)
            if b1.button(f"▶ Run all {len(pend['items'])} again", key="pk_v_go_all", use_container_width=True,
                         disabled=blocked):
                st.session_state.pop("pk_v_pending", None)
                vr.start(bk, pend["items"], pend["approve"], pend["headless"], pend["pdf_dir"], pend["pdf_only"], pend.get("cancel", False), pend.get("cancel_old", False))
                st.rerun()
            if b2.button(f"⏭ Skip already-run, run {len(fresh)} new", key="pk_v_go_new", use_container_width=True,
                         disabled=blocked or not fresh):
                st.session_state.pop("pk_v_pending", None)
                vr.start(bk, fresh, pend["approve"], pend["headless"], pend["pdf_dir"], pend["pdf_only"], pend.get("cancel", False), pend.get("cancel_old", False))
                st.rerun()
            if b3.button("✖ Cancel", key="pk_v_go_no", use_container_width=True):
                st.session_state.pop("pk_v_pending", None)
                st.rerun()

    with vr.lock:
        view = [dict(i) for i in vr.items]
    if view:
        n_done = sum(i["status"] == "done" for i in view)
        st.progress(sum(i["status"] in ("done", "failed", "stopped", "skipped", "cancelled") for i in view) / len(view),
                    text=f"{n_done} done · {sum(i['status'] == 'cancelled' for i in view)} cancelled · "
                         f"{sum(i['status'] == 'skipped' for i in view)} skipped · "
                         f"{sum(i['status'] == 'failed' for i in view)} failed · {len(view)} total")
        st.dataframe(pd.DataFrame([{"invoice": i["invoice"], "PO": i["po"], "plan": i.get("plan_no") or i["plan"],
                                    "status": VAL_ICON.get(i["status"], i["status"]), "seconds": i["seconds"],
                                    "message": i["message"]} for i in view]),
                     hide_index=True, use_container_width=True)
        _pn: dict[str, set] = {}
        for i in view:
            if i.get("base") and i["base"] != i["invoice"] and i["status"] == "done" and i.get("plan_no"):
                _pn.setdefault(i["base"], set()).add(i["plan_no"])
        _cnt = {i["base"] for i in view if i.get("base") and i["base"] != i["invoice"]}
        for bi in sorted(_cnt):
            if len(_pn.get(bi, set())) == 1 and sum(1 for i in view if i.get("base") == bi and i["status"] == "done") == 2:
                st.warning(f"{bi}: part 1 and part 2 opened the SAME Packing Plan ({next(iter(_pn[bi]))}) - this invoice was "
                           "probably not split in Create (or the split is not by the first / last PO). Untick the split "
                           "box above, or change 'PO to search' for part 2 in the table.")
        pick = st.selectbox("Log of", [i["invoice"] for i in view], key="pk_v_pick")
        lp = bk.JOB_LOGS / f"validate_{re.sub(r'[^A-Za-z0-9_.-]', '_', pick)}.log"
        st.code("\n".join(lp.read_text("utf-8", errors="replace").splitlines()[-60:]) if lp.exists() else "(no log yet)",
                language="text")
    if view and not running and st.session_state.get("pk_v_pdfdir") and Path(st.session_state["pk_v_pdfdir"]).is_dir():
        import zipfile
        done = {_safe(i.get("pdf_name") or i["invoice"]) for i in view if i["status"] == "done"}
        files = [f for f in Path(st.session_state["pk_v_pdfdir"]).glob("*.pdf")
                 if f.stem in done or f.stem == "Packing_Plans_COMBINED"]
        if files:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                for f in files:
                    z.write(f, f.name)
            st.download_button(f"⬇ Download {len(files)} PDF(s) (.zip)", buf.getvalue(), "packing_plans.zip",
                               "application/zip", key="pk_v_zip")
    files_xl: dict = st.session_state.get("pk_v_files") or {}
    rows_xl = st.session_state.get("pk_v_rows") or []
    plans: dict[str, str] = {}
    split_plans: dict[str, list] = {}                      # base invoice -> [(plan no, {POs in that plan}), ...]
    _parts: dict[str, dict] = {}                           # base invoice -> {part label: (plan no, {POs})}
    if files_xl:
        for r_ in rows_xl:
            if split_on and len(r_["pos"]) > SPLIT_PO_LIMIT:
                for k_ in (1, 2):
                    lab_ = f"{r_['invoice']} [{k_}/2]"
                    lr_ = _last_run(bk, lab_)
                    if lr_ and lr_.get("plan") and lr_.get("pos"):
                        _parts.setdefault(r_["invoice"], {})[lab_] = (lr_["plan"], set(lr_["pos"]))
                continue
            lr_ = _last_run(bk, r_["invoice"])
            if lr_ and lr_.get("plan"):
                plans[r_["invoice"]] = lr_["plan"]
    for i in view:
        if i["status"] != "done" or not i.get("plan_no"):
            continue
        if i.get("base") and i["base"] != i["invoice"]:                 # one part of a split invoice
            if i.get("plan_pos"):
                _parts.setdefault(i["base"], {})[i["invoice"]] = (i["plan_no"], set(i["plan_pos"]))   # this run wins
        else:
            plans[i["invoice"]] = i["plan_no"]
    for base_, pd_ in _parts.items():
        split_plans[base_] = [pd_[k] for k in sorted(pd_)]
    if files_xl and (plans or split_plans) and not running:
        ck = (st.session_state.get("pk_v_key"), tuple(sorted(plans.items())),
              str(sorted((b_, sorted((p_, tuple(sorted(st_))) for p_, st_ in v_)) for b_, v_ in split_plans.items())))
        if st.session_state.get("pk_v_xl_key") != ck:
            file_of = {r_["invoice"]: r_["file"] for r_ in rows_xl}
            res = {}
            for fname, raw_ in files_xl.items():                   # each uploaded Excel gets its OWN plan numbers
                fp = {inv: pn for inv, pn in plans.items() if file_of.get(inv) == fname}
                sp = {b_: v_ for b_, v_ in split_plans.items() if file_of.get(b_) == fname}
                if fp or sp:
                    res[fname] = _xlsx_write_plans(raw_, fp, sp)
            st.session_state.update(pk_v_xl_key=ck, pk_v_xl=res)
        res = st.session_state.get("pk_v_xl") or {}
        if res:
            st.subheader("Packing Plan numbers → Excel")
            pdf_dir_ = (st.session_state.get("pk_v_pdfdir") or "").strip()
            if pdf_dir_ and st.session_state.get("pk_v_xl_saved") != ck:       # also keep a copy next to the PDFs
                try:
                    Path(pdf_dir_).mkdir(parents=True, exist_ok=True)
                    dests = []
                    for fname, (xb, _rep, xe) in res.items():
                        if not xe:
                            dest = Path(pdf_dir_) / fname
                            dest.write_bytes(xb)
                            dests.append(str(dest))
                    st.session_state["pk_v_xl_saved"] = ck
                    st.session_state["pk_v_xl_dest"] = dests
                except Exception:  # noqa: BLE001
                    pass
            if st.session_state.get("pk_v_xl_saved") == ck and st.session_state.get("pk_v_xl_dest"):
                st.caption("Copies saved with the PDFs: " + ", ".join(f"`{d}`" for d in st.session_state["pk_v_xl_dest"]))
            for n_, (fname, (xl_bytes, xl_rep, xl_err)) in enumerate(res.items()):
                if len(files_xl) > 1:
                    st.markdown(f"**{fname}**")
                if xl_err:
                    st.error(xl_err)
                    continue
                st.dataframe(pd.DataFrame(xl_rep), hide_index=True, use_container_width=True)
                st.download_button(f"⬇ Download {fname} with the Packing Plan numbers", xl_bytes, fname,
                                   "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                   key=f"pk_v_xl_dl_{n_}",
                                   help="Same file as you uploaded - only the PACKING PLAN column is filled for the invoices that ran OK.")
    if running:
        time.sleep(1.5)
        st.rerun()


def render_packing_plan(other_busy: bool = False):
    st.title("📋 Nexus Packing Plan Robot")
    t_create, t_val = st.tabs(["📋 Create packing plans", "✅ Validate / PDF"])
    val_running = _val_runner().running
    with t_create:
        st.caption("Upload the buyer's packing plan → cartons are split and sizes become TAC codes → the robot creates the "
                   "Packing Plan of each invoice in Infor Nexus: every carton is packed, then Preview - and, if you tick "
                   "the option, the plan is Validated and Approved.")
        _render_create(other_busy or val_running)
    with t_val:
        _render_validate(other_busy)
