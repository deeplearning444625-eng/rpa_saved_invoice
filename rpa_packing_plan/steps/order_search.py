import json
import os
import re
import time
from pathlib import Path
from core.gateway import refresh_if_gateway_error
from core.step import Step

PO_BATCH = max(1, int(os.getenv("PO_BATCH", "4") or 4))  # POs searched per round ...
PO_LARGE_AFTER = max(1, int(os.getenv("PO_LARGE_AFTER", "100") or 100))  # ... for the first 100 POs of an invoice
PO_BATCH_LARGE = max(1, int(os.getenv("PO_BATCH_LARGE", "2") or 2))      # ... then only 2 per round (list gets slow)
SEARCH_WAIT_S = max(30, int(os.getenv("SEARCH_WAIT_S", "600") or 600))  # wait for a Search result up to this long: 600 s = 10 min (was 60 s; .env SEARCH_WAIT_S overrides)


def plan_batches(pos: list[str], already: int = 0) -> list[list[str]]:
    """Split `pos` into search rounds. `already` = POs of this invoice that are selected already (earlier cartons).
    PO 1-100 of the invoice: 4 per round (a round never crosses PO 100); PO 101 and later: 2 per round."""
    out, i, done = [], 0, already
    while i < len(pos):
        size = min(PO_BATCH, PO_LARGE_AFTER - done) if done < PO_LARGE_AFTER else PO_BATCH_LARGE
        out.append(pos[i:i + size])
        i += size
        done += size
    return out

ORDER_BOX = [
    "textarea[name*='order' i]", "textarea[id*='order' i]",
    "xpath=//*[normalize-space(text())='Order(s)']/following::textarea[1]",
    "xpath=//*[normalize-space(text())='Order(s)']/following::input[1]",
    "role=textbox[name=/order/i]",
    "textarea",
]
SEARCH_BTN = [
    "button:text-is('Search')", "input[type='submit'][value='Search' i]",
    "input[type='button'][value='Search' i]", "a:text-is('Search')",
    "[role='button']:text-is('Search')",
    ":text-is('Search') >> nth=-1",
]
SELECT_ALL = [
    "a:text-is('Select All')", "span:text-is('Select All')",
    "button:text-is('Select All')", ":text-is('Select All')",
]
ADD_ORDERS = [
    "button:text-is('Add Orders')", "input[value='Add Orders' i]",
    "a:text-is('Add Orders')", "[role='button']:text-is('Add Orders')",
    ":text-is('Add Orders')",
]
NEXT_BTN = [
    "button:text-is('Next')", "input[value='Next' i]",
    "a:text-is('Next')", "[role='button']:text-is('Next')",
    ":text-is('Next')",
]
SELECTED_ORDERS = [":text-is('Selected Orders To Ship')", ":text-matches('Selected Orders To Ship', 'i')"]
ORDER_SELECTION_PAGE = [":text-matches('Order Selection', 'i')"]
NO_RESULTS = [":text-matches('Viewing 0|No (orders|results|records)', 'i')"]
ROW_CHECKBOX = ["table input[type='checkbox']", "input[type='checkbox']"]


def _po_list(text: str) -> list[str]:
    """PO numbers from a comma / space / newline separated string (duplicates removed, order kept)."""
    return list(dict.fromkeys(p for p in re.split(r"[,\s;]+", text or "") if p))


class OrderSelectionStep(Step):
    """Everything on the 'Packing Plan - Order Selection' page.

    POs are searched in BATCHES (default 4 per search, env PO_BATCH) because a long list in the
    Order(s) box makes Search very slow and the click times out:
        loop: take next 4 POs > Order(s) box > Search > wait for results > Select All > Add Orders
        then once, after the last batch: Next > Next

    ONE CARTON AT A TIME: in the invoice flow only the POs of ONE carton are searched here
    (carton 1 when main.py runs this step; InvoicePackingStep sets `.pos` for the next cartons),
    so POs of different cartons are never mixed.
    """
    name = "Step 3 - Order selection (carton POs: 4 PO > Search > Select All > Add Orders, loop > Next > Next)"
    pos: list[str] | None = None  # set by the caller to search a specific list (one carton)
    selected_before: int = 0      # POs of earlier cartons of this invoice that are already selected

    def _target_pos(self) -> list[str]:
        if self.pos:
            return list(dict.fromkeys(self.pos))
        cf = getattr(self.cfg, "cartons_file", "")
        if cf:  # invoice flow: this step belongs to carton 1 only
            try:
                first = [p for p in json.loads(Path(cf).read_text("utf-8"))[0]["pos"] if p]
                if first:
                    self.log.info(f"Invoice flow: searching only the POs of carton 1 ({len(first)} PO)")
                    return list(dict.fromkeys(first))
            except Exception as e:  # noqa: BLE001
                self.log.warning(f"Could not read carton 1 from {cf} ({e}) - using PO_NUMBER")
        return _po_list(self.cfg.po_number)

    def run(self):
        pos = self._expected = self._target_pos()
        if not pos:
            raise RuntimeError("No PO number. Set PO_NUMBER in .env or run: py main.py --po 4502361398")
        batches = plan_batches(pos, self.selected_before)
        self.log.info(f"{len(pos)} PO in {len(batches)} batch(es): {PO_BATCH} per search up to PO {PO_LARGE_AFTER} of the "
                      f"invoice, {PO_BATCH_LARGE} per search after ({self.selected_before} PO already selected)")

        with self.timed("order_selection"):
            for n, batch in enumerate(batches, 1):
                self.log.info(f"[bold]--- PO batch {n}/{len(batches)}: {', '.join(batch)} ---[/bold]")
                self._enter_po(batch)
                self._search(batch)
                self._select_all(batch)
                self._add_orders(batch)
            self._next()
            self._next_on_details()
        return None

    # --- helpers ------------------------------------------------------------------------
    def _visible(self, selectors: list[str]) -> bool:
        """Quick check (no waiting, no exception): is any of these visible in the page or its frames?"""
        for frame in self.page.frames:
            for sel in selectors:
                try:
                    loc = frame.locator(sel)
                    for i in range(min(loc.count(), 20)):
                        if loc.nth(i).is_visible():
                            return True
                except Exception:
                    continue
        return False

    def _wait_order_box(self, timeout_s: int = 90):
        """The Order Selection page reloads after Search / Add Orders, and with many orders already selected
        (43 in your screenshot) it can take much longer than the old 20 s. Wait for the Order(s) box up to
        timeout_s; if Nexus shows Bad gateway meanwhile, refresh; if it never comes, say what the page shows."""
        end = time.time() + timeout_s
        while time.time() < end:
            try:
                self.ensure_active()
            except Exception:
                pass
            if self._visible(ORDER_BOX):
                return self.first_visible(ORDER_BOX, timeout=5000)
            refresh_if_gateway_error(self.page, self.log)   # Bad gateway? refresh, otherwise skipped
            self.page.wait_for_timeout(500)
        raise RuntimeError(
            f"Order(s) box did not show within {timeout_s}s (slow page or wrong page). "
            f"URL: {self.page.url} | Page says: {self.page_text()}"
        )

    @staticmethod
    def _po_sel(po: str) -> str:
        # not the Order(s) text box / dropdown options: they can hold the PO text too
        return f":text-is('{po}'):not(textarea):not(option)"

    # 1. up to 4 PO numbers in the Order(s) box
    def _enter_po(self, batch: list[str]) -> None:
        value = "\n".join(batch)  # one PO per line
        self.log.info(f"1/4 Enter PO number: {', '.join(batch)}")
        box = self._wait_order_box()
        box.click()
        box.fill("")
        box.fill(value)
        got = re.sub(r"\s+", "", box.input_value())
        if got != re.sub(r"\s+", "", value):
            raise RuntimeError(f"PO number not entered correctly (box holds: {box.input_value()!r})")

    def _click_search(self) -> None:
        self.first_visible(SEARCH_BTN, timeout=10000).click(no_wait_after=True)
        self.page.wait_for_timeout(800)

    # 2. Search, then WAIT until this batch's results really show (slow Nexus: up to SEARCH_WAIT_S, default 600 s)
    def _search(self, batch: list[str]) -> None:
        self.log.info(f"2/4 Click Search, wait for the result (up to {SEARCH_WAIT_S} s)")
        self._click_search()

        sels = [self._po_sel(po) for po in batch]
        start = time.time()
        empty_since = None
        reclicked = False
        last_note = 0
        while time.time() - start < SEARCH_WAIT_S:
            self.ensure_active()
            if self._visible(sels):
                break
            if refresh_if_gateway_error(self.page, self.log):  # Bad gateway: the page was refreshed, search again
                self.log.warning("Bad gateway cleared - entering the PO numbers and searching again")
                self._enter_po(batch)
                self._click_search()
                start = time.time()
                reclicked = False
                last_note = 0
                continue
            if self._visible(NO_RESULTS):  # only believe it if it stays for a moment (could be stale text)
                empty_since = empty_since or time.time()
                if time.time() - empty_since > 2:
                    raise RuntimeError(f"No orders found for PO {', '.join(batch)}")
            else:
                empty_since = None
            elapsed = int(time.time() - start)
            if not reclicked and elapsed > 90:  # nothing after 90 s: the click may have been lost - click Search once more
                reclicked = True
                self.log.warning("No result after 90 s - clicking Search once more")
                try:
                    self._click_search()
                except Exception:
                    pass
            if elapsed - last_note >= 20:
                last_note = elapsed
                self.log.info(f"    still waiting for the search result ({elapsed} s) ...")
            self.page.wait_for_timeout(400)
        else:
            raise RuntimeError(
                f"Search result did not show for PO {', '.join(batch)} within {SEARCH_WAIT_S} s. "
                f"URL: {self.page.url} | Page says: {self.page_text()}")

        self.page.wait_for_timeout(500)
        missing = [po for po in batch if not self._visible([self._po_sel(po)])]
        if missing:
            self.log.warning(f"PO not in the search result: {', '.join(missing)}")

    # 3. Select All
    def _select_all(self, batch: list[str]) -> None:
        self.log.info("3/4 Tick Select All")
        try:
            sel_all = self.first_visible(SELECT_ALL, timeout=25000)
        except RuntimeError:
            if self.find_any(NO_RESULTS) is not None:
                raise RuntimeError(f"No orders found for PO {', '.join(batch)}")
            raise
        sel_all.click()
        self.page.wait_for_timeout(500)
        # Make sure the row checkbox really got ticked; tick directly if not.
        try:
            box = self.first_visible(ROW_CHECKBOX, timeout=3000)
            if not box.is_checked():
                self.log.warning("Select All did not tick the row - ticking checkbox directly")
                box.check()
        except RuntimeError:
            pass

    # 4. Add Orders (bottom button), wait until the page has taken them
    def _add_orders(self, batch: list[str]) -> None:
        self.log.info("4/4 Click Add Orders")
        self.last_visible(ADD_ORDERS, timeout=10000).click(no_wait_after=True)
        self.page.wait_for_timeout(800)
        try:
            self.page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        self.page.wait_for_timeout(1000)
        self._wait_order_box()  # page is ready for the next search / Next (waits up to 90 s, was 20 s)
        self.log.info(f"    added {len(batch)} PO")

    # 5. Next
    def _next(self) -> None:
        self.log.info("Click Next (order selection page)")
        btn = self.last_visible(NEXT_BTN, timeout=20000)
        btn.scroll_into_view_if_needed()
        btn.click()
        self.page.wait_for_load_state("domcontentloaded")
        self.page.wait_for_timeout(1000)
        self.log.info("moved to the plan details page")

    # 6. Details page (Selected Orders To Ship) -> Next
    def _next_on_details(self) -> None:
        self.log.info("Details page: check selected PO, click Next")
        self.first_visible(SELECTED_ORDERS, timeout=25000)  # new page has loaded
        for po in getattr(self, "_expected", None) or _po_list(self.cfg.po_number):
            if self.find_any([f"a:text-is('{po}')", f":text-is('{po}')"]) is None:
                self.log.warning(f"PO {po} not listed under Selected Orders To Ship")
        self.page.wait_for_timeout(1000)
        btn = self.last_visible(NEXT_BTN, timeout=20000)
        btn.scroll_into_view_if_needed()
        btn.click()
        self.page.wait_for_load_state("domcontentloaded")
        self.page.wait_for_timeout(1000)
        self.log.info("[bold green]Order selection done - moved to next page[/bold green]")


class NextNextStep(OrderSelectionStep):
    """After Add/Remove: skip PO > Search > Select All > Add Orders, go straight to Next > Next."""
    name = "Step 3 - Next > Next"

    def run(self):
        self.log.info("Wait for the Order Selection page")
        self.first_visible(ORDER_SELECTION_PAGE, timeout=30000)  # make sure Add/Remove has loaded
        self.page.wait_for_timeout(1000)
        self._next()
        self._next_on_details()
        return None
