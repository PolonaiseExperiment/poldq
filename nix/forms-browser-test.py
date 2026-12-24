"""A person at the wall display uses the forms, in the display's own Firefox (headless), through nginx.

Run by nix/test.nix on the machine of the wall display, as a user without rights and without a login: the
machine trusts itself, so the pages of organisation Settings open as they do on the display.

    forms-browser-test --firefox FIREFOX --pictures DIR ADDRESS STEP ...

ADDRESS is the display's own (its host and port are those of every page here). The steps:

    settings MODE HALF_WIDTH   page Settings: choose MODE ("levitation/mode"), type the half width, Save, Save
    logbook TEXT WHO           page Logbook: type the text and who, Save
    point PANEL WORD           ADDRESS itself: click a point of PANEL, follow the link to the logbook, add WORD
                               to the text, Save, back on ADDRESS; prints "at=<the point's time in ms>"
    strike ENTRY               page Logbook: choose entry number ENTRY, Cross out, Cross out

Each step prints what it saw and saves a picture of it in DIR. The first thing that does not happen within its
time limit, or at once Grafana's login page or an error in its place, ends the step with a picture, a sentence (with
the error the page shows) and exit status 1.
"""

import argparse
import shutil
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait

# The VM draws in software, on a host that may be busy: a page of panels can take a minute.
LIMIT = 180.0
# The pages of the forms (grafana/build.py: SETTINGS_PAGES, SETTINGS_ORG_ID, LOGBOOK_URL).
SETTINGS_PAGE = "/d/poldq-settings?orgId=2"
LOGBOOK_PAGE = "/d/poldq-logbook?orgId=2"
LOGBOOK_LINK = "Write in the logbook at this time"
PANEL = "data-testid Panel header "
# What still loads: Grafana's loading bar on a panel, its spinners.
LOADING = '[data-testid*="Panel loading bar"], [aria-label*="Panel loading bar"], [data-testid="Spinner"]'
# An option of an open choice list (Grafana's Select).
OPTION = "//*[@data-testid='data-testid Select option' or @role='option']"
# An error shown to a person: a form's own, under its buttons, or a message of Grafana (both Grafana's Alert).
ERROR = '[data-testid="data-testid Alert error"]'
# Grafana's breadcrumbs and menu, which kiosk mode leaves out of the page.
CHROME = '[data-testid$=" breadcrumb"], [data-testid="data-testid navigation mega-menu"]'


class Failed(Exception):
    pass


def literal(text: str) -> str:
    """text as an XPath string literal, whatever quotes it holds."""
    return "concat('" + "', \"'\", '".join(text.split("'")) + "', '')"


class Person:
    def __init__(self, firefox: str, pictures: Path, step: str):
        options = webdriver.FirefoxOptions()
        options.binary_location = firefox
        options.add_argument("-headless")
        self.driver = webdriver.Firefox(options=options, service=webdriver.FirefoxService(shutil.which("geckodriver")))
        self.pictures, self.step, self.n, self.started = pictures, step, 0, time.monotonic()
        # The page itself as large as the wall's monitor, 1920 x 1200; the window is a little larger.
        self.driver.set_window_size(1920, 1200)
        inner = self.driver.execute_script("return [window.innerWidth, window.innerHeight]")
        self.driver.set_window_size(2 * 1920 - inner[0], 2 * 1200 - inner[1])

    def saw(self, what: str, name: str) -> None:
        """Say what the page shows now, with a picture of it."""
        self.n += 1
        picture = self.pictures / f"{self.step}-{self.n}-{name}.png"
        self.driver.save_screenshot(str(picture))
        print(f"{self.step} [{time.monotonic() - self.started:4.0f} s] {what} ({picture.name})", flush=True)

    def until(self, what: str, ready, limit: float = LIMIT):
        """What ready() returns once it is true. While the page draws, an element may go away under ready()."""
        try:
            return WebDriverWait(self.driver, limit, poll_frequency=0.5,
                                 ignored_exceptions=(WebDriverException,)).until(lambda _: ready())
        except TimeoutException:
            raise Failed(f"{what} did not happen within {limit:.0f} s") from None

    def open(self, address: str) -> None:
        self.driver.get(address)
        self.drawn(address)

    def drawn(self, address: str) -> None:
        """Until the page shows panels and none has loaded anything for 2 s."""
        since: list[float] = []

        def idle() -> bool:
            if urlsplit(self.driver.current_url).path == "/login":
                raise Failed(f"Grafana asks for a login instead of {address}")
            if not self.driver.execute_script(
                    "return document.readyState === 'complete' && document.querySelector(arguments[0]) !== null"
                    " && document.querySelector(arguments[1]) === null", f'[data-testid^="{PANEL}"]', LOADING):
                since.clear()
                return False
            since[:] = since or [time.monotonic()]
            return time.monotonic() - since[0] >= 2

        self.until(f"the panels of {address} drawn", idle)

    def panel(self, title: str):
        return self.driver.find_element(By.CSS_SELECTOR, f'[data-testid="{PANEL}{title}"]')

    def field(self, label: str):
        """The input of a field of a form, by the text of its label."""
        name = self.until(f"field {label!r}", lambda: self.driver.find_element(
            By.XPATH, f"//label[normalize-space(.)={literal(label)}]"))
        return self.driver.find_element(By.ID, name.get_attribute("for"))

    def value(self, label: str) -> str:
        return self.field(label).get_property("value")

    def type(self, label: str, text: str) -> None:
        """Type into a field, over what it holds. A line break is the Enter key, as on a keyboard."""
        box = self.field(label)
        box.send_keys(Keys.CONTROL, "a")
        box.send_keys(Keys.DELETE)
        for n, line in enumerate(text.split("\n")):
            if n:
                box.send_keys(Keys.ENTER)
            box.send_keys(line)

    def choose(self, label: str, text: str) -> None:
        """Type into a choice list and click the first option that begins with text."""
        self.field(label).send_keys(text)
        option = f"{OPTION}[starts-with(normalize-space(.), {literal(text)})]"
        self.until(f"an option {text!r} in {label!r}", lambda: self.click(self.driver.find_element(By.XPATH, option)))

    @staticmethod
    def click(element) -> bool:
        """Click an element that is shown and enabled; False if it is not (yet)."""
        if not (element.is_displayed() and element.is_enabled()):
            return False
        element.click()
        return True

    def press(self, text: str, panel: str) -> None:
        button = f".//button[normalize-space(.)={literal(text)}]"
        self.until(f"button {text!r} of panel {panel!r} pressed",
                   lambda: self.click(self.panel(panel).find_element(By.XPATH, button)))

    def confirm(self, text: str, what: str) -> None:
        """Press a button of the dialog that opens, after a picture of it."""
        button = f"//*[@role='dialog']//button[normalize-space(.)={literal(text)}]"
        self.until(f"a dialog with button {text!r}", lambda: self.driver.find_element(By.XPATH, button).is_displayed())
        # The dialog fades in: its picture once nothing around the button is see-through.
        self.until(f"the dialog with button {text!r} opaque", lambda: self.driver.execute_script(
            "for (let e = arguments[0]; e; e = e.parentElement) if (getComputedStyle(e).opacity !== '1') return false;"
            " return true", self.driver.find_element(By.XPATH, button)))
        self.saw(what, "dialog")
        self.until(f"button {text!r} of the dialog pressed",
                   lambda: self.click(self.driver.find_element(By.XPATH, button)))

    def message(self, text: str) -> None:
        """Wait for a message of Grafana with this text (at the top right, for a few seconds)."""
        shown = f"//*[text()[normalize-space(.)={literal(text)}]]"

        def ready() -> bool:
            if self.error():
                raise Failed(f"an error, not the message {text!r}")
            return self.driver.find_element(By.XPATH, shown).is_displayed()

        self.until(f"the message {text!r}", ready)

    def error(self) -> str | None:
        """The title and first line of an error the page shows; the form's error goes on with the whole request."""
        for alert in self.driver.find_elements(By.CSS_SELECTOR, ERROR):
            if alert.is_displayed():
                # innerText: also what the form's alert cuts off at its bottom.
                lines = [line.strip() for line in alert.get_property("innerText").splitlines() if line.strip()]
                return ": ".join(lines[:2])
        return None


def settings(person: Person, base: str, mode: str, half_width: str) -> None:
    person.open(base + SETTINGS_PAGE)
    person.saw("page Settings is open", "page")
    person.choose("Levitation/mode", mode)
    old = person.until(f"the values of {mode} loaded", lambda: person.value("Half width (Hz)"))
    person.saw(f"chose {mode}: its half width is {old}", "chosen")
    person.type("Half width (Hz)", half_width)
    person.press("Save", panel="Edit mode settings")
    person.confirm("Save", f"typed half width {half_width}, pressed Save: the dialog asks")
    person.message("Saved. The worker uses it from its next pass.")
    person.saw("pressed Save in the dialog: saved", "saved")


def logbook(person: Person, base: str, text: str, who: str) -> None:
    person.open(base + LOGBOOK_PAGE)
    person.saw("page Logbook is open", "page")
    person.type("Text", text)
    person.type("Who", who)
    person.saw(f"typed text {text!r} and who {who!r}", "typed")
    person.press("Save", panel="Write in the logbook")
    person.message("Saved.")
    person.saw("pressed Save: saved", "saved")


def point(person: Person, address: str, panel: str, word: str) -> None:
    person.open(address)
    person.saw("the display's page is open", "display")
    link = f"//a[normalize-space(.)={literal(LOGBOOK_LINK)}]"
    clicks: list[tuple[int, int]] = []

    def tooltip_link():
        """A click holds the tooltip of a point, with its links, only within 30 px of the point's line (focus.prox of
        Grafana's uPlot), so the clicks go down the middle of the plot until one does. An automatic refresh may close
        the tooltip again, and this starts afresh."""
        plot = person.panel(panel).find_element(By.CSS_SELECTOR, ".u-over")
        size = plot.rect
        for y in range(10, int(size["height"]), 20):
            clicks.append((0, round(y - size["height"] / 2)))
            ActionChains(person.driver).move_to_element_with_offset(plot, *clicks[-1]).click().perform()
            try:
                return WebDriverWait(person.driver, 2, poll_frequency=0.25).until(
                    lambda driver: [a for a in driver.find_elements(By.XPATH, link) if a.is_displayed()])[0]
            except TimeoutException:
                pass
        return None

    found = person.until(f"a click on a point of {panel!r} shows {LOGBOOK_LINK!r}", tooltip_link)
    at = parse_qs(urlsplit(found.get_attribute("href")).query)["var-at"][0]
    person.saw(f"clicked a point of {panel!r} ({len(clicks)} clicks): its tooltip, at {at} ms", "tooltip")
    found.click()
    person.until("page Logbook, from the link",
                 lambda: urlsplit(person.driver.current_url).path.startswith(LOGBOOK_PAGE.split("?")[0]))

    def filled() -> tuple[str, str] | None:
        when, text = person.value("When"), person.value("Text")
        return (when, text) if when and text else None

    when, text = person.until("When and Text filled in", filled)
    person.saw(f"followed {LOGBOOK_LINK!r}: When {when!r}, Text {text!r}", "filled")
    # The caret goes to the end of the text, as after a click below it.
    person.field("Text").send_keys(word)
    person.press("Save", panel="Write in the logbook")
    display = urlsplit(address).path
    # Grafana adds the dashboard's name to the path.
    person.until(f"back on {display}", lambda: urlsplit(person.driver.current_url).path.startswith(display))
    person.drawn(display)
    # Kiosk mode as Grafana reads it from the address ("kiosk" or "kiosk=1", not "kiosk="), by what it shows.
    if person.driver.find_elements(By.CSS_SELECTOR, CHROME):
        raise Failed(f"back on {display}, but not in kiosk mode: Grafana's menu or breadcrumbs show")
    person.saw(f"added {word!r}, pressed Save: back on {person.driver.current_url}", "back")
    print(f"at={at}")


def strike(person: Person, base: str, entry: str) -> None:
    person.open(base + LOGBOOK_PAGE)
    person.saw("page Logbook is open", "page")
    # The list finds an entry by "#", its number and a comma.
    person.choose("Entry", f"#{entry},")
    person.press("Cross out", panel="Cross out an entry")
    person.confirm("Cross out", f"chose entry {entry}, pressed Cross out: the dialog asks")
    person.message("Crossed out. The entry stays in the database.")
    person.saw("pressed Cross out in the dialog: crossed out", "struck")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--firefox", required=True)
    parser.add_argument("--pictures", required=True, type=Path)
    parser.add_argument("address", help="the wall display's address")
    steps = parser.add_subparsers(dest="step", required=True)
    steps.add_parser("settings").add_argument("what", nargs=2, metavar=("MODE", "HALF_WIDTH"))
    steps.add_parser("logbook").add_argument("what", nargs=2, metavar=("TEXT", "WHO"))
    steps.add_parser("point").add_argument("what", nargs=2, metavar=("PANEL", "WORD"))
    steps.add_parser("strike").add_argument("what", nargs=1, metavar="ENTRY")
    args = parser.parse_args()
    site = urlsplit(args.address)
    base = f"{site.scheme}://{site.netloc}"
    person = None
    try:
        person = Person(args.firefox, args.pictures, args.step)
        if args.step == "point":
            point(person, args.address, *args.what)
        else:
            {"settings": settings, "logbook": logbook, "strike": strike}[args.step](person, base, *args.what)
        return 0
    except (Failed, WebDriverException) as exc:
        reason = str(exc) if isinstance(exc, Failed) else f"the browser: {exc.msg}"
        if person:
            try:
                reason += f", on {person.driver.current_url}"
                if error := person.error():
                    reason += f", which shows the error {error!r}"
                person.saw(f"gave up: {reason}", "failed")
            except WebDriverException:
                pass
        print(f"{args.step}: {reason}", file=sys.stderr)
        return 1
    finally:
        if person:
            person.driver.quit()


if __name__ == "__main__":
    sys.exit(main())
