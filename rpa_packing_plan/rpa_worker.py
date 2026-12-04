"""Persistent invoice worker - ONE browser, ONE login, many invoices.

The dashboard starts this once per batch (instead of one main.py per invoice) and then sends it one
invoice at a time on stdin:   {"cartons_file": "...job_804.json", "id": 804}
For every invoice the bot runs   Step 2 > Step 3 > Step 4 > Step 5 (Preview)   and then goes straight back to
Step 2 for the next invoice - no browser restart, no login (unless the session was lost).
After each invoice it prints   @@JOB_DONE {"ok": true/false, "error": "..."}   so the dashboard knows.
When the dashboard closes stdin the worker saves the session and closes the browser.

Crash protection:
  * Bad gateway (502/503/504): the bot refreshes the page until it loads (core/gateway.py).
  * Progress: each finished carton is remembered (core/progress.py). If carton 4 of 7 fails, the retry reopens
    the SAME Packing Plan and continues with carton 4 - it does not start again from carton 1, and it skips
    the slow Step 2 / Step 3.
  * If resuming does not work, it falls back to the old behaviour (full restart with all cartons).

Split on failure (new, optional - switch in the dashboard, or --split-on-fail):
  * Every invoice is run normally first (ONE loop, ONE Packing Plan). If it succeeds, it is kept as is.
  * If it FAILS and the invoice has MORE than SPLIT_ABOVE_POS (100) unique POs, it is run again as exactly
    2 loops (2 Packing Plans). A carton is never split and a PO is never split: cartons that share a PO
    always stay in the same loop.
  * The dashboard sends the switch per job:  {"cartons_file": "...", "id": 804, "split_on_fail": true}
  * The dashboard still sees ONE @@JOB_DONE per invoice.

Run by hand (type/paste one JSON line per invoice):  py rpa_worker.py
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from core import progress
from core.browser import open_page
from core.config import Settings
from core.gateway import refresh_if_gateway_error
from core.logger import get_logger
from steps.invoice_packing import InvoicePackingStep, PreviewStep
from steps.login import LoginStep
from steps.navigate import NavigateToPackingPlanStep
from steps.order_search import OrderSelectionStep

# Resume = reopen the saved Packing Plan URL and continue with the next carton. OFF for now: on your Nexus the
# URL opens 'Packing Plan - Preview' (read-only, no Order Selection link). Turn on only after the bot knows how
# to get back from Preview into editing.
RESUME_ENABLED = False
RESUME_MAX_AGE_S = 12 * 3600   # a saved plan older than this is not resumed
RESUME_MAX_TRIES = 2           # resume attempts on the same plan before falling back to a full restart

SPLIT_ABOVE_POS = 100          # an invoice with MORE unique POs than this may be re-run as 2 loops


def _emit(ok: bool, error: str = "") -> None:
    sys.stdout.write("@@JOB_DONE " + json.dumps({"ok": ok, "error": error.splitlines()[0][:400] if error else ""}) + "\n")
    sys.stdout.flush()


def _settle(page):
    """Keep ONE open tab (the newest one the bot used) and close the rest."""
    ctx = page.context
    pages = [p for p in ctx.pages if not p.is_closed()]
    if not pages:
        return ctx.new_page()
    keep = page if (page in pages) else pages[-1]
    for p in pages:
        if p is not keep:
            try:
                p.close()
            except Exception:
                pass
    keep.bring_to_front()
    return keep


def _screenshot(page, cfg, log) -> None:
    try:
        path = (cfg.shots_dir / f"error_{datetime.now():%Y%m%d_%H%M%S}.png").resolve()
        page.screenshot(path=str(path), full_page=True)
        log.info(f"Screenshot saved: {path}")
    except Exception:
        log.error("Could not take a screenshot (the browser window was closed?)")


def _open(page, url: str, log) -> None:
    """goto that survives ERR_ABORTED, then refreshes if Nexus shows Bad gateway."""
    for _ in range(3):
        try:
            page.goto(url, wait_until="domcontentloaded")
            break
        except Exception as e:  # noqa: BLE001
            if "ERR_ABORTED" not in str(e) and "interrupted" not in str(e).lower():
                raise
            page.wait_for_timeout(2000)
    refresh_if_gateway_error(page, log)


def _note_plan(page, ctx: dict) -> None:
    """Remember the Packing Plan page (its URL has ?key=...) so a retry can reopen the same plan."""
    try:
        url = page.url
    except Exception:
        return
    if "PackingPlanManifest" in url and "key=" in url and url != ctx.get("plan_url"):
        ctx["plan_url"] = url
        progress.update(plan_url=url)


def _flow(page, cfg, log, ctx: dict, relogin: bool, resume: bool = False):
    """One invoice (or one loop of it): (Step 1 only when needed) > Step 2 > Step 3 > Step 4 > Preview.
    resume=True: reopen the saved Packing Plan and only do the remaining cartons + Preview."""
    def run(step):
        log.info(f"[bold]>> {step.name}[/bold]")
        refresh_if_gateway_error(page, log)          # Bad gateway before the step? refresh, else skipped
        result = step.run()
        cur = result or getattr(step, "page", None) or page
        refresh_if_gateway_error(cur, log)           # Bad gateway after the step? refresh, else skipped
        _note_plan(cur, ctx)
        return result

    if resume:
        log.info(f"[bold]>> Resume - reopen the same Packing Plan ({ctx.get('remaining', '?')} carton(s) left)[/bold]")
        _open(page, ctx["plan_url"], log)
        if ctx.get("remaining", 1) > 0:
            pack = InvoicePackingStep(page, cfg, log)
            pack.skip_preview = True
            pack.resume = True                                  # start from Order Selection of the next carton
            pack.done_pos = tuple(ctx.get("done_pos", ()))      # POs of cartons already packed
            pack.done_count = ctx.get("done_count", 0)          # for the "Carton 4/7" log numbers
            new = run(pack)
            page = new or pack.page or page
        new = run(PreviewStep(page, cfg, log))
        return new or page

    login = LoginStep(page, cfg, log)
    log.info(f"[bold]>> {login.name}[/bold]")
    if not relogin:  # coming back from the previous invoice: is the Nexus top menu still there?
        for _ in range(12):
            if login._app_menu_visible():
                break
            page.wait_for_timeout(250)
        else:
            relogin = True
    if relogin:
        login.run()
    else:
        log.info("[green]Still logged in - login skipped, back to Step 2[/green]")

    new = run(NavigateToPackingPlanStep(page, cfg, log))
    page = new or page
    run(OrderSelectionStep(page, cfg, log))
    pack = InvoicePackingStep(page, cfg, log)
    pack.skip_preview = True                      # Preview is its own step below
    new = run(pack)
    page = new or pack.page or page
    new = run(PreviewStep(page, cfg, log))        # Preview first ... then loop to the next invoice
    return new or page


def _progress_paths(cfg, cartons_file: str):
    d = Path(cfg.logs_dir) / "progress"
    d.mkdir(parents=True, exist_ok=True)
    stem = Path(cartons_file).stem
    return d / f"{stem}.progress.json", d / f"{stem}.remaining.json"


def _carton_pos(carton: dict) -> set:
    return {p for p in carton.get("pos", []) if p}


def _count_pos(cartons: list) -> int:
    return len({p for c in cartons for p in _carton_pos(c)})


def _split_two(cartons: list) -> list[list]:
    """Split cartons into EXACTLY 2 loops, as even as possible (by unique POs).
    A carton is never cut, and cartons that share a PO (directly or through a chain) are glued into one
    block that always stays in one loop. Blocks keep their original order.
    Returns [] when it cannot be split (everything is glued into a single block)."""
    parent = list(range(len(cartons)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    owner = {}   # PO -> first carton index that has it
    for i, c in enumerate(cartons):
        for p in _carton_pos(c):
            if p in owner:
                parent[find(i)] = find(owner[p])   # same PO -> same block
            else:
                owner[p] = i

    groups = {}
    for i in range(len(cartons)):
        groups.setdefault(find(i), []).append(i)
    blocks = sorted(groups.values(), key=lambda b: b[0])
    if len(blocks) < 2:
        return []

    sizes = [len({p for i in b for p in _carton_pos(cartons[i])}) for b in blocks]   # blocks share no PO
    total, run, best = sum(sizes), 0, None
    for k in range(1, len(blocks)):          # try every cut between two blocks, keep the most even one
        run += sizes[k - 1]
        diff = abs(total - 2 * run)
        if best is None or diff < best[0]:
            best = (diff, k)
    k = best[1]
    first = sorted(i for b in blocks[:k] for i in b)
    second = sorted(i for b in blocks[k:] for i in b)
    return [[cartons[i] for i in first], [cartons[i] for i in second]]


def _run_part(page, base_cfg: Settings, log, cartons_file: str, first: bool):
    """Runs one invoice (or one loop of it) with retries. Returns (ok, error_message, page)."""
    try:
        cartons = json.loads(open(cartons_file, encoding="utf-8").read())
        pos = ",".join(p for c in cartons for p in c.get("pos", []) if p)
    except Exception as e:  # noqa: BLE001
        log.error(f"Attempt 1 failed: carton file {cartons_file} could not be read ({e})")
        return False, f"carton file could not be read ({e})", page

    full_cfg = dataclasses.replace(base_cfg, cartons_file=cartons_file, po_number=pos, only_pos="")
    prog_path, rem_path = _progress_paths(base_cfg, cartons_file)
    os.environ[progress.ENV] = str(prog_path)

    # A previous run of this same invoice crashed part-way? Continue it instead of starting over.
    st = progress.load(prog_path)
    can_resume = RESUME_ENABLED and bool(
        st.get("hook") and st.get("plan_url") and st.get("done")
        and time.time() - float(st.get("saved_at", 0)) < RESUME_MAX_AGE_S
    )
    if can_resume:
        log.info(f"[bold yellow]Found saved progress: {len(st['done'])}/{len(cartons)} carton(s) already done - "
                 f"continuing the same Packing Plan[/bold yellow]")
    else:
        progress.reset(prog_path)
    ctx = {"plan_url": st.get("plan_url", "") if can_resume else "", "remaining": len(cartons)}
    resume = can_resume
    resume_tries = 0

    attempts = max(3, base_cfg.retries) if RESUME_ENABLED else max(1, base_cfg.retries)
    last = ""
    for n in range(1, attempts + 1):
        try:
            if resume:
                resume_tries += 1
                left = progress.remaining(cartons, prog_path)
                ctx["remaining"] = len(left)
                done_c = [c for c in cartons if c not in left]
                ctx["done_count"] = len(done_c)
                ctx["done_pos"] = sorted({p for c in done_c for p in c.get("pos", []) if p})
                rem_path.write_text(json.dumps(left, ensure_ascii=False), encoding="utf-8")
                left_pos = ",".join(p for c in left for p in c.get("pos", []) if p)
                cfg = dataclasses.replace(base_cfg, cartons_file=str(rem_path), po_number=left_pos, only_pos="")
                page = _flow(page, cfg, log, ctx, relogin=False, resume=True)
            else:
                page = _flow(page, full_cfg, log, ctx, relogin=(first or n > 1))
            log.info("[bold green]All steps completed[/bold green]")
            progress.clear(prog_path)
            progress.clear(rem_path)
            return True, "", _settle(page)
        except Exception as e:  # noqa: BLE001
            last = str(e)
            log.error(f"Attempt {n} failed: {last}")
            _screenshot(page, base_cfg, log)
            if "Login failed" in last:  # never re-try a login Nexus rejected / challenged (could lock the account)
                return False, last, page
            try:
                page = _settle(page)
            except Exception:
                return False, last, page
            try:
                refresh_if_gateway_error(page, log)
            except Exception as ge:  # noqa: BLE001
                last = f"{last} | {ge}"

            if n == attempts:   # last attempt: nothing more to decide
                break

            # Decide how the next attempt runs.
            st = progress.load(prog_path)
            _note_plan(page, ctx)
            done_n = len(st.get("done", []))
            if RESUME_ENABLED and st.get("hook") and ctx.get("plan_url") and done_n and resume_tries < RESUME_MAX_TRIES + (1 if resume else 0):
                resume = True
                log.info(f"[bold yellow]{done_n}/{len(cartons)} carton(s) done - next attempt continues the same "
                         f"Packing Plan from the next carton[/bold yellow]")
            else:
                if resume:
                    log.warning("Resume did not work - falling back to a full restart with all cartons")
                resume = False
                ctx["plan_url"] = ""
                progress.reset(prog_path)

    done_n = len(progress.load(prog_path).get("done", []))
    summary = f"[{done_n}/{len(cartons)} cartons done] " if done_n else ""
    return False, summary + last, page


def run_job(page, base_cfg: Settings, log, cartons_file: str, first: bool, split_on_fail: bool = False):
    """One invoice. Runs it normally first. If that fails, split_on_fail is on and the invoice has more than
    SPLIT_ABOVE_POS unique POs, it is run again as exactly 2 loops. Returns (ok, error_message, page)."""
    try:
        cartons = json.loads(open(cartons_file, encoding="utf-8").read())
    except Exception as e:  # noqa: BLE001
        log.error(f"Attempt 1 failed: carton file {cartons_file} could not be read ({e})")
        return False, f"carton file could not be read ({e})", page

    ok, err, page = _run_part(page, base_cfg, log, cartons_file, first)
    if ok or not split_on_fail:
        return ok, err, page
    if "Login failed" in err:   # never retry a rejected login
        return ok, err, page

    total_pos = _count_pos(cartons)
    if total_pos <= SPLIT_ABOVE_POS:
        log.info(f"Failed, but only {total_pos} POs (split needs more than {SPLIT_ABOVE_POS}) - no split re-run")
        return ok, err, page

    halves = _split_two(cartons)
    if not halves:
        log.warning(f"{total_pos} POs but the cartons share POs and cannot be split - no split re-run")
        return ok, err, page

    log.info(f"[bold yellow]Failed without split ({total_pos} POs > {SPLIT_ABOVE_POS}) - "
             f"re-running as 2 loops ({_count_pos(halves[0])} + {_count_pos(halves[1])} POs)[/bold yellow]")
    src = Path(cartons_file)
    part_files = []
    try:
        for i, half in enumerate(halves, 1):
            pf = src.with_name(f"{src.stem}_part{i}{src.suffix}")
            pf.write_text(json.dumps(half, ensure_ascii=False), encoding="utf-8")
            part_files.append(pf)

        for i, (pf, half) in enumerate(zip(part_files, halves), 1):
            log.info(f"[bold cyan]>> Split loop {i}/2 ({_count_pos(half)} POs, {len(half)} carton(s))[/bold cyan]")
            ok2, err2, page = _run_part(page, base_cfg, log, str(pf), True)   # True = fresh login after the failure
            if not ok2:   # do not start loop 2 after a failed loop 1
                return False, f"[split loop {i}/2] {err2}", page
        return True, "", page
    finally:
        for pf in part_files:
            pf.unlink(missing_ok=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--fresh", action="store_true", help="forget the saved session first")
    ap.add_argument("--split-on-fail", action="store_true",
                    help="if an invoice with > SPLIT_ABOVE_POS POs fails, re-run it as 2 loops "
                         "(a job can override this with \"split_on_fail\" in its JSON line)")
    args = ap.parse_args()

    cfg = Settings.load()
    if args.headless:
        cfg = dataclasses.replace(cfg, headless=True)
    if args.fresh and cfg.session_file.exists():
        cfg.session_file.unlink()
    log = get_logger(cfg.logs_dir)
    log.info("[bold cyan]RPA invoice worker[/bold cyan] started - one browser for all invoices")

    first = True
    with open_page(cfg) as page:
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                job = json.loads(raw)
                cartons_file = job["cartons_file"]
                split_on_fail = bool(job.get("split_on_fail", args.split_on_fail))
            except Exception:
                _emit(False, f"bad command: {raw[:80]}")
                continue
            ok, err, page = run_job(page, cfg, log, cartons_file, first, split_on_fail)
            first = False
            try:
                page.context.storage_state(path=str(cfg.session_file))  # keep the session for the next batch
            except Exception:
                pass
            _emit(ok, err)
            try:
                if not page.context.browser.is_connected():
                    return 1
            except Exception:
                return 1
    log.info("Worker finished - browser closed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
