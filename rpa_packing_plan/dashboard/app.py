"""RPA Packing Plan - control dashboard (Flask, standalone).

Run:  python dashboard/app.py        (opens http://127.0.0.1:5055)

The queue / runner / Excel logic lives in backend.py (shared with the Streamlit page).
Wraps main.py: every Excel row becomes one job, jobs run one at a time in a
background worker, each as `python main.py --po .. --pkg .. [--nw ..] [--gw ..] [--plan ..]`.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from flask import Flask, jsonify, render_template, request, send_file  # noqa: E402

from backend import *  # noqa: E402,F401,F403  (queue, runner, helpers - see backend.__all__)
import backend as _b  # noqa: E402

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024


@app.post("/api/speed")
def api_speed():
    return jsonify(speed_test())


@app.get("/api/health")
def api_health():
    return jsonify(health())


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/state")
def api_state():
    jobs = q("SELECT * FROM jobs ORDER BY id")
    counts = {k: 0 for k in ("queued", "running", "done", "failed", "stopped", "invalid")}
    for j in jobs:
        counts[j["status"]] = counts.get(j["status"], 0) + 1
    with runner.lock:
        cur = runner.cur_id
        prog = dict(runner.progress)
    return jsonify(
        runner=runner.state(), current=cur, progress=prog, counts=counts,
        jobs=[job_view(j) for j in jobs[-400:]], settings=load_settings(), env=env_status(),
        now=now(), phases=PHASES, timing=timing_summary(), po_limit=PO_LIMIT,
    )


@app.get("/api/timing.csv")
def api_timing_csv():
    """One row per job: PO count, group and the seconds of every phase (open in Excel to compare)."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["job", "invoice", "carton", "po_count", "group", "status"] + [k for k, _ in PHASES])
    for j in q("SELECT * FROM jobs WHERE timings IS NOT NULL AND timings != '' ORDER BY id"):
        t = load_timings(j["timings"])
        w.writerow([j["id"], j.get("invoice") or "", j.get("carton") or "", po_count(j["po"]),
                    "<=%d PO" % PO_LIMIT if po_group(j["po"]) == "le4" else ">%d PO" % PO_LIMIT, j["status"]]
                   + [t.get(k, "") for k, _ in PHASES])
    return send_file(io.BytesIO(buf.getvalue().encode("utf-8-sig")), as_attachment=True,
                     download_name="timing_by_po_count.csv", mimetype="text/csv")


@app.get("/api/template")
def api_template():
    return send_file(io.BytesIO(build_template()), as_attachment=True, download_name="packing_plan_template.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.post("/api/upload")
def api_upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="Choose an Excel file first"), 400
    if not f.filename.lower().endswith((".xlsx", ".xlsm")):
        return jsonify(error="Only .xlsx files are supported (use the template)"), 400
    raw = f.read()
    rows, err = parse_excel(raw)
    if err:
        return jsonify(error=err), 400
    batch = datetime.now().strftime("%Y%m%d_%H%M%S")
    (UPLOADS / f"{batch}_{Path(f.filename).name}").write_bytes(raw)
    res = insert_jobs(rows, batch, Path(f.filename).name)
    return jsonify(ok=True, rows=len(rows), **res)


TRANSFORMS: dict[str, dict] = {}


@app.post("/api/transform")
def api_transform():
    """Raw packing plan -> cartons preview (nothing is queued yet)."""
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="Choose the packing plan .xlsx first"), 400
    if not f.filename.lower().endswith((".xlsx", ".xlsm")):
        return jsonify(error="Only .xlsx files are supported"), 400
    raw = f.read()
    (UPLOADS / f"{datetime.now():%Y%m%d_%H%M%S}_raw_{Path(f.filename).name}").write_bytes(raw)
    res = tf.parse_packing_plan(raw)
    if str(res.get("error", "")).startswith("No header row found"):
        # AI Powered Automation: a layout the fixed header names do not know -> let the AI find the columns
        ready, why = ai.status()
        if ready:
            try:
                m = ai.map_columns(raw)
                r2 = tf.parse_packing_plan(raw, m) if m else {"error": "AI could not find the columns"}
                if not r2.get("error"):
                    r2["warnings"] = [f"AI found the columns in sheet '{m['sheet']}', header row {m['header_row']} "
                                      "- check the preview before you queue"] + r2.get("warnings", [])
                    res = r2
            except Exception as e:  # noqa: BLE001
                res["error"] += f" (AI column search failed: {e})"
        else:
            res["error"] += f" Tip: {why[0].lower() + why[1:]} so AI can read other layouts."
    if res.get("error"):
        return jsonify(error=res["error"]), 400
    token = uuid.uuid4().hex[:12]
    res.update(token=token, filename=Path(f.filename).name)
    TRANSFORMS[token] = res
    while len(TRANSFORMS) > 20:
        TRANSFORMS.pop(next(iter(TRANSFORMS)))
    return jsonify(res)


@app.get("/api/transform/<token>/xlsx")
def api_transform_xlsx(token: str):
    res = TRANSFORMS.get(token)
    if not res:
        return jsonify(error="Preview expired - upload the packing plan again"), 404
    name = Path(res["filename"]).stem + "_bot_template.xlsx"
    return send_file(io.BytesIO(build_template(tf.to_bot_rows(res))), as_attachment=True, download_name=name,
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.post("/api/transform/<token>/queue")
def api_transform_queue(token: str):
    res = TRANSFORMS.get(token)
    if not res:
        return jsonify(error="Preview expired - upload the packing plan again"), 404
    rows = tf.to_bot_rows(res, only_ok=True)
    if not rows:
        return jsonify(error="No invoice is ready - fix the errors in the packing plan first"), 400
    out = insert_jobs(rows, datetime.now().strftime("%Y%m%d_%H%M%S"), res["filename"])
    return jsonify(ok=True, skipped=res["totals"]["invoices_problem"], **out)


@app.post("/api/jobs")
def api_add_job():
    d = request.get_json(silent=True) or {}
    row = {k: clean_cell(d.get(k)) for k in ("po", "pkg", "nw", "gw")}
    row["row_no"] = None
    err = validate(row["po"], row["pkg"], row["nw"], row["gw"], "")
    if err:
        return jsonify(error=err), 400
    res = insert_jobs([row], datetime.now().strftime("%Y%m%d_%H%M%S"), "manual")
    if res["invalid"]:
        return jsonify(error="Duplicate - this PO is already in the queue"), 400
    return jsonify(ok=True)


@app.post("/api/jobs/<int:jid>/retry")
def api_retry(jid: int):
    j = q("SELECT status FROM jobs WHERE id=?", (jid,))
    if not j or j[0]["status"] not in ("failed", "stopped", "done"):
        return jsonify(error="Only finished jobs can be re-queued"), 400
    x("UPDATE jobs SET status='queued', message='', finished=NULL WHERE id=?", (jid,))
    return jsonify(ok=True)


@app.delete("/api/jobs/<int:jid>")
def api_delete(jid: int):
    j = q("SELECT status FROM jobs WHERE id=?", (jid,))
    if j and j[0]["status"] == "running":
        return jsonify(error="Stop the running job first"), 400
    x("DELETE FROM jobs WHERE id=?", (jid,))
    (JOB_LOGS / f"job_{jid}.log").unlink(missing_ok=True)
    return jsonify(ok=True)


@app.post("/api/jobs/clear")
def api_clear():
    which = (request.get_json(silent=True) or {}).get("which", "finished")
    sets = {"finished": ("done",), "problems": ("failed", "stopped", "invalid"), "queued": ("queued",),
            "all": ("done", "failed", "stopped", "invalid", "queued")}
    st = sets.get(which)
    if not st:
        return jsonify(error="Unknown filter"), 400
    ids = [r["id"] for r in q(f"SELECT id FROM jobs WHERE status IN ({','.join('?' * len(st))})", st)]
    for i in ids:
        x("DELETE FROM jobs WHERE id=?", (i,))
        (JOB_LOGS / f"job_{i}.log").unlink(missing_ok=True)
    return jsonify(ok=True, removed=len(ids))


@app.post("/api/jobs/skip-invoice")
def api_skip_invoice():
    """Remove ALL not-yet-successful cartons of one invoice (queued / invalid / failed / stopped).
    A running job and already-done jobs are never touched."""
    inv = ((request.get_json(silent=True) or {}).get("invoice") or "").strip()
    if not inv:
        return jsonify(error="No invoice given"), 400
    ids = [r["id"] for r in q("SELECT id FROM jobs WHERE invoice=? AND status IN ('queued','invalid','failed','stopped')", (inv,))]
    for i in ids:
        x("DELETE FROM jobs WHERE id=?", (i,))
        (JOB_LOGS / f"job_{i}.log").unlink(missing_ok=True)
    return jsonify(ok=True, removed=len(ids))


@app.post("/api/jobs/retry-failed")
def api_retry_failed():
    x("UPDATE jobs SET status='queued', message='', finished=NULL WHERE status IN ('failed','stopped')")
    return jsonify(ok=True)


@app.get("/api/jobs/<int:jid>/log")
def api_log(jid: int):
    p = JOB_LOGS / f"job_{jid}.log"
    off = request.args.get("offset", 0, type=int)
    if not p.exists():
        return jsonify(lines=[], offset=0)
    lines = p.read_text("utf-8", errors="replace").splitlines()
    return jsonify(lines=lines[off:], offset=len(lines))


AI_CACHE: dict = {}


@app.post("/api/jobs/<int:jid>/ai")
def api_job_ai(jid: int):
    """AI Powered Automation: explain why a job failed (log tail + error screenshot -> plain-language answer)."""
    rows = q("SELECT * FROM jobs WHERE id=?", (jid,))
    if not rows:
        return jsonify(error="Job not found"), 404
    j = rows[0]
    if j["status"] not in ("failed", "stopped"):
        return jsonify(error="AI explains failed or stopped jobs only"), 400
    ready, why = ai.status()
    if not ready:
        return jsonify(error=why), 400
    key = (jid, j["finished"])
    if key not in AI_CACHE:
        lp = JOB_LOGS / f"job_{jid}.log"
        log = lp.read_text("utf-8", errors="replace") if lp.exists() else (j["message"] or "")
        shot = None
        if j["shot"]:
            p = Path(j["shot"])
            p = (p if p.is_absolute() else ROOT / p).resolve()
            if p.is_file() and (ROOT / "screenshots").resolve() in p.parents:
                shot = p
        try:
            AI_CACHE[key] = ai.explain_failure(log, shot, os.getenv("AI_LANG", "en"))
        except Exception as e:  # noqa: BLE001
            return jsonify(error=f"AI request failed: {e}"), 502
    return jsonify(text=AI_CACHE[key])


@app.get("/api/jobs/<int:jid>/shot")
def api_shot(jid: int):
    j = q("SELECT shot FROM jobs WHERE id=?", (jid,))
    shots = (ROOT / "screenshots").resolve()
    if j and j[0]["shot"]:
        p = Path(j[0]["shot"])
        p = p if p.is_absolute() else ROOT / p
        p = p.resolve()
        if p.is_file() and shots in p.parents:
            return send_file(p, mimetype="image/png")
    return jsonify(error="No screenshot"), 404


@app.post("/api/run/<action>")
def api_run(action: str):
    if action == "start":
        if not q("SELECT 1 FROM jobs WHERE status='queued' LIMIT 1"):
            return jsonify(error="Nothing in the queue - upload an Excel file first"), 400
        env = env_status()
        if not (env["credentials"] or RPA_CMD_OVERRIDE):
            return jsonify(error="NEXUS_USERNAME / NEXUS_PASSWORD missing in .env"), 400
        warn = ""
        if load_settings().get("speed_check", True) and not RPA_CMD_OVERRIDE:
            sp = speed_test()  # 3-10 s
            if sp["state"] == "bad":
                return jsonify(error=f"Internet is too slow or offline ({sp['message']}). Fix the connection, or turn off "
                                     "'Check internet speed' in Run options.", speed=sp), 400
            warn = sp["message"] if sp["state"] == "warn" else ""
        runner.start()
        return jsonify(ok=True, warning=warn)
    elif action == "pause":
        runner.pause()
    elif action == "stop":
        runner.stop()
    else:
        return jsonify(error="Unknown action"), 404
    return jsonify(ok=True)


@app.post("/api/settings")
def api_settings():
    return jsonify(save_settings({**load_settings(), **(request.get_json(silent=True) or {})}))


if __name__ == "__main__":
    url = f"http://{HOST}:{PORT}"
    print(f"Python: {sys.executable}")
    ensure_bot_deps()
    print(f"RPA dashboard running at {url}  (Ctrl+C to quit)")
    if os.getenv("DASH_NO_BROWSER") != "1":
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host=HOST, port=PORT, debug=False, threaded=True)
