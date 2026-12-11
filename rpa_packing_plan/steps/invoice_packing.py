"""Invoice flow, last step: pack every carton of the invoice, then click Preview once.

Crash protection:
  * after each carton is packed it is saved with mark_carton_done() (core/progress.py)
  * Bad gateway pages are refreshed (core/gateway.py)
  * resume=True (set by rpa_worker.py): the Packing Plan was reopened after a crash; the carton file then holds
    only the cartons that are NOT done yet, so the step first does Order Selection for the first of them and
    then continues the normal loop.
"""
import json
import os
import re
import time
from pathlib import Path

from core.gateway import refresh_if_gateway_error
from core.progress import mark_carton_done
from steps.item_packing import SLOW_FACTOR, SLOW_MAX, ItemPackingStep
from steps.order_search import ORDER_SELECTION_PAGE, OrderSelectionStep


# 1 = old behaviour: ALWAYS go back to Order Selection between cartons (even when the next carton's PO is already
# on the page). Default 0: a carton whose POs are all already selected (a PO split over 2+ cartons) goes straight
# from UPDATE to the next carton's tick, on the same Item Packing page.
ALWAYS_ORDER_SELECTION = os.getenv("ALWAYS_ORDER_SELECTION", "0").strip() == "1"

# Retries of the between-carton moves (Order Selection link, waiting for the Item Packing page). Both can be repeated
# safely. 0 = no retry. (Retries of the carton itself: CARTON_RETRIES in item_packing.py.)
try:
    TRANSITION_RETRIES = max(0, int(os.getenv("TRANSITION_RETRIES", "2").strip() or 2))
except ValueError:
    TRANSITION_RETRIES = 2

# only exist on the Item Packing page (its 'Bulk Pack' / 'Free Pack' tabs) - same markers PreviewStep uses
ITEM_PACKING_MARKERS = [":text-is('Bulk Pack')", ":text-is('Free Pack')"]
LOADING_MASK = [":text-matches('^ *Loading Item Pack', 'i')"]


def _lines_of(raw) -> dict:
    """{po: {line, ...}} from a carton's "lines" ({po: [..]} or 'PO:10+20;PO2:30'); same rules as ItemPackingStep._po_lines."""
    if not raw:
        return {}
    if isinstance(raw, str):
        tmp = {}
        for part in re.split(r"[;\s]+", raw.strip()):
            if ":" in part:
                po, ls = part.split(":", 1)
                tmp[po.strip()] = re.split(r"[+,|]+", ls)
        raw = tmp
    out = {}
    for po, ls in dict(raw).items():
        nl = {ItemPackingStep._norm_line(x) for x in ([ls] if isinstance(ls, (str, int)) else ls)}
        nl.discard("")
        if str(po).strip() and nl:
            out[str(po).strip()] = nl
    return out


def group_cartons(cartons: list) -> list:
    """Cartons that share a PO (1 PO split over 2+ cartons) are put NEXT TO EACH OTHER, so the loop packs them
    together on the same Item Packing page (no Order Selection between them). Pure function, stable:
    groups keep the order of their first carton, cartons inside a group keep the file order, and carton 1 stays
    carton 1 (the POs selected before this step belong to it). Cartons without any PO-link stay as they are."""
    n = len(cartons)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    seen: dict[str, int] = {}
    for i, c in enumerate(cartons):
        for p in {p for p in c["pos"] if p}:
            if p in seen:
                parent[find(i)] = find(seen[p])
            else:
                seen[p] = i
    groups: dict[int, list] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    order = [i for g in sorted(groups.values(), key=lambda g: g[0]) for i in g]
    return [cartons[i] for i in order]


def check_split_pos(cartons, done_pos=()) -> None:
    """A PO that is in 2+ cartons (or in an already packed carton AND a remaining one) MUST have its PO lines in the
    carton file, and a line may belong to one carton only. Otherwise the base class would tick every row of the PO.
    Pure function (no browser): rpa_worker.py calls it BEFORE login / Order Selection, so a bad carton file fails at once."""
    count = {}
    for c in cartons:
        for p in {p for p in c["pos"] if p}:
            count[p] = count.get(p, 0) + 1
    split = {p for p, k in count.items() if k > 1} | (set(done_pos) & set(count))
    if not split:
        return
    missing: dict[str, list] = {}          # po -> carton numbers without lines
    overlap: list[str] = []
    used: dict[str, dict] = {}
    for i, c in enumerate(cartons, 1):
        no = c.get("no", i)
        have = _lines_of(c.get("lines"))
        for p in sorted({p for p in c["pos"] if p} & split):
            if not have.get(p):
                missing.setdefault(p, []).append(no)
                continue
            for ln in sorted(have[p], key=int):
                prev = used.setdefault(p, {}).get(ln)
                if prev is not None:
                    overlap.append(f"PO {p} line {ln} (cartons {prev} and {no})")
                used[p][ln] = no
    if not (missing or overlap):
        return
    parts = []
    if missing:
        parts.append("PO lines missing for " + "; ".join(f"{p} (carton {', '.join(map(str, n))})" for p, n in missing.items()))
    if overlap:
        parts.append("line in 2 cartons: " + "; ".join(overlap))
    raise RuntimeError("Carton file: split PO needs PO lines, never tick all - " + " | ".join(parts)
                       + ". Re-queue the packing plan (the 'PO Line Item' column must be found).")


def together_with(cartons: list, k: int, selected=()) -> list:
    """Indexes of the cartons AFTER carton k that run in the same pass as carton k: their POs are all selected
    already (by `selected` + carton k's POs + the cartons in between), so no Order Selection comes between them."""
    have = set(selected) | {p for p in cartons[k]["pos"] if p}
    out = []
    for j in range(k + 1, len(cartons)):
        pj = {p for p in cartons[j]["pos"] if p}
        if not pj or not pj <= have:
            break
        out.append(j)
    return out


def carton_label(cartons: list, k: int, off: int, total: int, selected=()) -> str:
    """'3/22' or, when carton k runs together with the next ones, '3 & 4/22' / '3, 4 & 5/22'."""
    nos = [k + off + 1] + [j + off + 1 for j in together_with(cartons, k, selected)]
    if len(nos) == 1:
        return f"{nos[0]}/{total}"
    return f"{', '.join(map(str, nos[:-1]))} & {nos[-1]}/{total}"


class InvoicePackingStep(ItemPackingStep):
    name = "Step 4 - Item Packing (every carton of the invoice, then Preview)"

    resume = False     # set by rpa_worker.py when continuing a plan that crashed part-way
    done_pos = ()      # POs of the cartons that are already packed (only used with resume)
    done_count = 0     # number of cartons already packed (only for the "Carton 4/7" log numbers)

    more_cartons = False   # True while another carton of this invoice still has to be packed

    def _click_preview(self):
        """Preview is only for the END of the invoice. Refuse it while a next carton is still waiting."""
        if self.more_cartons:
            raise RuntimeError("Preview blocked: there is a next carton still to pack - Preview only after the last carton")
        return super()._click_preview()

    def _gateway_ok(self) -> None:
        """Bad gateway on the current page? Refresh until it loads. Otherwise nothing happens."""
        refresh_if_gateway_error(self.page, self.log)

    def _wait_item_packing(self, timeout_s: int = 90) -> None:
        """Order Selection (Next > Next) can be slow, and the page after it may still be loading. Wait until the
        Item Packing page is really open before pack_carton looks for its fields. If it never opens, say which
        page the bot is on instead of the vague 'No visible element for textarea'."""
        end = time.time() + self._t(timeout_s * 1000) / 1000   # x slow factor
        while time.time() < end:
            try:
                self.ensure_active()
            except Exception:
                pass
            if self._now(ITEM_PACKING_MARKERS):
                # the grid can already show while the 'Loading Item Pack' box still covers the page and eats clicks
                for _ in range(80):                                   # up to 20 s
                    if not self._now(LOADING_MASK):
                        break
                    self.page.wait_for_timeout(250)
                return
            refresh_if_gateway_error(self.page, self.log)   # Bad gateway while waiting? refresh, else skipped
            self.page.wait_for_timeout(500)
        raise RuntimeError(
            f"Item Packing page did not open within {timeout_s}s - the bot is still on another page. "
            f"URL: {self.page.url} | Page says: {self.page_text()}"
        )

    def _before_retry(self) -> None:
        self._gateway_ok()      # a Bad gateway page is the commonest reason a carton fails: refresh it first

    def _retry_step(self, label: str, fn, tries: int = TRANSITION_RETRIES):
        """Run an IDEMPOTENT between-carton action (fn can safely run again: it returns at once when already done).
        On an error: refresh a Bad gateway page, close popups, be more patient, try again. Last try re-raises."""
        for attempt in range(1, tries + 2):
            try:
                return fn()
            except Exception as e:  # noqa: BLE001
                if attempt > tries:
                    raise
                msg = str(e).strip().splitlines()[0][:160] if str(e).strip() else type(e).__name__
                self.log.warning(f"[bold yellow]{label} failed (try {attempt}/{tries + 1}): {msg} - trying again[/bold yellow]")
                self._slow = min(SLOW_MAX, max(self._slow, SLOW_FACTOR) * 1.25)
                try:
                    self._gateway_ok()
                    self._close_popups()
                    self._wait_no_mask(8000)
                except Exception:  # noqa: BLE001
                    pass
                self._pause(1500 * attempt)

    def _check_split_pos(self, cartons, done_pos) -> None:
        check_split_pos(cartons, done_pos)

    def _select_orders(self, pos, selected_before) -> None:
        self.first_visible(ORDER_SELECTION_PAGE, timeout=30000)
        sel = OrderSelectionStep(self.page, self.cfg, self.log)
        sel.pos = pos
        sel.selected_before = selected_before
        sel.run()

    def run(self):
        path = Path(self.cfg.cartons_file)
        try:
            cartons = json.loads(path.read_text("utf-8"))
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"Carton file {path} could not be read ({e})")
        if not cartons:
            raise RuntimeError(f"Carton file {path} has no cartons")
        grouped = group_cartons(cartons)
        if [id(c) for c in grouped] != [id(c) for c in cartons]:
            self.log.info("Cartons of the same PO moved next to each other: "
                          + " ".join(str(c.get("no", "?")) for c in grouped))
            cartons = grouped
        many = (len(cartons) + self.done_count) > 1
        n = len(cartons)
        off = self.done_count                   # shown numbers: carton (i + off) of (n + off)
        done_pos = set(self.done_pos)
        self._check_split_pos(cartons, done_pos)   # split PO without PO lines -> stop BEFORE ticking anything

        if self.resume:
            first = [p for p in cartons[0]["pos"] if p]
            self.log.info(f"[bold yellow]Resume: {off} carton(s) already packed - Order Selection for carton "
                          f"{carton_label(cartons, 0, off, n + off, done_pos)} ({len(first)} PO)[/bold yellow]")
            self._gateway_ok()
            self._go_order_selection()
            self._gateway_ok()
            self._select_orders(first, len(done_pos))

        for i, c in enumerate(cartons, 1):
            self._gateway_ok()
            self._retry_step("Waiting for Item Packing", self._wait_item_packing)   # be sure we are on the Item Packing page before filling it
            pos = [p for p in c["pos"] if p]
            self.more_cartons = i < n          # a next carton exists -> Preview is not allowed yet
            sel_before = done_pos | {p for cc in cartons[:i - 1] for p in cc["pos"] if p}
            tog = [] if ALWAYS_ORDER_SELECTION else together_with(cartons, i - 1, sel_before)
            joined = (i > 1 and not ALWAYS_ORDER_SELECTION and bool(pos) and set(pos) <= sel_before)
            extra = (f" - together with carton {', '.join(str(j + off + 1) for j in tog)}" if tog and not joined
                     else " - same page as the carton before (no Order Selection)" if joined else "")
            self.log.info(f"[bold]=== Carton {i + off}/{n + off} (no {c.get('no', i + off)}) - {c['pkg']} - {len(pos)} PO{extra} ===[/bold]")
            # the base class reads its inputs from cfg (frozen dataclass -> same trick main.py uses)
            object.__setattr__(self.cfg, "pkg_code", c["pkg"])
            object.__setattr__(self.cfg, "net_weight", str(c["nw"]))
            object.__setattr__(self.cfg, "gross_weight", str(c["gw"]))
            object.__setattr__(self.cfg, "only_pos", ",".join(pos) if many else "")
            self.expect_qty = c.get("qty")
            self.expect_lines = c.get("lines") or None   # {po: [lines]}: a PO split over 2+ cartons -> tick by PO line
            if self.expect_lines:
                self.log.info(f"    PO split over cartons - PO lines of this carton: {self.expect_lines}")

            try:
                self.pack_carton()             # tick this carton's POs ... 21/23 UPDATE (retries inside: CARTON_RETRIES)
            except Exception:
                self.log.error(f"[bold red]Carton {i + off}/{n + off} (no {c.get('no', i + off)}) failed. Cartons before it are "
                               f"saved - a rerun continues with this carton.[/bold red]")
                raise
            mark_carton_done(c)                # saved: a crash on a later carton will NOT redo this one
            self._gateway_ok()
            if i < n:                          # more cartons
                nxt = [p for p in cartons[i]["pos"] if p]   # next carton: ITS POs only
                earlier = done_pos | {p for cc in cartons[:i] for p in cc["pos"] if p}   # POs already selected on the page
                if nxt and set(nxt) <= earlier and not ALWAYS_ORDER_SELECTION:
                    # PO split over cartons: its remaining lines are still in the Available grid of THIS page
                    # -> loop = tick > Pkg Code > qty > PLAN > range > weights > UPDATE, again, no Order Selection
                    self.log.info(f"Carton {i + off}/{n + off} done - carton {i + off + 1}/{n + off} uses PO(s) already on "
                                  f"this page: next carton starts at the tick (no Order Selection)")
                    self._wait_no_mask(15000)  # after UPDATE a 'please wait' mask can still cover the page
                    self.page.wait_for_timeout(500)
                else:                          # new PO(s) needed: back to Order Selection for the next one
                    self._retry_step("Order Selection link", self._go_order_selection)   # 22/23 left menu > Order Selection
                    self._gateway_ok()
                    lbl = carton_label(cartons, i, off, n + off, earlier)   # i = index of the NEXT carton
                    self.log.info(f"Carton {i + off}/{n + off} done - Order Selection for carton {lbl} ({len(nxt)} PO, together)")
                    self._select_orders(nxt, len(earlier))   # earlier cartons stay selected
            else:                              # LAST carton: no Order Selection (22/23) - Preview on this same page
                self.log.info(f"Carton {i + off}/{n + off} done - last carton, Preview on this same page")
                self._wait_no_mask(15000)      # after UPDATE a 'please wait' mask can still cover the page
                self.page.wait_for_timeout(500)

        self.more_cartons = False              # every carton packed -> Preview allowed
        self.log.info(f"All {n + off} carton(s) packed")
        if getattr(self, "skip_preview", False):  # loop worker: Preview is its own step (PreviewStep)
            return None
        return self._click_preview()


class PreviewStep(ItemPackingStep):
    """Last step of an invoice: click Preview and WAIT until the Preview page is really open.
    Only after this does the bot loop back to Step 2 for the next invoice."""
    name = "Step 5 - Preview (invoice finished)"

    # only exists on the Item Packing page (its 'Bulk Pack' tab)
    ITEM_PACKING_ONLY = [":text-is('Bulk Pack')", ":text-is('Free Pack')"]

    def run(self):
        self.ensure_active()
        self._wait_no_mask(15000)               # after UPDATE a 'please wait' mask can still cover the page
        try:
            target = self._click_preview()      # same page as the last UPDATE; follows a new tab if one opens
        except Exception as e:  # noqa: BLE001
            # safety net: no usable Preview button on this page -> go via Order Selection like the old flow did
            self.log.warning(f"Preview not clickable on this page ({str(e).splitlines()[0][:120]}) - trying via Order Selection")
            self._go_order_selection()
            target = self._click_preview()
        page = target or self.page
        self.page = page
        for attempt in (1, 2):
            for _ in range(60):                 # up to 15 s per attempt
                self.ensure_active()
                if not self._now(self.ITEM_PACKING_ONLY):
                    break
                self.page.wait_for_timeout(250)
            else:
                if attempt == 1:
                    self.log.warning("Still on Item Packing - clicking Preview again")
                    again = self._click_preview()
                    self.page = again or self.page
                    continue
                raise RuntimeError("Preview page did not open")
            break
        self.page.wait_for_load_state("domcontentloaded")
        self.page.wait_for_timeout(1000)
        self.log.info("[bold green]Preview page open - invoice finished[/bold green]")
        return self.page
