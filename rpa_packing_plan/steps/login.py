from core.step import Step
from core.gateway import refresh_if_gateway_error
from steps.navigate import APPLICATIONS

USER_SEL = [
    "input[placeholder='Username' i]", "input[placeholder*='user' i]",
    "input[aria-label*='user' i]", "input[name*='user' i]", "input[id*='user' i]",
    "role=textbox[name=/user/i]",
    # structural fallback: first visible text-like box in the form that holds the password box
    "form:has(input[type='password']) input:not([type='password']):not([type='hidden'])"
    ":not([type='checkbox']):not([type='submit']):not([type='button']):not([type='radio'])",
]
PASS_SEL = ["input[placeholder='Password']", "input[type='password']"]
CODE_SEL = ["input[placeholder*='Access Code']", "input[name*='access' i]"]
BTN_SEL = [
    "button:text-is('Log In')", "input[value='Log In' i]",
    "a:text-is('Log In')", "[role='button']:text-is('Log In')",
    "form:has(input[type='password']) :text-is('Log In') >> nth=-1",
    "xpath=(//*[normalize-space(text())='Log In'])[last()]",
    "button:has-text('Log In'):not(:has-text('SSO'))",
]
ERR_SEL = "[class*='error' i]:visible, [role='alert']:visible"


class LoginStep(Step):
    name = "Step 1 - Login"

    def run(self) -> None:
        p, cfg = self.page, self.cfg
        # Start from the Nexus home page (like a person does), NOT the PackingManifest.jsp deep link:
        # Nexus answers the deep link with 500 / ERR_ABORTED. Later steps reach Packing Plan via the menu.
        self._goto_safe(self._home_url())
        self._recover_from_error_page()

        # Session timed out? Nexus shows a "Re-Activate" page (it also has a password box,
        # so handle it before the normal login check).
        if self.ensure_active():
            p.wait_for_load_state("networkidle")

        # Saved session still valid? -> skip login. Returns the moment the page shows the top menu.
        state = self._page_state()
        if state == "unknown":  # neither the login form nor the Nexus menu: a check / error / blocked page
            raise RuntimeError(
                "Login failed: this is neither the Nexus login form nor the Nexus top menu. "
                f"URL: {p.url} | Page says: {self.page_text()}"
            )
        if state != "login":
            self.log.info("[green]Session still valid - login skipped[/green]")
            return

        self.log.info("1/3 Fill username")
        self._fill(self.first_visible(USER_SEL), cfg.username, "username")

        self.log.info("2/3 Fill password")
        pw = self.first_visible(PASS_SEL)
        self._fill(pw, cfg.password, "password")

        if cfg.access_code:
            self.log.info("    Fill access code")
            self.first_visible(CODE_SEL).fill(cfg.access_code)

        self.log.info("3/3 Click Log In")
        self._click_login(pw)

        self._wait_for_result()
        self._confirm_app()
        self.log.info("[bold green]Login successful[/bold green]")

    # ------------------------------------------------------------------ navigation helpers

    def _home_url(self) -> str:
        from urllib.parse import urlsplit
        u = urlsplit(self.cfg.url)
        return f"{u.scheme}://{u.netloc}/"

    def _goto_safe(self, url: str) -> None:
        """goto that survives ERR_ABORTED (Nexus redirects and interrupts the navigation)."""
        last_err = None
        for _ in range(3):
            try:
                self.page.goto(url, wait_until="domcontentloaded")
                refresh_if_gateway_error(self.page, self.log)  # Bad gateway? refresh; otherwise skipped
                return
            except RuntimeError:
                raise
            except Exception as e:
                msg = str(e)
                if "ERR_ABORTED" not in msg and "interrupted" not in msg.lower():
                    raise
                last_err = e
                self.page.wait_for_timeout(2000)
        # Still aborted after 3 tries: the page may have loaded anyway, so let the caller check the page.
        self.log.warning(f"Navigation to {url} kept being aborted: {last_err}")

    def _is_error_page(self) -> bool:
        """Nexus's own error screen: title "Platform Error" / "Error Processing Request: 500"."""
        try:
            title = (self.page.title() or "").lower()
            body = self.page.evaluate("() => ((document.body && document.body.innerText) || '').slice(0, 600)")
        except Exception:
            return False
        return "platform error" in title or "error processing request" in body.lower()

    def _recover_from_error_page(self) -> None:
        """If Nexus answers with its 500 error page, wait and retry the Nexus home page once.
        If it is still an error page, stop with a clear message."""
        p = self.page
        if not self._is_error_page():
            return
        home = self._home_url()
        self.log.warning("Nexus answered with an error page (500) - retrying the home page once")
        p.wait_for_timeout(3000)
        self._goto_safe(home)
        if self._is_error_page():
            raise RuntimeError(
                "Login failed: Nexus itself answers with 'Platform Error 500' (even on its home page) - "
                "a Nexus outage, or Nexus is blocking this server's IP address. Try again later or run from "
                f"your own PC. URL: {p.url} | Page says: {self.page_text()}"
            )

    # ------------------------------------------------------------------ login form helpers

    def _click_login(self, pw) -> None:
        try:
            self.first_visible(BTN_SEL, timeout=5000).click()
        except Exception:
            self.log.warning("Log In button not found - pressing Enter instead")
            pw.press("Enter")

    def _fill(self, loc, value: str, label: str) -> None:
        """Click, clear, type like a human, then verify the box really holds the value."""
        for _ in range(3):
            loc.click()
            loc.fill("")
            loc.press_sequentially(value, delay=30)
            if loc.input_value() == value:
                return
            loc.fill(value)  # fallback: set value directly
            if loc.input_value() == value:
                return
        raise RuntimeError(f"Could not fill {label} field")

    def _page_state(self, timeout_ms: int = 20000) -> str:
        """'login' as soon as the password box shows, 'app' as soon as the Nexus top menu shows."""
        import time
        end = time.time() + timeout_ms / 1000
        while time.time() < end:
            try:
                if self.page.locator(PASS_SEL[-1]).first.is_visible():
                    return "login"
            except Exception:
                pass
            if self._app_menu_visible():
                return "app"
            self.page.wait_for_timeout(150)
        self.log.warning("Could not tell if the page is the login form or Nexus")
        return "unknown"

    def _app_menu_visible(self) -> bool:
        # The first two selectors from navigate.py, plus fallbacks that match the menu by its visible text
        # (the newer Nexus layout shows APPLICATIONS / TOOLS / ANALYTICS / CREATE in the top bar).
        sels = list(APPLICATIONS[:2]) + [
            "role=link[name=/^\\s*applications\\s*$/i]",
            "role=menuitem[name=/^\\s*applications\\s*$/i]",
            "role=button[name=/^\\s*applications\\s*$/i]",
            "xpath=//*[self::a or self::button or self::li or self::span]"
            "[translate(normalize-space(text()),'APLICTONS','aplictons')='applications']",
        ]
        for sel in sels:
            try:
                if self.page.locator(sel).first.is_visible():
                    return True
            except Exception:
                continue
        return False

    def _confirm_app(self) -> None:
        """Wait for the real top menu. If Nexus answers the post-login page with a 500 error page, open the
        Nexus home page (we are logged in by now) instead of giving up. If the menu still never comes, say
        what the page shows and stop (retrying a challenged login can lock the account)."""
        import time
        tried_home = False
        end = time.time() + 30
        while time.time() < end:
            if self.ensure_active():
                end = time.time() + 30
            if self._app_menu_visible():
                return
            refresh_if_gateway_error(self.page, self.log)
            if not tried_home and self._is_error_page():
                tried_home = True
                self.log.warning(
                    "Nexus answered the page after login with an error (500) - opening the Nexus home page instead"
                )
                self.page.wait_for_timeout(2000)
                self._goto_safe(self._home_url())
                end = time.time() + 30
                continue
            self.page.wait_for_timeout(300)
        raise RuntimeError(
            "Login failed: signed in, but the Nexus top menu never appeared - Nexus is probably asking for an "
            "extra check (verification code, Access Code, captcha) or blocking this computer/IP. "
            f"URL: {self.page.url} | Page says: {self.page_text()}"
        )

    def _login_form_visible(self) -> bool:
        try:
            self.page.locator(PASS_SEL[-1]).first.wait_for(state="visible", timeout=6000)
            return True
        except Exception:
            return False

    def _wait_for_result(self) -> None:
        # Success = password box disappears. Failure = error banner shows up.
        try:
            self.page.locator(PASS_SEL[-1]).first.wait_for(state="hidden", timeout=self.cfg.timeout_ms)
        except Exception:
            err = self.page.locator(ERR_SEL).first
            msg = err.inner_text() if err.count() else "Login did not complete"
            raise RuntimeError(f"Login failed: {msg.strip()}")
        self.page.wait_for_load_state("networkidle")
