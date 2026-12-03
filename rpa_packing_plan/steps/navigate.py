from core.step import Step


def _txt(pattern: str, exact: bool = True) -> list[str]:
    """Selectors for an element whose text matches the regex `pattern` (case-insensitive)."""
    rx = f"^[^a-zA-Z]*{pattern}[^a-zA-Z]*$" if exact else pattern  # tolerant of spaces/newlines/tabs
    return [
        f"a:text-matches('{rx}', 'i')",
        f"[role='menuitem']:text-matches('{rx}', 'i')",
        f"li:text-matches('{rx}', 'i')",
        f"span:text-matches('{rx}', 'i')",
        f":text-matches('{rx}', 'i')",
    ]


APPLICATIONS = _txt("Applications")
PSS = _txt("Print.{0,3}Scan.{0,3}Ship", exact=False)  # tolerant of dash type / spacing / icons
CREATE_PLAN = _txt("Create.{1,3}Packing.{1,3}Plan", exact=False)


class NavigateToPackingPlanStep(Step):
    name = "Step 2 - Applications > Print-Scan-Ship > Create Packing Plan"

    def run(self):
        page = self.page
        page.wait_for_load_state("domcontentloaded")

        self.log.info("1/3 Click Applications")
        apps = self.first_visible(APPLICATIONS, timeout=15000)
        apps.click()

        self.log.info("2/3 Click Print-Scan-Ship")
        pss = self._wait_menu_item(apps, PSS)
        pss.click()
        page.wait_for_load_state("domcontentloaded")

        self.log.info("3/3 Click Create Packing Plan")
        link = self.first_visible(CREATE_PLAN, timeout=20000)

        # The link may open in the same tab or in a new tab/window - handle both.
        before = set(page.context.pages)
        link.click()
        page.wait_for_timeout(1000)  # "wait a second"
        new = [p for p in page.context.pages if p not in before]
        if new:
            target = new[-1]
            target.bring_to_front()
            target.wait_for_load_state("domcontentloaded")
            self.log.info("Create Packing Plan opened in a new tab - switched to it")
            self.log.info("[bold green]Create Packing Plan opened[/bold green]")
            return target

        page.wait_for_load_state("domcontentloaded")
        page.wait_for_timeout(1000)
        self.log.info("[bold green]Create Packing Plan opened[/bold green]")
        return None

    def _wait_menu_item(self, parent, selectors):
        """Open the dropdown reliably: wait -> hover -> re-click -> force-click hidden item."""
        try:
            return self.first_visible(selectors, timeout=4000)
        except RuntimeError:
            pass
        self.log.warning("Menu not open - hovering Applications")
        parent.hover()
        try:
            return self.first_visible(selectors, timeout=4000)
        except RuntimeError:
            pass
        self.log.warning("Still not visible - clicking Applications again")
        parent.click()
        try:
            return self.first_visible(selectors, timeout=4000)
        except RuntimeError:
            pass
        hidden = self.find_any(selectors)
        if hidden is not None:
            self.log.warning("Item exists but is not 'visible' - forcing click")
            return _ForceClick(hidden)
        return self.first_visible(selectors, timeout=1000)  # raises with a debug dump


class _ForceClick:
    """Wraps a locator so .click() dispatches the click event directly."""
    def __init__(self, loc):
        self.loc = loc

    def click(self):
        self.loc.dispatch_event("click")
