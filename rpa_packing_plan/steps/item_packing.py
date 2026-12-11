import os
import re
import time
from decimal import Decimal, InvalidOperation
from core.step import Step

PAGE_MARK = [":text-matches('Item Packing', 'i')"]
# Automatic retries of ONE carton, recovering on the SAME page (close the popups, continue where it stopped).
# 0 (default) = NO automatic retry: a carton that fails stops the run with its error, and you rerun it by hand.
# CARTON_RETRIES=2 in .env turns the retries on (up to 2 more tries per carton).
try:
    CARTON_RETRIES = max(0, int(os.getenv("CARTON_RETRIES", "0").strip() or 0))
except ValueError:
    CARTON_RETRIES = 0
# Slow system: every wait of this step is multiplied by a factor. SLOW_FACTOR = fixed minimum (1 = normal, 2 = twice
# as patient ...). On top of that the step watches how long Nexus needs (loading boxes, dropdown lists) and raises the
# factor by itself when Nexus is slow (up to SLOW_MAX), and lowers it again when Nexus is fast.
def _envf(name: str, default: float) -> float:
    try:
        return max(1.0, float(os.getenv(name, str(default)).strip() or default))
    except ValueError:
        return default


SLOW_FACTOR = _envf("SLOW_FACTOR", 1.0)
SLOW_MAX = max(SLOW_FACTOR, _envf("SLOW_MAX", 4.0))
LOADING = [".x-mask-msg", ":text-matches('^ *(Loading|Please wait|Processing)', 'i')"]  # NOT .ext-el-mask: a modal window has it all the time

# Errors that a retry cannot fix (wrong data / config): stop at once.
FATAL_ERRORS = ("not found in the dropdown", "No Pkg Code", "must be numbers", "must be bigger",
                "carton quantity is", "column of the Available grid not found", "Not found in the Item Packing grid",
                "Selected Totals shows 0", "no PO-line", "Quantity not entered")
# 1/23 Tick the POs: the header checkbox (all rows at once, fast). TICK_BY_PO=1 in .env = the old PO-by-PO ticking.
TICK_BY_PO = os.getenv("TICK_BY_PO", "0").strip() == "1"

# Select-all checkbox in the grid header (ExtJS grid), then per-row checkboxes as a fallback.
HEADER_CHECK = [
    "div.x-grid3-hd-checker", "td.x-grid3-hd-checker div", "[class*='hd-checker']",
    ".x-grid3-header input[type='checkbox']", "[class*='header' i] input[type='checkbox']",
]
ROW_CHECK = [
    "div.x-grid3-row-checker", "[class*='row-checker']", "td[class*='checker'] div",
    ".x-grid3-row input[type='checkbox']", "table input[type='checkbox']",
]
# The page has TWO grids: Planned (top, empty for carton 1) and Available (under the toolbar with "Group Items").
# The old selectors took the FIRST header checkbox on the page = the Planned grid's, so the click did nothing
# (or ticked the wrong rows). These anchor on the Available grid only: the circled box left of "PO #".
AVAIL_HEADER_CHECK = [
    "xpath=//*[normalize-space(text())='Group Items']/following::div[contains(@class,'hd-checker')][1]",
    "xpath=(//*[normalize-space(text())='PO #']/preceding::div[contains(@class,'hd-checker')][1])[last()]",
    "xpath=(//*[normalize-space(text())='PO #']/ancestor::tr[1]//input[@type='checkbox'])[last()]",
    "xpath=//*[normalize-space(text())='Group Items']/following::input[@type='checkbox'][1]",
]
AVAIL_ROW_CHECK = "xpath=//*[normalize-space(text())='Group Items']/following::div[contains(@class,'row-checker')]"
TEXTBOX = "[not(@type) or @type='text' or @type='search']"
# The words "Pkg Code" / "Qty Per" are also column headers of the Planned grid (which has rows from the 2nd carton on),
# so "first Pkg Code on the page" ends up in the grid's PAGE-number box. Anchor on the Available toolbar instead:
# its "Group Items" button comes right before the Pkg Code combo ... Qty Per box.
_AVAIL = "//*[normalize-space(text())='Group Items']/following::*[normalize-space(text())='{}'][1]/following::input" + TEXTBOX + "[1]"
PKG_BOX = ["xpath=" + _AVAIL.format("Pkg Code"),
           f"xpath=//*[normalize-space(text())='Pkg Code']/following::input{TEXTBOX}[1]"]
QTY_BOX = ["xpath=" + _AVAIL.format("Qty Per"),
           f"xpath=//*[normalize-space(text())='Qty Per']/following::input{TEXTBOX}[1]"]
LIST_ITEMS = ".x-combo-list-item, .x-boundlist-item, [role='option'], .x-combo-list-inner > div"

def _btn(text: str, scope: str = "") -> list[str]:
    """Selectors for a button/link whose text is `text` (case-insensitive, tolerant of icons/spaces)."""
    rx = f"^[^a-zA-Z]*{text}[^a-zA-Z]*$"
    pre = f"{scope} " if scope else ""
    return [f"{pre}button:text-matches('{rx}', 'i')", f"{pre}a:text-matches('{rx}', 'i')",
            f"{pre}span:text-matches('{rx}', 'i')", f"{pre}:text-matches('{rx}', 'i')"]


PLAN_BTN = _btn("PLAN")
POPUP_TITLE = [":text-matches('^ *Add Packages *$', 'i')"]
REMAINDERS_ARROW = ["xpath=//*[normalize-space(text())='Plan Remainders As']"
                    "/following::img[contains(@class,'trigger')][1]"]
REMAINDERS_BOX = [f"xpath=//*[normalize-space(text())='Plan Remainders As']/following::input{TEXTBOX}[1]"]
APPLY_ALL = _btn("Apply To All", ".x-window") + _btn("Apply To All")
CREATE_BTN = _btn("Create", ".x-window") + _btn("Create")
RANGE_HEADER = [":text-matches('^ *Range *$', 'i')"]
RANGE_CHECK = [
    "xpath=//*[normalize-space(text())='Range']/following::*[contains(@class,'row-checker')][1]",
    "xpath=//*[normalize-space(text())='Range']/following::input[@type='checkbox'][1]",
]
RANGE_CELL = ["div.x-grid3-cell-inner:text-matches('^ *[0-9]{3,5} *$')"]
SELECTED_ROW = ".x-grid3-row-selected, .x-grid3-row-checked, [class*='row-selected']"
EDIT_BTN = _btn("EDIT")
UPDATE_BTN = _btn("UPDATE", ".x-window") + _btn("UPDATE")
PREVIEW_BTN = _btn("Preview")
ORDER_PAGE_READY = [  # only exist on the Order Selection page
    "input[type='button'][value='Search' i]", "input[value='Add Orders' i]",
    "textarea[name*='order' i]", "textarea[id*='order' i]",
]
ORDER_SELECTION_LINK = _btn("Order Selection")  # left menu: Identification > Order Selection > Item Packing > Preview
EDIT_POPUP = [":text-matches('^ *Edit Packages *$', 'i')"]
WM_TAB = [":text-matches('Weights And Measures', 'i')"]
EXPAND_PANEL = [
    "[class*='x-tool-expand']", "[class*='collapsed'] [class*='x-tool']",
    "[class*='x-layout-collapsed']", ":text-is('\u00ab')", ":text-is('<<')",
]
TRIGGER = ["img.x-form-trigger", "[class*='x-form-arrow-trigger']", "div.x-form-trigger"]
CONFIRM_TITLE = [":text-matches('^ *Confirm *$', 'i')"]
CREATE_RANGES = _btn("CREATE ranges")  # anchored: does NOT match "DO NOT CREATE ranges"

_DIMS = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*[xX\u00d7*]\s*(\d+(?:\.\d+)?)\s*[xX\u00d7*]\s*(\d+(?:\.\d+)?)\s*(cm|m)?\s*$", re.I)


def parse_dims(text: str):
    """'40x28x20' / '40 x 28 x 20 cm' -> ('0.4','0.28','0.2') in metres, else None."""
    m = _DIMS.match(text)
    if not m:
        return None
    unit = (m.group(4) or "cm").lower()
    out = []
    for g in m.groups()[:3]:
        d = Decimal(g) if unit == "m" else Decimal(g) / Decimal(100)
        out.append(format(d.normalize(), "f"))
    return tuple(out)


def option_regex(pkg: str) -> re.Pattern:
    """Regex for the dropdown option: by code (TAC52) or by dimensions (40x28x20 cm)."""
    dims = parse_dims(pkg)
    if dims:
        a, b, c = (re.escape(x) + "0*" for x in dims)
        return re.compile(rf"\b{a}\s*x\s*{b}\s*x\s*{c}\s*Meters", re.I)
    return re.compile(rf"^\s*{re.escape(pkg.strip())}\b\s*-", re.I)


class ItemPackingStep(Step):
    name = "Step 4 - Item Packing"

    # --- slow system: scaled waits ------------------------------------------------------------
    _slow = SLOW_FACTOR      # current factor (SLOW_FACTOR .. SLOW_MAX)

    def _t(self, ms) -> int:
        """A wait in ms, scaled by the current slow factor."""
        return int(ms * self._slow)

    def _pause(self, ms: int) -> None:
        self.page.wait_for_timeout(self._t(ms))

    def first_visible(self, selectors, *a, **kw):
        if "timeout" in kw and kw["timeout"]:
            kw["timeout"] = self._t(kw["timeout"])
        return super().first_visible(selectors, *a, **kw)

    def last_visible(self, selectors, *a, **kw):
        if "timeout" in kw and kw["timeout"]:
            kw["timeout"] = self._t(kw["timeout"])
        return super().last_visible(selectors, *a, **kw)

    def _adapt(self, took: float, label: str, slow_after: float = 5.0) -> None:
        """Raise the factor when something needed longer than `slow_after` s, lower it again when things are fast."""
        old = self._slow
        if took > slow_after:
            self._slow = min(SLOW_MAX, max(SLOW_FACTOR, old * 1.5))
        elif took < slow_after / 3 and old > SLOW_FACTOR:
            self._slow = max(SLOW_FACTOR, old * 0.85)
        if round(self._slow, 2) != round(old, 2):
            word = "slow" if self._slow > old else "fast again"
            self.log.info(f"    System is {word} ({label}: {took:.1f} s) - waits are now x{self._slow:.1f}")

    def _settle(self, label: str = "", max_ms: int = 30000) -> None:
        """After a click that makes Nexus load: wait until no 'Loading ...' box is showing (never the modal mask of an
        open window). The time it needed also tells the step how slow the system is."""
        t0 = time.time()
        limit = self._t(max_ms) / 1000
        while time.time() - t0 < limit and self._now(LOADING):
            self.page.wait_for_timeout(250)
        took = time.time() - t0
        if took >= limit:
            self.log.warning(f"    still loading after {took:.0f} s ({label}) - going on")
        self._adapt(took, label or "loading")

    def run(self):
        """Single carton (orders flow): pack it, go to Order Selection, click Preview."""
        self.pack_carton()
        self._go_order_selection()
        return self._click_preview()

    def pack_carton(self) -> None:
        """Everything for ONE carton: tick POs > Pkg Code > qty > PLAN > range > weights > UPDATE."""
        pkg = self.cfg.pkg_code.strip()
        self._weights()  # validate the weights before touching the page
        if not pkg:
            raise RuntimeError("No Pkg Code. Set PKG_CODE in .env or run: py main.py --pkg TAC52")

        self._ranges_before = None          # None = this carton has not reached the PLAN step yet
        planned = False                     # True = the carton's range exists in the Planned grid
        for attempt in range(1, CARTON_RETRIES + 2):
            try:
                if not planned:
                    self._tick_and_plan(pkg)        # tick > Pkg Code > qty > PLAN > Create
                    planned = True
                self._edit_range()                  # tick the new range > EDIT
                self._edit_weights()                # weights > UPDATE
                self.log_timing("pkg_plan_weights", time.perf_counter() - self._t_rest)  # Pkg Code ... UPDATE
                if attempt > 1:
                    self.log.info(f"    carton succeeded on try {attempt}/{CARTON_RETRIES + 1}")
                self.log.info("[bold green]Carton packed (UPDATE done)[/bold green]")
                return
            except Exception as e:  # noqa: BLE001
                msg = str(e).strip().splitlines()[0][:200] if str(e).strip() else type(e).__name__
                fatal = any(f in str(e) for f in FATAL_ERRORS)
                if fatal or attempt > CARTON_RETRIES:
                    if not fatal and CARTON_RETRIES:
                        self.log.error(f"[bold red]Carton failed on all {attempt} tries - giving up: {msg}[/bold red]")
                    raise
                self.log.warning(f"[bold yellow]Carton failed (try {attempt}/{CARTON_RETRIES + 1}): {msg} - "
                                 f"recovering on this page and trying again[/bold yellow]")
                # a failure is often a slow Nexus: be more patient on the next try
                self._slow = min(SLOW_MAX, max(self._slow, SLOW_FACTOR) * 1.25)
                try:
                    self._before_retry()
                    planned = self._recover(planned)
                except Exception as re_:  # noqa: BLE001  recovery failing must not skip the remaining tries
                    self.log.warning(f"    recovery itself failed ({str(re_).splitlines()[0][:120] if str(re_).strip() else type(re_).__name__})"
                                     " - trying again anyway")
                self._pause(1000 * attempt)          # growing pause: 1 s, 2 s, ...

    def _before_retry(self) -> None:
        """Hook: called before every carton retry. InvoicePackingStep refreshes a 'Bad gateway' page here."""

    def _tick_and_plan(self, pkg: str) -> None:
        """Steps 1-11: tick the PO rows, Pkg Code, quantity, PLAN > Mixed > Apply To All > Create > Confirm."""
        self.log.info("Wait for the Item Packing page")
        with self.timed("grid_page"):  # Add/Remove opened -> Item Packing page showing
            self.first_visible(PAGE_MARK, timeout=40000)
        self._pause(1000)

        with self.timed("grid_rows"):  # PO rows appear in the grid
            self.first_visible(ROW_CHECK, timeout=20000)

        with self.timed("tick_po"):  # ticking the PO rows until Selected Totals > 0
            lines = self._po_lines()
            if lines:
                shown = "; ".join(f"{po}: line {', '.join(sorted(v, key=int))}" for po, v in lines.items())
                self.log.info(f"1/23 This PO is split over 2+ cartons - tick by PO LINE: {shown}")
                self._tick_by_lines(self.cfg.only_pos or "", lines)
            elif self.cfg.only_pos and TICK_BY_PO:
                self.log.info(f"1/23 Tick only the PO rows of this carton, PO by PO: {self.cfg.only_pos}")
                self._tick_only(self.cfg.only_pos)
            elif self.cfg.only_pos:
                self.log.info("1/23 Tick the header checkbox (all PO rows at once)")
                self._tick_by_header(self.cfg.only_pos)
            else:
                self.log.info("1/23 Tick all PO rows")
                self._tick_all()
        self._t_rest = time.perf_counter()
        self._settle("tick")

        self.log.info(f"2/23 Enter Pkg Code: {pkg}")
        box = self.first_visible(PKG_BOX, timeout=15000)
        dims = parse_dims(pkg)
        box.click()
        box.fill("")
        if dims:
            self._open_list(box)
        else:
            box.press_sequentially(pkg, delay=60)

        self.log.info("3/23 Select the Pkg Code from the list")
        self._pick_option(pkg, box)
        self._pause(500)
        self._settle("Pkg Code")

        self.log.info("4/23 Read total selected items")
        qty = self._selected_items()
        if not qty:
            raise RuntimeError("Selected Totals shows 0 items - nothing is ticked")
        self.log.info(f"    Selected items: {qty}")
        exp = getattr(self, "expect_qty", None)
        if exp and str(exp).isdigit() and int(exp) != qty:
            self.log.warning(f"Selected items {qty} differs from the packing plan quantity {exp} for this carton")

        self.log.info(f"5/23 Enter item quantity: {qty}")
        q = self.first_visible(QTY_BOX, timeout=15000)
        q.click()
        q.fill("")
        q.fill(str(qty))
        if q.input_value().strip() != str(qty):
            raise RuntimeError(f"Quantity not entered correctly (box holds: {q.input_value()!r})")
        q.press("Tab")  # commit the value
        self._pause(500)

        rows0 = self._planned_rows()
        self._ranges_before = {r for r, _ in rows0}  # ranges of earlier cartons
        self._rows_before = len(rows0)
        self._plan_popup()
        self._settle("plan")

    # --- recovery after an error (same page, no restart of the plan) -----------------------------
    _JS_TAG_CLOSE = """() => { let n = 0; const vw = innerWidth, vh = innerHeight;
        document.querySelectorAll('.x-window').forEach(w => {
            const r = w.getBoundingClientRect(), cs = getComputedStyle(w);
            if (cs.visibility === 'hidden' || cs.display === 'none' || r.width <= 0) return;
            if (!(r.x + r.width / 2 >= 0 && r.x + r.width / 2 <= vw && r.y + r.height / 2 >= 0 && r.y + r.height / 2 <= vh)) return;
            const t = w.querySelector('.x-tool-close');
            if (t) { t.setAttribute('data-rpa-close', '1'); n++; }
        });
        return n; }"""

    def _close_popups(self) -> None:
        """Close every Ext window that is open on screen (Add Packages / Edit Packages / Confirm)."""
        for _ in range(4):
            closed = False
            for frame in self.page.frames:
                try:
                    if not frame.evaluate(self._JS_TAG_CLOSE):
                        continue
                    btn = frame.locator("[data-rpa-close='1']").last
                    btn.click(timeout=3000)
                    frame.evaluate("() => document.querySelectorAll('[data-rpa-close]').forEach(e => e.removeAttribute('data-rpa-close'))")
                    closed = True
                    self._pause(700)
                except Exception:
                    continue
            if not closed:
                break
        try:
            self.page.keyboard.press("Escape")
        except Exception:
            pass

    def _new_range_exists(self) -> bool:
        before = getattr(self, "_ranges_before", None)
        if before is None:
            return False
        return bool({r for r, _ in self._planned_rows()} - before)

    def _untick_available(self) -> None:
        """Untick every ticked row of the Available grid (clean start for a carton that has not been planned)."""
        for row in self._avail_rows():
            if self._is_ticked(row):
                try:
                    row.locator("div.x-grid3-row-checker, [class*='row-checker'], input[type='checkbox']").first.click()
                except Exception:
                    continue
        self._pause(300)

    def _recover(self, planned: bool) -> bool:
        """Back to a known state after an error. Returns True when this carton's range already exists in the Planned
        grid (then only EDIT > weights > UPDATE is repeated), False when the carton has to start again from the tick."""
        self._close_popups()
        self._wait_no_mask(8000)
        self._pause(1000)
        if self._new_range_exists():
            self.log.info("    the carton's range already exists in the Planned grid - repeating EDIT > weights > UPDATE only")
            return True
        if planned:
            self.log.warning("    the carton's range is not in the Planned grid any more - starting this carton again")
        else:
            self.log.info("    carton not planned yet - starting it again from the tick")
        try:
            self._untick_available()
        except Exception as e:  # noqa: BLE001
            self.log.warning(f"    could not clear the ticks: {str(e).splitlines()[0][:120]}")
        return False

    # --- 1b. tick by PO line (a PO that is split over 2+ cartons) ------------------------------
    @staticmethod
    def _norm_line(v) -> str:
        """'10' / '00010' / '10.0' -> '10' (digits only, no leading zeros). '' when there is no number."""
        d = re.sub(r"\D", "", str(v).split(".")[0])
        return d.lstrip("0") or ("0" if d else "")

    def _po_lines(self) -> dict:
        """{po: {line, ...}} of THIS carton, only for POs that are split over 2+ cartons. Empty dict = tick by PO as before.
        The carton loop (invoice_packing.py) sets `step.expect_lines = {"4502480858": ["10", "20", "30"]}` before
        pack_carton(), the same way it sets `expect_qty`. A string 'PO:10+20+30;PO2:10' is accepted too."""
        raw = getattr(self, "expect_lines", None) or getattr(self.cfg, "only_lines", None)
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
            nl = {self._norm_line(x) for x in ([ls] if isinstance(ls, (str, int)) else ls)}
            nl.discard("")
            if str(po).strip() and nl:
                out[str(po).strip()] = nl
        return out

    def _avail_rows(self) -> list:
        """Visible rows of the AVAILABLE grid only (below the 'Available' title; the Planned grid is above it)."""
        out = []
        for frame in self.page.frames:
            try:
                av = frame.locator(":text-is('Available')")
                ay = next((av.nth(i).bounding_box()["y"] for i in range(min(av.count(), 5))
                           if av.nth(i).is_visible()), None)
                rows = frame.locator(".x-grid3-row")
                for i in range(min(rows.count(), 500)):
                    row = rows.nth(i)
                    if not row.is_visible():
                        continue
                    bb = row.bounding_box()
                    if bb is None or (ay is not None and bb["y"] <= ay):
                        continue
                    out.append(row)
            except Exception:
                continue
            if out:
                break
        return out

    def _line_col(self):
        """Column index of the PO line number in the Available grid, read from the header cells next to 'PO #'.
        None = no such header (then the row's own numbers are searched instead)."""
        js = """() => {
            const vis = e => e.offsetParent !== null;
            const clean = t => (t || '').replace(/\\s+/g, ' ').trim();
            const cells = tr => Array.from(tr.children).map(c => clean(c.innerText));
            // ExtJS grid header: <tr class="x-grid3-hd-row"><td class="x-grid3-hd"><div class="x-grid3-hd-inner">PO #<a/></div>.
            // The header <div> has child elements (sort button), so a 'leaf element' search never finds it.
            const hits = Array.from(document.querySelectorAll('tr.x-grid3-hd-row')).filter(vis)
                .map(cells).filter(h => h.includes('PO #'));
            if (hits.length) return hits[hits.length - 1];          // last = Available grid (Planned grid is above)
            const hd = Array.from(document.querySelectorAll('*')).filter(e => vis(e)
                && clean(e.innerText) === 'PO #').pop();
            const tr = hd && hd.closest('tr');
            return tr ? cells(tr) : [];
        }"""
        rx = re.compile(r"^\s*(po\s*)?line(\s*(#|no\.?|nbr|number|item))?\s*$", re.I)
        heads = []
        for frame in self.page.frames:
            try:
                heads = frame.evaluate(js)
            except Exception:
                continue
            if heads:
                break
        for i, h in enumerate(heads):
            if rx.match(h or ""):
                self.log.info(f"    PO line column = '{h}' (column {i + 1})")
                return i
        self.log.warning(f"No PO-line column header found (headers: {heads}) - matching line numbers inside the row text")
        return None

    @staticmethod
    def _is_ticked(row) -> bool:
        try:
            return "x-grid3-row-selected" in (row.get_attribute("class") or "")
        except Exception:
            return False

    def _row_ticked(self, row, timeout: int) -> bool:
        """Wait until the row shows as ticked (selected)."""
        for _ in range(int(timeout // 250) + 1):
            if self._is_ticked(row):
                return True
            self.page.wait_for_timeout(250)
        return False

    def _tick_by_lines(self, only_pos: str, lines: dict) -> None:
        """Tick only the rows of the Available grid whose PO is in this carton AND (for a split PO) whose PO line is
        one of this carton's lines. A PO without an entry in `lines` is ticked on all its lines (like before)."""
        pos = [p for p in re.split(r"[,\s;]+", only_pos or "") if p]
        for po in lines:
            if po not in pos:
                pos.append(po)
        self.first_visible(ROW_CHECK, timeout=20000)
        col = self._line_col()
        rows = self._avail_rows()
        if not rows:
            raise RuntimeError("No rows found in the Available grid")
        shown, total, _ = self._grid_counts()
        if shown is not None and total is not None and shown < total:
            self.log.warning(f"Available grid shows {shown} of {total} rows (paged) - lines on the next page are not seen")

        want, found, info = set(), {po: set() for po in pos}, {}
        for idx, row in enumerate(rows):
            try:
                cells = [" ".join(t.split()) for t in row.locator("td.x-grid3-cell").all_inner_texts()]
            except Exception:
                continue
            text = " ".join(cells)
            po = next((p for p in pos if p in text), None)
            if not po:
                continue
            if po in lines:
                if col is None or col >= len(cells):
                    # Do NOT guess from the row text: Available Qty / Pkg Code etc. can equal a line number
                    # (e.g. qty 10 would be ticked as line 10). Stop instead of ticking wrong rows.
                    raise RuntimeError("'Line #' column of the Available grid not found - cannot tick by PO line "
                                       f"(row cells: {cells[:8]})")
                cand = {self._norm_line(cells[col])}
                hit = cand & lines[po]
                if not hit:
                    continue
                found[po] |= hit
                info[idx] = (po, sorted(hit, key=int)[0])
            else:
                found[po].add("*")
                info[idx] = (po, "*")
            want.add(idx)

        missing = [f"{po} line {', '.join(sorted(lines[po] - found[po], key=int))}" for po in lines if lines[po] - found[po]]
        missing += [po for po in pos if po not in lines and not found[po]]
        if missing:
            raise RuntimeError("Not found in the Item Packing grid (already planned, wrong line number, or not in this "
                               f"plan?): {'; '.join(missing)}")

        checker = "div.x-grid3-row-checker, [class*='row-checker'], input[type='checkbox']"
        for idx, row in enumerate(rows):                      # 1) untick leftovers: ticked rows that are NOT this carton's lines
            if idx not in want and self._is_ticked(row):
                try:
                    row.locator(checker).first.click()
                except Exception:
                    continue
        order = sorted(want, key=lambda i: (info[i][0], int(info[i][1]) if info[i][1].isdigit() else 0))
        for n, idx in enumerate(order, 1):                    # 2) tick the carton's lines ONE BY ONE, each one checked
            po, ln = info[idx]
            label = f"PO {po} line {ln}" if ln != "*" else f"PO {po}"
            row = rows[idx]
            if self._is_ticked(row):
                self.log.info(f"    [{n}/{len(order)}] {label} already ticked")
                continue
            for _attempt in (1, 2):
                row.locator(checker).first.click()
                if self._row_ticked(row, 2500):
                    break
            else:
                raise RuntimeError(f"Could not tick {label} (the row did not turn selected after 2 clicks)")
            self.log.info(f"    [{n}/{len(order)}] ticked {label}")
        self.log.info(f"    {len(want)} PO line row(s) ticked")
        if not self._wait_items(5000):
            raise RuntimeError("Could not tick the PO line rows (Selected Totals still 0)")
        self._pause(300)
        _, _, n_lines = self._grid_counts()
        if n_lines is not None and n_lines != len(want):
            raise RuntimeError(f"Selected Totals shows {n_lines} line(s) but {len(want)} row(s) should be ticked "
                               f"({'; '.join(f'{p}: {sorted(v, key=int)}' for p, v in lines.items())})")
        exp = getattr(self, "expect_qty", None)
        qty = self._selected_items()
        if exp and str(exp).isdigit() and qty != int(exp):
            raise RuntimeError(f"Ticked PO lines give {qty} items but the carton quantity is {exp} - "
                               "check the PO line numbers of this carton in the packing plan")

    # --- 1. tick all ---------------------------------------------------------------------
    def _header_box(self, timeout_ms: int = 6000):
        """The header checkbox of the AVAILABLE grid (circled in your screenshot, left of 'PO #')."""
        last = None
        for n, sel in enumerate(AVAIL_HEADER_CHECK):
            try:
                return self.first_visible([sel], timeout=timeout_ms if n == 0 else 2000)
            except RuntimeError as e:
                last = e
        raise last or RuntimeError("Header checkbox of the Available grid not found")

    def _grid_counts(self):
        """(shown, total, lines) of the Available grid: 'Displaying items 1 - 16 of 16' and 'Selected Totals Lines: N'.
        The LAST match on the page = the Available grid (the Planned grid is above it). None = unreadable."""
        for frame in self.page.frames:
            try:
                txt = frame.locator("body").inner_text(timeout=2000)
            except Exception:
                continue
            disp = re.findall(r"Displaying items\s+\d+\s*-\s*([\d,]+)\s+of\s+([\d,]+)", txt)
            lines = re.findall(r"Lines:\s*([\d,]+)", txt)
            if disp or lines:
                num = lambda v: int(v.replace(",", ""))
                shown, total = (num(disp[-1][0]), num(disp[-1][1])) if disp else (None, None)
                return shown, total, (num(lines[-1]) if lines else None)
        return None, None, None

    def _tick_rows_one_by_one(self) -> None:
        """Fallback: click the checkbox of every Available row that is not ticked yet."""
        for frame in self.page.frames:
            try:
                loc = frame.locator(AVAIL_ROW_CHECK)
                n = loc.count()
            except Exception:
                continue
            if not n:
                continue
            for i in range(min(n, 300)):
                box = loc.nth(i)
                try:
                    if not box.is_visible():
                        continue
                    if box.evaluate("e => !!e.closest('.x-grid3-row-selected')"):
                        continue  # already ticked: clicking again would UNtick it
                    box.click()
                except Exception:
                    continue
            break
        if not self._wait_items(4000):
            raise RuntimeError("Could not tick the PO rows (Selected Totals still 0)")

    def _tick_all(self) -> None:
        """Tick EVERY row of the Available grid with its header checkbox, then check Selected Totals 'Lines'
        equals the grid's total ('Displaying items 1 - 16 of 16'). Missing rows are ticked one by one."""
        self.first_visible(ROW_CHECK, timeout=20000)  # grid rows have loaded
        ticked = False
        try:
            box = self._header_box()
            box.scroll_into_view_if_needed()
            box.click()
            self.log.info("    Header checkbox clicked")
            ticked = self._wait_items(5000)
        except RuntimeError:
            self.log.warning("Header checkbox of the Available grid not found")
        if not ticked:
            self.log.warning("Header tick did not show in Selected Totals - ticking the rows one by one")
            self._tick_rows_one_by_one()
        self._pause(300)

        shown, total, lines = self._grid_counts()
        if total is None or lines is None:
            self.log.info("    (could not read the line counts - not verified)")
        elif lines >= total:
            self.log.info(f"    All {total} line(s) ticked (Selected Totals Lines: {lines})")
        else:
            self.log.warning(f"Only {lines} of {total} line(s) ticked - ticking the rest one by one")
            self._tick_rows_one_by_one()
            shown, total, lines = self._grid_counts()
            if lines is not None and total is not None and lines < total:
                self.log.warning(f"Still only {lines} of {total} line(s) ticked (grid paged? shown {shown})")

    def _check_selected_rows(self, pos: list):
        """Look at the ticked rows of the Available grid (rows below the 'Available' title, so the Planned grid
        is ignored). Returns (foreign, missing): ticked rows that belong to NONE of `pos`, and POs of `pos`
        that have no ticked row."""
        js = """() => {
            const vis = e => e.offsetParent !== null;
            const top = e => e.getBoundingClientRect().top;
            const av = Array.from(document.querySelectorAll('*'))
                .filter(e => e.children.length === 0 && vis(e) && (e.textContent || '').trim() === 'Available')
                .map(top);
            const ay = av.length ? Math.min(...av) : null;
            return Array.from(document.querySelectorAll('.x-grid3-row-selected'))
                .filter(e => vis(e) && (ay === null || top(e) > ay))
                .map(e => e.innerText || '');
        }"""
        texts = []
        for frame in self.page.frames:
            try:
                texts += frame.evaluate(js)
            except Exception:
                continue
        foreign = sum(1 for t in texts if not any(po in t for po in pos))
        missing = [po for po in pos if not any(po in t for t in texts)]
        return foreign, missing

    def _untick_all(self) -> None:
        """Undo the header tick: click the header checkbox again; if rows stay ticked, untick them one by one."""
        try:
            self._header_box(4000).click()
        except RuntimeError:
            pass
        for _ in range(16):
            if not self._selected_items():
                return
            self.page.wait_for_timeout(250)
        for frame in self.page.frames:
            try:
                rows = frame.locator(".x-grid3-row-selected")
                for i in range(min(rows.count(), 200)):
                    row = rows.nth(i)
                    if row.is_visible():
                        row.locator("div.x-grid3-row-checker, [class*='row-checker'], input[type='checkbox']").first.click()
            except Exception:
                continue
        for _ in range(16):
            if not self._selected_items():
                return
            self.page.wait_for_timeout(250)
        raise RuntimeError("Could not untick the PO rows before ticking PO by PO (Selected Totals still not 0)")

    def _tick_by_header(self, only_pos: str) -> None:
        """Multi-carton invoice: tick the header checkbox ONCE (= every row of the Available grid; the earlier
        cartons are already in the Planned grid, so only this carton's rows are left) instead of PO by PO.
        Then check that really only this carton's POs are ticked (Items = the carton's qty, or by the row texts).
        If not - e.g. the grid is paged or has leftover rows - untick and tick PO by PO like before."""
        pos = [p for p in re.split(r"[,\s;]+", only_pos) if p]
        self._tick_all()                                   # header checkbox, all rows at once
        exp = getattr(self, "expect_qty", None)
        qty = self._selected_items()
        if exp and str(exp).isdigit():
            ok = (qty == int(exp))
            why = f"Selected items {qty}, carton qty {exp}"
        else:
            foreign, missing = self._check_selected_rows(pos)
            ok = (foreign == 0 and not missing)
            why = f"{foreign} ticked row(s) of other POs, PO without a ticked row: {', '.join(missing) or 'none'}"
        if ok:
            self.log.info(f"    Header tick OK for this carton ({why})")
            return
        self.log.warning(f"Header tick does not match this carton ({why}) - ticking PO by PO instead")
        self._untick_all()
        self._tick_only(only_pos)

    def _tick_only(self, only_pos: str) -> None:
        """Tick just the grid rows whose text contains one of the POs (one carton of a multi-carton invoice)."""
        pos = [p for p in re.split(r"[,\s;]+", only_pos) if p]
        self.first_visible(ROW_CHECK, timeout=20000)  # grid rows have loaded
        missing = []
        for po in pos:
            ticked = 0
            for frame in self.page.frames:
                try:
                    rows = frame.locator(".x-grid3-row").filter(has_text=po)
                    for i in range(min(rows.count(), 50)):
                        row = rows.nth(i)
                        if not row.is_visible():
                            continue
                        if "x-grid3-row-selected" in (row.get_attribute("class") or ""):
                            ticked += 1  # already ticked
                            continue
                        box = row.locator("div.x-grid3-row-checker, [class*='row-checker'], input[type='checkbox']").first
                        if box.count():
                            box.click()
                            ticked += 1
                except Exception:
                    continue
            self.log.info(f"    PO {po}: {ticked} row(s) ticked")
            if not ticked:
                missing.append(po)
        if missing:
            raise RuntimeError(f"PO {', '.join(missing)} not found in the Item Packing grid (already planned, or not in this plan?)")
        if not self._wait_items(5000):
            raise RuntimeError("Could not tick the PO rows (Selected Totals still 0)")

    def _wait_items(self, timeout: int) -> bool:
        deadline = self._t(timeout) // 250
        for _ in range(int(deadline) + 1):
            n = self._selected_items()
            if n:
                return True
            self.page.wait_for_timeout(250)
        return False

    # --- 4. read Selected Totals -> Items ----------------------------------------------
    def _selected_items(self):
        for frame in self.page.frames:
            try:
                txt = frame.locator("body").inner_text(timeout=2000)
            except Exception:
                continue
            found = re.findall(r"Items:\s*([\d,]+)", txt)
            if found:
                return int(found[-1].replace(",", ""))
        return None

    # --- 2/3. Pkg Code combo ---------------------------------------------------------------
    def _open_list(self, box) -> None:
        """Open the whole dropdown (used when choosing by dimensions)."""
        for sel in ("xpath=following::img[contains(@class,'trigger')][1]",
                    "xpath=following-sibling::img[1]"):
            try:
                box.locator(sel).first.click(timeout=2000)
                return
            except Exception:
                continue
        box.press("Alt+ArrowDown")

    def _visible_options(self, limit: int = 12) -> list:
        """Texts of the dropdown options that are showing right now (for a clear error message)."""
        out = []
        for frame in self.page.frames:
            try:
                loc = frame.locator(LIST_ITEMS)
                for i in range(min(loc.count(), 60)):
                    item = loc.nth(i)
                    if item.is_visible():
                        t = " ".join(item.inner_text().split())
                        if t and t not in out:
                            out.append(t)
                            if len(out) >= limit:
                                return out
            except Exception:
                continue
        return out

    def _pick_option(self, pkg: str, box=None) -> None:
        rx = option_regex(pkg)
        deadline = int(80 * self._slow)  # x 250 ms = 20 s (x slow factor): the combo list is slow when Nexus is slow
        t_pick = time.time()
        for attempt in range(deadline):
            for frame in self.page.frames:
                try:
                    loc = frame.locator(LIST_ITEMS).filter(has_text=rx)
                    for i in range(min(loc.count(), 10)):
                        item = loc.nth(i)
                        if item.is_visible():
                            label = " ".join(item.inner_text().split())
                            self.log.info(f"    Selecting: {label}")
                            item.click()
                            self._adapt(time.time() - t_pick, "Pkg Code list", 4.0)
                            return
                except Exception:
                    continue
            if box is not None and attempt in (16, 40):  # ~4 s / ~10 s and still no matching option: help the combo
                self.log.warning(f"Pkg Code list has no {pkg!r} yet - {'typing it again' if attempt == 16 else 'opening the list'}")
                try:
                    if attempt == 16 and not parse_dims(pkg):
                        box.click()
                        box.fill("")
                        box.press_sequentially(pkg, delay=120)
                    else:
                        self._open_list(box)
                except Exception:
                    pass
            self.page.wait_for_timeout(250)
        shown = self._visible_options()
        if shown:
            raise RuntimeError(
                f"Pkg Code {pkg!r} not found in the dropdown. The list shows: {' | '.join(shown)}. "
                f"Check the carton-size mapping (config/carton_map.json) or add this package in Nexus.")
        raise RuntimeError(
            f"Pkg Code {pkg!r} not found: the dropdown list never opened or stayed empty for 20 s (slow Nexus page?).")

    # --- 6-10. PLAN popup: Mixed > Apply To All > Create --------------------------------
    def _plan_popup(self) -> None:
        self.log.info("6/23 Click PLAN")
        self.last_visible(PLAN_BTN, timeout=15000).click()
        self.first_visible(POPUP_TITLE, timeout=25000)  # 'Add Packages' window
        self._pause(1000)

        self.log.info("7/23 Open the 'Plan Remainders As' dropdown")
        mixed = re.compile(r"^\s*Mixed\s*$", re.I)
        item = None
        openers = [("arrow", REMAINDERS_ARROW), ("field", REMAINDERS_BOX)]
        for _name, sels in openers:
            try:
                self.first_visible(sels, timeout=6000).click()
            except RuntimeError:
                continue
            item = self._find_option(mixed, timeout=3000)
            if item:
                break
        if item is None:
            raise RuntimeError("Could not open the 'Plan Remainders As' dropdown.\n" + self.dump_inputs())

        self.log.info("8/23 Select Mixed")
        item.click()
        self._pause(500)
        try:
            val = self.first_visible(REMAINDERS_BOX, timeout=3000).input_value().strip()
            if val.lower() != "mixed":
                self.log.warning(f"'Plan Remainders As' shows {val!r} - expected 'Mixed'")
        except RuntimeError:
            pass

        self.log.info("9/23 Click Apply To All")
        self.last_visible(APPLY_ALL, timeout=15000).click()
        self._pause(1000)

        self.log.info("10/23 Click Create")
        self.last_visible(CREATE_BTN, timeout=15000).click()

        self.log.info("11/23 Confirm: click CREATE ranges")
        # Poll every 100 ms: Confirm dialog shows -> click it; 'Add Packages' window closes by itself
        # (no Confirm needed) -> go on at once. The old code always waited 10 s when there was no dialog.
        deadline = time.time() + self._t(12000) / 1000
        confirm = False
        while time.time() < deadline:
            if self._now(CONFIRM_TITLE):
                confirm = True
                break
            if not self._now(POPUP_TITLE):  # window already closed -> ranges were created without a Confirm
                break
            self.page.wait_for_timeout(100)
        if confirm:
            self.page.wait_for_timeout(200)
            self.last_visible(CREATE_RANGES, timeout=10000).click()
        elif time.time() >= deadline:
            self.log.warning("No Confirm dialog and the window did not close - continuing")
        self.page.wait_for_timeout(200)
        try:  # the popup should close once the packages are created
            self.page.locator(POPUP_TITLE[0]).first.wait_for(state="hidden", timeout=self._t(20000))
        except Exception:
            self.log.warning("'Add Packages' window is still open - check the page")

    def _find_option(self, rx, timeout: int = 5000):
        """First visible dropdown option whose text matches `rx`, polling up to `timeout` ms."""
        for _ in range(int(timeout // 250) + 1):
            for frame in self.page.frames:
                try:
                    loc = frame.locator(LIST_ITEMS).filter(has_text=rx)
                    for i in range(min(loc.count(), 10)):
                        if loc.nth(i).is_visible():
                            return loc.nth(i)
                except Exception:
                    continue
            self.page.wait_for_timeout(250)
        return None

    # --- 12-13. Planned grid: tick the range, click EDIT ---------------------------------
    _JS_PLANNED = """() => {
        const vis = e => e.offsetParent !== null;
        const clean = t => (t || '').replace(/\\s+/g, ' ').trim();
        document.querySelectorAll('[data-rpa-prow]').forEach(e => e.removeAttribute('data-rpa-prow'));
        // the Planned grid = the visible grid whose header row has a 'Range' cell (found by structure, not by pixels)
        const heads = Array.from(document.querySelectorAll('tr.x-grid3-hd-row')).filter(vis)
            .filter(tr => Array.from(tr.children).some(c => clean(c.innerText) === 'Range'));
        if (!heads.length) return null;
        const hd = heads[0];
        const grid = hd.closest('.x-grid3') || hd.closest('.x-grid-panel');
        if (!grid) return null;
        const col = Array.from(hd.children).findIndex(c => clean(c.innerText) === 'Range');
        const sc = grid.querySelector('.x-grid3-scroller');
        if (sc) sc.scrollTop = sc.scrollHeight;                 // the newest range is at the bottom of a long grid
        return Array.from(grid.querySelectorAll('.x-grid3-row')).map((r, i) => {
            r.setAttribute('data-rpa-prow', String(i));
            const cells = Array.from(r.querySelectorAll('td.x-grid3-cell'));
            return {i, own: (col >= 0 && cells[col]) ? clean(cells[col].innerText) : '', text: clean(r.innerText)};
        });
    }"""

    def _planned_rows(self) -> list:
        """[(range_no, row)] of the Planned grid only. Found by the grid's structure (the grid that has the 'Range'
        column), NOT by screen position: with 15+ cartons the Planned grid scrolls inside itself, the newest rows
        are outside its visible part, and the old position filter dropped them ('could not tell the new range')."""
        for frame in self.page.frames:
            try:
                data = frame.evaluate(self._JS_PLANNED)
            except Exception:
                continue
            if data is None:
                continue
            out = []
            for d in data:
                no = d["own"] if re.fullmatch(r"\d{3,5}", d["own"]) else next(
                    (t for t in d["text"].split() if re.fullmatch(r"\d{4}", t)), "")
                out.append((no, frame.locator(f"[data-rpa-prow='{d['i']}']")))
            return out
        return self._planned_rows_by_position()

    def _planned_rows_by_position(self) -> list:
        """Old method (fallback): rows between the 'Range' header and the 'Available' title, by screen position."""
        out = []
        for frame in self.page.frames:
            try:
                hdr = frame.locator(":text-is('Range')")
                hy = next((hdr.nth(i).bounding_box()["y"] for i in range(min(hdr.count(), 5))
                           if hdr.nth(i).is_visible()), None)
                if hy is None:
                    continue
                av = frame.locator(":text-is('Available')")
                ay = next((av.nth(i).bounding_box()["y"] for i in range(min(av.count(), 5))
                           if av.nth(i).is_visible()), 10 ** 9)
                rows = frame.locator(".x-grid3-row")
                for i in range(min(rows.count(), 100)):
                    row = rows.nth(i)
                    if not row.is_visible():
                        continue
                    y = row.bounding_box()["y"]
                    if not (hy < y < ay):
                        continue
                    toks = [t.strip() for t in re.split(r"[\n\t]+", row.inner_text()) if t.strip()]
                    no = next((t for t in toks if re.fullmatch(r"\d{4}", t)), "")
                    out.append((no, row))
            except Exception:
                continue
        return out

    def _edit_range(self) -> None:
        self.log.info("12/23 Tick the range in the Planned grid")
        self.first_visible(RANGE_HEADER, timeout=30000)  # Planned grid is showing
        self.page.wait_for_timeout(250)

        # Carton 2+: the Planned grid already holds the earlier cartons' ranges -> tick only the NEW one.
        before = getattr(self, "_ranges_before", set())
        new_row = None
        for _ in range(int(40 * self._slow)):  # up to 10 s (x slow factor) for the new range to appear
            fresh = [(no, row) for no, row in self._planned_rows() if no not in before]
            if fresh:
                no, new_row = fresh[-1]
                self.log.info(f"    New range {no} (earlier ranges: {', '.join(sorted(before)) or 'none'})")
                break
            self.page.wait_for_timeout(250)

        if new_row is None and before:
            rows = self._planned_rows()
            top = max((int(n) for n in before if n.isdigit()), default=-1)
            higher = [(n, r) for n, r in rows if n.isdigit() and int(n) > top]
            if higher:                                     # 1) a range number bigger than every earlier one
                no, new_row = max(higher, key=lambda x: int(x[0]))
                self.log.warning(f"    New range {no} taken as the highest number in the Planned grid")
            elif len(rows) > getattr(self, "_rows_before", len(rows)):   # 2) one more row than before PLAN
                no, new_row = rows[-1]
                self.log.warning(f"    New range taken as the last of {len(rows)} Planned rows (before PLAN: "
                                 f"{self._rows_before}); its number reads {no or '?'}")

        if new_row is not None:
            try:
                new_row.scroll_into_view_if_needed(timeout=3000)   # inside the scrolling Planned grid
            except Exception:
                pass
            box = new_row.locator("div.x-grid3-row-checker, [class*='row-checker'], input[type='checkbox']").first
            if "x-grid3-row-selected" not in (new_row.get_attribute("class") or ""):   # a 2nd click would UNtick it
                box.click()
            if "selected" not in (new_row.get_attribute("class") or "") and not self._row_selected(1500):
                self.log.warning("Checkbox did not select the row - clicking the range cell")
                new_row.locator("td").nth(2).click()
        else:
            if before or len(self._planned_rows()) > 1:
                # Carton 2+: the first range belongs to an EARLIER carton. Editing it would overwrite that carton's weights.
                now = self._planned_rows()
                raise RuntimeError("Could not tell which range in the Planned grid is the new one "
                                   f"(earlier ranges: {', '.join(sorted(before)) or 'unreadable'}; Planned grid now has "
                                   f"{len(now)} row(s): {', '.join(n or '?' for n, _ in now)}) - stopped so no earlier carton is edited")
            self.log.warning("Could not tell the new range - ticking the first one (carton 1: it is the only range)")
            box = self.first_visible(RANGE_CHECK, timeout=15000)
            box.click()
            if not self._row_selected(2500):
                self.log.warning("Checkbox did not select the row - clicking the range number")
                self.first_visible(RANGE_CELL, timeout=5000).click()
                if not self._row_selected(2500):
                    raise RuntimeError("Could not select the range row in the Planned grid")

        self.log.info("13/23 Click EDIT")
        self.last_visible(EDIT_BTN, timeout=15000).click()
        self._pause(1000)
        self._settle("EDIT")

    def _row_selected(self, timeout: int) -> bool:
        for _ in range(int(timeout // 250) + 1):
            for frame in self.page.frames:
                try:
                    if frame.locator(SELECTED_ROW).count():
                        return True
                except Exception:
                    continue
            self.page.wait_for_timeout(250)
        return False

    # --- 14-19. Edit Packages popup: UOM, weights, tare ----------------------------------
    def _weights(self):
        """(net_net, net, gross, tare) as strings. Net Net = Net. tare = input gross - net (only used if the page\u0027s own gross is wrong)."""
        try:
            nw = Decimal(self.cfg.net_weight)
            nnw = nw  # Net Net Weight is always the same as Net Weight
            gw = Decimal(self.cfg.gross_weight)
        except InvalidOperation:
            raise RuntimeError("NET_WEIGHT / GROSS_WEIGHT must be numbers, e.g. 0.2 and 0.8")
        tare = gw - nw
        if tare <= 0:
            raise RuntimeError(f"Gross weight {gw} must be bigger than net weight {nw}")
        fmt = lambda d: format(d.normalize(), "f")
        return fmt(nnw), fmt(nw), fmt(gw), fmt(tare)

    _JS_CELL = """name => {
        const vw = innerWidth, vh = innerHeight;
        const snap = document.evaluate(`//*[normalize-space(text())='${name}']/ancestor::tr[1]/td[last()]`,
            document, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
        let best = null;
        for (let i = 0; i < snap.snapshotLength; i++) {
            const e = snap.snapshotItem(i), r = e.getBoundingClientRect();
            if (e.offsetParent !== null && getComputedStyle(e).visibility !== 'hidden' && r.width > 0 && r.height > 0
                && r.x + r.width / 2 >= 0 && r.x + r.width / 2 <= vw && r.y + r.height / 2 >= 0 && r.y + r.height / 2 <= vh)
                best = e;
        }
        return best;
    }"""

    _JS_WINDOWS = """() => {
        const vw = innerWidth, vh = innerHeight;
        return {vw, vh, wins: Array.from(document.querySelectorAll('.x-window')).map(w => {
            const r = w.getBoundingClientRect(), cs = getComputedStyle(w);
            const title = ((w.querySelector('.x-window-header-text') || {}).innerText || '').trim();
            const on = cs.visibility !== 'hidden' && cs.display !== 'none' && r.width > 0 && r.height > 0
                && r.x + r.width / 2 >= 0 && r.x + r.width / 2 <= vw && r.y + r.height / 2 >= 0 && r.y + r.height / 2 <= vh;
            const tab = Array.from(w.querySelectorAll('*')).some(e => e.children.length === 0
                && /Weights And Measures/i.test(e.innerText || '') && e.offsetParent !== null
                && e.getBoundingClientRect().width > 0 && e.getBoundingClientRect().x < vw);
            return {title, on, tab, x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width),
                    h: Math.round(r.height), z: cs.zIndex, cls: (w.className || '').slice(0, 60)};
        })};
    }"""

    def _windows(self) -> dict:
        """All Ext windows of the page with 'on' = centre is on screen. Nexus keeps the windows of earlier cartons in
        the page (parked off screen, but Playwright still calls them 'visible'), so 'visible' proves nothing."""
        for frame in self.page.frames:
            try:
                d = frame.evaluate(self._JS_WINDOWS)
                if d.get("wins"):
                    return d
            except Exception:
                continue
        return {"vw": 0, "vh": 0, "wins": []}

    def _edit_state(self):
        """(edit window on screen?, its 'Weights And Measures' tab showing?)"""
        on = [w for w in self._windows()["wins"] if re.fullmatch(r"(?i)edit packages", w["title"]) and w["on"]]
        return bool(on), any(w["tab"] for w in on)

    def _windows_diag(self) -> str:
        d = self._windows()
        rows = [f"'{w['title'] or '?'}' {'ON' if w['on'] else 'off'} at {w['x']},{w['y']} {w['w']}x{w['h']} z={w['z']}"
                for w in d["wins"]]
        return f"viewport {d['vw']}x{d['vh']} | windows: " + (" ; ".join(rows) or "none")

    def _wm_open(self, timeout_ms: int) -> bool:
        for _ in range(int(self._t(timeout_ms) // 250) + 1):
            if self._edit_state()[1]:
                return True
            self.page.wait_for_timeout(250)
        return False

    def _ensure_edit_window(self) -> None:
        """The Edit Packages window of THIS carton is open on screen. After a carton on the same page (no page reload)
        only an old hidden copy may exist and EDIT did not open a new one -> click EDIT again, up to 3 times."""
        for attempt in (1, 2, 3):
            for _ in range(int(40 * self._slow)):                # up to 10 s (x slow factor)
                if self._edit_state()[0]:
                    self._pause(500)
                    return
                self.page.wait_for_timeout(250)
            self.log.warning(f"    Edit Packages window is not on screen (try {attempt}/3) - {self._windows_diag()}")
            if attempt < 3:
                try:
                    self.last_visible(EDIT_BTN, timeout=5000).click()
                    self.log.info("    clicked EDIT again")
                except Exception as e:  # noqa: BLE001
                    self.log.warning(f"    EDIT click: {str(e).splitlines()[0][:120]}")
        raise RuntimeError("Edit Packages window never opened on screen. " + self._windows_diag())

    def _prop_cell(self, name: str):
        """Value cell of a row in the Edit panel's Name/Value grid: the LAST match whose centre is on screen
        (old hidden windows of earlier cartons are skipped). One JS call, so it is fast."""
        end = time.time() + self._t(15000) / 1000
        while time.time() < end:
            for frame in self.page.frames:
                try:
                    el = frame.evaluate_handle(self._JS_CELL, name).as_element()
                except Exception:
                    el = None
                if el is not None:
                    return el
            self.page.wait_for_timeout(250)
        raise RuntimeError(f"'{name}' cell not found on screen in the Edit Packages window. " + self._windows_diag())

    _JS_COVER = """e => { const r = e.getBoundingClientRect();
        const t = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
        return t ? (t.tagName + '.' + (t.className || '') + ' | ' + (t.innerText || '').trim().slice(0, 60)) : 'nothing at that point'; }"""

    def _wait_mask_gone(self, timeout_ms: int = 10000) -> None:
        """Only real loading masks (NOT .x-shadow: an open window always has one)."""
        end = time.time() + timeout_ms / 1000
        while time.time() < end and self._now([".ext-el-mask", ".x-mask", ".x-mask-msg"]):
            self.page.wait_for_timeout(200)

    def _click_prop_cell(self, name: str) -> None:
        """Click a value cell of the Edit panel. Short tries (8 s, not Playwright's 30 s) after a mask check; when a
        click fails the log names the element that covers the cell, so the real cause is visible."""
        last = None
        for attempt in (1, 2, 3):
            cell = self._prop_cell(name)
            try:
                cell.scroll_into_view_if_needed(timeout=3000)
                cell.click(timeout=self._t(8000))
                return
            except Exception as e:  # noqa: BLE001
                last = e
                try:
                    cover = cell.evaluate(self._JS_COVER)
                except Exception:
                    cover = "?"
                self.log.warning(f"    click '{name}' attempt {attempt}/3 failed: {str(e).splitlines()[0][:120]} "
                                 f"| on top of it: {cover}")
                self._pause(1000)
        raise RuntimeError(f"Could not click '{name}' in the Edit Packages window: {str(last).splitlines()[0][:200]}")

    def _set_prop(self, name: str, value: str) -> None:
        for attempt in range(2):
            if attempt:
                self._prop_cell(name).dblclick()
            else:
                self._click_prop_cell(name)
            self._pause(300)
            self.page.keyboard.press("Control+A")      # remove the old number
            self.page.keyboard.type(value, delay=40)
            self.page.keyboard.press("Enter")          # commit
            self._pause(500)
            shown = (self._prop_cell(name).inner_text() or "").strip()
            try:
                if Decimal(shown) == Decimal(value):
                    return
            except InvalidOperation:
                pass
        raise RuntimeError(f"{name}: tried to enter {value} but the grid shows {shown!r}")

    def _edit_weights(self) -> None:
        nnw, nw, gw, tare = self._weights()

        self.log.info("14/23 Open the Edit Packages window and expand the right panel (<<)")
        self._ensure_edit_window()
        if not self._wm_open(1500):
            for sel in EXPAND_PANEL:
                try:
                    self.first_visible([sel], timeout=1500).click()
                except RuntimeError:
                    continue
                if self._wm_open(3000):
                    break
            else:
                raise RuntimeError("Could not expand the right panel.\n" + self.dump_inputs())

        self.log.info("15/23 Weight UOM > Kilograms")
        self._click_prop_cell("Weight UOM")
        kg = re.compile(r"^\s*Kilograms\s*$", re.I)
        opt = self._find_option(kg, 1500)
        if opt is None:  # the list did not open by itself - use the arrow
            self.last_visible(TRIGGER, timeout=5000).click()
            opt = self._find_option(kg, 4000)
        if opt is None:
            raise RuntimeError("'Kilograms' not found in the Weight UOM list")
        opt.click()
        self._pause(500)

        self.log.info(f"16/23 Net Net Weight = {nnw}")
        self._set_prop("Net Net Weight", nnw)
        self.log.info(f"17/23 Net Weight = {nw}")
        self._set_prop("Net Weight", nw)
        # Gross Weight is NEVER typed. The page calculates it (and Tare Weight) from the net weights.
        self.log.info(f"18/23 Read Gross Weight calculated by the page (input GW = {gw})")
        shown_gw = self._read_gross()
        shown_tare = self._read_prop("Tare Weight")
        self.log.info(f"    Page shows: Gross Weight = {shown_gw or '(empty)'}, Tare Weight = {shown_tare or '(empty)'}")

        if self._same(shown_gw, gw):
            self.log.info("19/23 Gross Weight matches the input - Tare Weight left as is")
        else:
            self.log.warning(f"Gross Weight {shown_gw!r} does not match input {gw} - correcting Tare Weight")
            self.log.info(f"19/23 Tare Weight = {tare}  (input GW {gw} - net {nw})")
            self._set_prop("Tare Weight", tare)
            shown_gw = self._read_gross()
            if not self._same(shown_gw, gw):
                raise RuntimeError(
                    f"Gross Weight shows {shown_gw!r} after setting Tare Weight {tare}; expected {gw}")
            self.log.info(f"    Gross Weight is now {shown_gw} - matches the input")

        self.log.info("20/23 Click Apply To All")
        self.last_visible(APPLY_ALL, timeout=15000).click()
        self._pause(1000)
        self._settle("Apply To All")

        self.log.info("21/23 Click UPDATE")
        self.last_visible(UPDATE_BTN, timeout=15000).click()
        self._pause(1000)
        try:  # the Edit Packages window should close after UPDATE
            self.page.locator(EDIT_POPUP[0]).first.wait_for(state="hidden", timeout=self._t(20000))
        except Exception:
            self.log.warning("'Edit Packages' window is still open after UPDATE - check the page")
        self._settle("UPDATE")

    def _now(self, selectors) -> bool:
        """Instant check (no waiting, never raises): is any of these selectors visible right now?"""
        for frame in self.page.frames:
            for sel in selectors:
                try:
                    loc = frame.locator(sel)
                    for i in range(min(loc.count(), 10)):
                        if loc.nth(i).is_visible():
                            return True
                except Exception:
                    continue
        return False

    def _order_selection_loaded(self, timeout_ms: int) -> bool:
        """True once the Order Selection page is showing (its Search / Add Orders buttons or the Order(s) box)."""
        import time as _t
        end = _t.time() + timeout_ms / 1000
        while _t.time() < end:
            self.ensure_active()
            if self._now(ORDER_PAGE_READY):
                return True
            self._pause(300)
        return False

    def _wait_no_mask(self, timeout_ms: int = 8000) -> None:
        """After UPDATE a 'please wait' / modal mask can still cover the page and swallow clicks."""
        mask = [".ext-el-mask", ".x-mask", ".x-mask-msg", ".x-shadow", "[class*='loading-mask' i]"]
        import time as _t
        end = _t.time() + timeout_ms / 1000
        while _t.time() < end and self._now(mask):
            self.page.wait_for_timeout(200)

    def _order_links(self) -> list:
        """Every visible element that can be the left-menu 'Order Selection' link (best candidate first)."""
        sels = [
            "a:has-text('Order Selection')",
            "a[onclick*='rderSelection' i]", "a[href*='rderSelection' i]",
        ] + ORDER_SELECTION_LINK
        out, seen = [], set()
        for frame in self.page.frames:
            for sel in sels:
                try:
                    loc = frame.locator(sel)
                    for i in range(min(loc.count(), 8)):
                        el = loc.nth(i)
                        if not el.is_visible():
                            continue
                        box = el.bounding_box() or {}
                        key = (round(box.get("x", 0)), round(box.get("y", 0)))
                        if key in seen:
                            continue
                        seen.add(key)
                        out.append(el)
                except Exception:
                    continue
        return out

    _JS_RUN_LINK = """e => {
        const a = e.closest('a') || e;
        const oc = a.getAttribute('onclick') || '', h = a.getAttribute('href') || '';
        if (oc) { (new Function(oc)).call(a); }
        else if (/^javascript:/i.test(h)) { (new Function(h.replace(/^javascript:/i, ''))).call(a); }
        else if (h && h !== '#') { window.location.href = a.href; }
        else { a.click(); }
    }"""

    def _go_order_selection(self) -> None:
        """Left menu > Order Selection, then WAIT until that page has really loaded (also how the carton loop
        goes back). Never waits for 'navigation to finish' (that timed out after 30 s). If the page does not
        change it tries every candidate element with 4 ways of clicking, then the bottom 'Back' button."""
        self.log.info("22/23 Click Order Selection (left menu)")
        if self._now(ORDER_PAGE_READY):  # already there
            return
        self._wait_no_mask()
        self._pause(300)

        cands = []
        for _ in range(30):  # menu may still be rendering
            cands = self._order_links()
            if cands:
                break
            self._pause(500)
        if not cands:
            raise RuntimeError("Order Selection link not found in the left menu.\n" + self.dump_inputs())

        def say(el) -> str:
            try:
                return el.evaluate("e => e.tagName + ' | href=' + (e.getAttribute('href')||'') + ' | onclick=' + "
                                   "(e.getAttribute('onclick')||'') + ' | ' + e.outerHTML.slice(0, 90)")
            except Exception:
                return "?"

        # Nexus can be slow: after the click wait (polling) until the Order Selection page really shows up.
        # PACKING_PAGE_WAIT_S = seconds to wait after the FIRST click (default 90) - the page is not clicked again meanwhile.
        try:
            wait_ms = max(10, int(float(os.getenv("PACKING_PAGE_WAIT_S", "90")))) * 1000
        except ValueError:
            wait_ms = 90000
        first = True
        for ci, link in enumerate(cands[:2], 1):          # no endless retrying: 2 candidates x 2 ways of clicking
            self.log.info(f"    link candidate {ci}/{min(len(cands), 2)}: {say(link)}")
            for method in ("click", "js"):
                try:
                    link.scroll_into_view_if_needed(timeout=3000)
                    if method == "click":
                        link.click(no_wait_after=True, timeout=8000)
                    elif method == "force":
                        link.click(force=True, no_wait_after=True, timeout=8000)
                    elif method == "js":
                        link.evaluate(self._JS_RUN_LINK)
                    else:
                        box = link.bounding_box()
                        if not box:
                            continue
                        self.page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                except Exception as e:  # noqa: BLE001
                    self.log.warning(f"    {method}: {str(e).splitlines()[0][:150]}")
                    continue
                if self._order_selection_loaded(wait_ms if first else min(wait_ms, 30000)):
                    self._pause(500)
                    self.log.info(f"    Order Selection page loaded ({method})")
                    return
                first = False
                self.log.warning(f"    page did not change after {method}")

        self.log.warning("Left menu did not work - trying the Back button")
        try:
            self.last_visible(_btn("Back"), timeout=5000).click(no_wait_after=True)
            if self._order_selection_loaded(wait_ms):
                self._pause(500)
                self.log.info("    Order Selection page loaded (Back button)")
                return
        except Exception as e:  # noqa: BLE001
            self.log.warning(f"    Back button: {str(e).splitlines()[0][:150]}")
        info = []
        for fr in self.page.frames:
            try:
                info.append(f"{fr.url[-70:]} jumpToStep={fr.evaluate('typeof jumpToStep')}")
            except Exception:
                info.append(f"{fr.url[-70:]} (not readable)")
        raise RuntimeError("Could not open Order Selection (left menu and Back button did nothing). "
                           f"Page: {self.page.url[-90:]} | frames: {' ; '.join(info)[:400]}")

    def _click_preview(self):
        self.log.info("23/23 Click Preview")
        btn = self.last_visible(PREVIEW_BTN, timeout=20000)
        btn.scroll_into_view_if_needed()
        before = set(self.page.context.pages)
        btn.click()
        self._pause(1000)
        new = [pg for pg in self.page.context.pages if pg not in before]
        if new:  # Preview opened in a new tab - follow it
            target = new[-1]
            target.bring_to_front()
            target.wait_for_load_state("domcontentloaded")
            self.log.info("Preview opened in a new tab - switched to it")
            return target
        self.page.wait_for_load_state("domcontentloaded")
        return None

    def _read_prop(self, name: str) -> str:
        return (self._prop_cell(name).inner_text() or "").strip()

    def _read_gross(self, timeout: int = 4000) -> str:
        """Read Gross Weight, waiting a moment for the page to finish calculating it."""
        shown = ""
        for _ in range(int(self._t(timeout) // 250) + 1):
            shown = self._read_prop("Gross Weight")
            try:
                Decimal(shown)
                self.page.wait_for_timeout(400)          # let it settle
                return self._read_prop("Gross Weight")
            except InvalidOperation:
                self.page.wait_for_timeout(250)
        return shown

    @staticmethod
    def _same(a: str, b: str) -> bool:
        try:
            return Decimal(a) == Decimal(b)
        except InvalidOperation:
            return False

    def _visible(self, selectors, timeout: int) -> bool:
        try:
            self.first_visible(selectors, timeout=timeout)
            return True
        except RuntimeError:
            return False
