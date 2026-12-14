import re
from steps.navigate import NavigateToPackingPlanStep, APPLICATIONS, _txt

ORDERS_MENU = _txt("Orders") + [
    'role=link[name="Orders"s]',                       # accessible name, exact, case-sensitive
    'role=menuitem[name="Orders"s]',
    "text='Orders'",                                   # whole-text match
    # first link under the SOURCING column heading (case-insensitive)
    "xpath=//*[translate(normalize-space(text()),'sourcing','SOURCING')='SOURCING']/following::a[1]",
]
TEXTBOX = "[not(@type) or @type='text' or @type='search']"   # real text boxes only (not buttons)
ORDER_BOX = [
    "input[name='order' i]:not([type='button']):not([type='submit']):not([type='hidden'])",
    "input[id='order' i]:not([type='button']):not([type='submit']):not([type='hidden'])",
    f"xpath=//*[normalize-space(text())='Order']/following::input{TEXTBOX}[1]",
    f"xpath=//*[normalize-space(text())='Search Orders']/following::input{TEXTBOX}[1]",
    "input[name*='order' i]:not([type='button']):not([type='submit']):not([type='hidden']):not([type='checkbox'])",
]
APPLY_BTN = [
    "button:text-is('Apply')", "input[value='Apply' i]", "a:text-is('Apply')",
    "[role='button']:text-is('Apply')", ":text-is('Apply')",
]

HEADING = "Plans & Shipments"
_COL = "//*[normalize-space(text())='Plan/Shipment']/following::"          # column header
_HEAD = f"//*[contains(normalize-space(text()),'{HEADING}')]/following::"  # section heading
_TWELVE = ("a[string-length(normalize-space(.))=12 and "
           "translate(normalize-space(.),'0123456789','')=''][1]")


def _plan_selectors(plan_no: str = "") -> list[str]:
    """Plan/Shipment links. All of them are anchored to the Plan/Shipment column header or the
    'Plans & Shipments' heading, which only exist on the Order Folder page (so a link on the
    previous results page can never match)."""
    sels = []
    if plan_no:  # a specific plan was requested
        sels.append(f"xpath=//a[normalize-space(.)='{plan_no}']")
    sels += [
        f"xpath={_COL}td[normalize-space(.)='New'][1]/ancestor::tr[1]//a[1]",   # first New plan
        f"xpath={_HEAD}td[normalize-space(.)='New'][1]/ancestor::tr[1]//a[1]",
        f"xpath={_COL}{_TWELVE}",                                               # first plan number
        f"xpath={_HEAD}{_TWELVE}",
    ]
    return sels


ADD_REMOVE = [
    "button:text-is('Add/Remove')", "input[value='Add/Remove' i]",
    "a:text-is('Add/Remove')", "[role='button']:text-is('Add/Remove')",
    ":text-is('Add/Remove')",
]


def _icon_selectors(po: str) -> list[str]:
    row = f"tr:has(a:text-is('{po}')), [role='row']:has(a:text-is('{po}'))"
    cells = "td:first-child, [role='gridcell']:first-child, [role='cell']:first-child"
    return [
        f"tr:has(a:text-is('{po}')) input[type='image']",
        f"tr:has(a:text-is('{po}')) td:first-child img",
        f"tr:has(a:text-is('{po}')) [title*='search' i], tr:has(a:text-is('{po}')) [title*='open' i], "
        f"tr:has(a:text-is('{po}')) [title*='view' i]",
        f"tr:has(a:text-is('{po}')) td:first-child a",
        f"tr:has(a:text-is('{po}')) td:first-child button",
        f"tr:has(a:text-is('{po}')) td:first-child img",
        f"tr:has(a:text-is('{po}')) td:first-child svg",
        f"tr:has(a:text-is('{po}')) td:first-child [class*='icon' i]",
        f"tr:has(a:text-is('{po}')) td:first-child *",
        f"[role='row']:has(a:text-is('{po}')) [role='gridcell']:first-child *",
        f"xpath=//a[normalize-space(text())='{po}']/ancestor::*[self::tr or @role='row'][1]"
        f"//*[self::a or self::button or self::img or self::i or self::svg][1]",
        f"tr:has(a:text-is('{po}')) td:first-child",
    ]


class FindOrderStep(NavigateToPackingPlanStep):
    """Applications > Orders > PO > Apply > row icon > Plan/Shipment number > Add/Remove."""
    def click_follow(self, loc, wait_ms: int = 1000):
        """Click, wait, and return the new Page if the click opened a new tab (else None)."""
        before = set(self.page.context.pages)
        loc.click()
        self.page.wait_for_timeout(wait_ms)
        new = [p for p in self.page.context.pages if p not in before]
        if new:
            target = new[-1]
            target.bring_to_front()
            target.wait_for_load_state("domcontentloaded")
            self.log.info("Opened in a new tab - switched to it")
            return target
        self.page.wait_for_load_state("domcontentloaded")
        return None

    def _folder_loaded(self, timeout: int = 5000) -> bool:
        """True once the Order Folder page is showing (plan table or 'Order Folder' breadcrumb)."""
        try:
            self.first_visible(
                _plan_selectors(self.cfg.plan_number) + [":text-matches('Order Folder', 'i')"],
                timeout=timeout)
            return True
        except RuntimeError:
            return False

    def _open_folder(self, po: str) -> None:
        """Click the folder/search icon on the order row and CONFIRM the Order Folder opened.
        Tries every candidate element with three click methods until the page really changes."""
        tried = 0
        for sel in _icon_selectors(po):
            for frame in list(self.page.frames):
                try:
                    loc = frame.locator(sel)
                    count = min(loc.count(), 6)
                except Exception:
                    continue
                for i in range(count):
                    el = loc.nth(i)
                    try:
                        if not el.is_visible():
                            continue
                        tried += 1
                        el.scroll_into_view_if_needed()
                        # 1) normal click (follows a new tab if one opens)
                        new = self.click_follow(el, wait_ms=500)
                        if new:
                            self.page = new
                        if self._folder_loaded(4000):
                            self.log.info(f"    icon worked: {sel[:70]}")
                            return
                        # 2) JS click event, 3) real mouse click at the element's centre
                        for method in ("dispatch", "mouse"):
                            if method == "dispatch":
                                el.dispatch_event("click")
                            else:
                                box = el.bounding_box()
                                if not box:
                                    continue
                                self.page.mouse.click(box["x"] + box["width"] / 2,
                                                      box["y"] + box["height"] / 2)
                            if self._folder_loaded(3000):
                                self.log.info(f"    icon worked ({method}): {sel[:70]}")
                                return
                    except Exception:
                        continue
        raise RuntimeError(
            f"Clicked {tried} possible icon element(s) but the Order Folder did not open.\n"
            f"{self.dump_inputs()}")

    name = "Step 2 - Find order (Orders > PO > Apply > icon > Plan/Shipment > Add/Remove)"
    stop_at_plan = False   # main.py sets True for the validate flow: stop on the plan page, no Add/Remove (7/7 = Validate > Approve)

    def _to_order_folder(self, po: str) -> None:
        """Steps 1-5: Applications > Orders > PO > Apply > row icon -> the Order Folder page of the PO is open."""
        page = self.page
        page.wait_for_load_state("domcontentloaded")

        self.log.info("1/7 Click Applications")
        apps = self.first_visible(APPLICATIONS, timeout=15000)
        apps.click()

        self.log.info("2/7 Click Orders")
        self._wait_menu_item(apps, ORDERS_MENU).click()
        page.wait_for_load_state("domcontentloaded")

        self.log.info(f"3/7 Enter PO number in Order box: {po}")
        box = self.first_visible(ORDER_BOX, timeout=20000)
        box.click()
        box.fill("")
        box.fill(po)
        if box.input_value().strip() != po:
            raise RuntimeError(f"PO not entered correctly (box holds: {box.input_value()!r})")

        self.log.info("4/7 Click Apply")
        with self.timed("search"):  # Apply clicked -> the PO shows in the results
            self.first_visible(APPLY_BTN, timeout=10000).click()
            try:
                self.first_visible([f"a:text-is('{po}')", f":text-is('{po}')"], timeout=25000)
            except RuntimeError:
                raise RuntimeError(f"No order found for PO {po}")
        page.wait_for_timeout(1000)

        self.log.info("5/7 Click search icon on the order row")
        with self.timed("open_folder"):  # icon clicked -> Order Folder page open
            self._open_folder(po)

    def run(self):
        pos = [p for p in re.split(r"[,\s;]+", self.cfg.po_number) if p]
        if not pos:
            raise RuntimeError("No PO number. Set PO_NUMBER in .env or run: py main.py --po 4502361398")
        po = pos[0]
        if len(pos) > 1:
            self.log.warning(f"Orders search takes one PO at a time - using {po}")
        self._to_order_folder(po)

        self.log.info("6/7 Click Plan/Shipment number")
        # Polls until the Order Folder page's plan table shows up (up to 40 s).
        with self.timed("plan_table"):
            link = self.first_visible(_plan_selectors(self.cfg.plan_number), timeout=40000)
        self.log.info(f"    Plan/Shipment: {(link.inner_text() or '').strip()}")
        new_tab = self.click_follow(link)
        if new_tab:
            self.page = new_tab

        if self.stop_at_plan:
            self.page.wait_for_load_state("domcontentloaded")
            self.log.info("7/7 Plan opened - next: Validate > Approve (no Add/Remove)")
            self.log.info("[bold green]Packing Plan opened[/bold green]")
            return self.page

        self.log.info("7/7 Click Add/Remove")
        with self.timed("add_remove"):
            btn = self.last_visible(ADD_REMOVE, timeout=25000)
            btn.scroll_into_view_if_needed()
            self.page.wait_for_timeout(500)
            new_tab = self.click_follow(btn)
        if new_tab:
            self.page = new_tab
        self.log.info("[bold green]Add/Remove opened[/bold green]")
        return self.page
