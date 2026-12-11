"""Render and capture the refresh feed on a phone using fixture bytes only."""

import os
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from sqlalchemy.orm import sessionmaker

from ibi.api.app import create_app
from tests.integration.test_sec_refresh import audit
from tests.integration.test_sec_refresh import harness as harness
from tests.integration.test_security_listings import database as database
from tests.integration.test_tracked_universe import engine as engine
from tests.integration.test_updates_feed import complete_run as complete_run

pytestmark = pytest.mark.browser
SHOTS = Path(__file__).resolve().parents[1] / "screenshots/pr3"


@pytest.mark.parametrize("database", ["sqlite"], indirect=True)
@pytest.mark.parametrize("theme", ["dark", "light"])
def test_updates_at_390(engine, harness, complete_run, theme):
    from playwright.sync_api import expect, sync_playwright

    harness.failures[1, "submissions"] = (429, "60")
    assert harness.run() == 1
    incomplete_id = audit(engine)[0].id
    harness.failures.clear()
    for cik in range(2, 7):
        assert harness.add(cik) == 0
    assets = harness.bodies[1]["companyfacts"]["facts"]["us-gaap"]["Assets"]["units"]["USD"]
    assets.append(dict(assets[0], accn="0000000001-24-000099"))
    assert harness.run() == 0
    paginated_id = audit(engine)[0].id
    app = create_app(sessionmaker(bind=engine))
    with socket.socket() as listener, sync_playwright() as pw:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.02)
            browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE_PATH"))
            page = browser.new_page(
                viewport={"width": 390, "height": 844},
                is_mobile=True,
                has_touch=True,
                java_script_enabled=False,
                color_scheme=theme,
            )
            external = []

            def offline(route):
                if route.request.url.startswith(origin + "/"):
                    route.continue_()
                else:
                    external.append(route.request.url)
                    route.abort()

            page.route("**/*", offline)
            page.goto(origin + "/whats-new")
            expect(page.get_by_role("heading", name="What’s New")).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth") == 390
            assert page.get_by_role("link", name="What’s New").bounding_box()["height"] >= 44
            page.get_by_role("link", name=f"Refresh #{incomplete_id}").tap()
            expect(page.get_by_text("Incomplete refresh history")).to_be_visible()
            expect(page.get_by_text("Incomplete · failed", exact=True)).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth") == 390
            page.screenshot(path=SHOTS / f"incomplete-{theme}-390x844.png")

            page.goto(origin + f"/whats-new/runs/{complete_run}")
            expect(page.get_by_text("Complete · succeeded", exact=True)).to_be_visible()
            disclosure = page.locator("summary").filter(has_text="12,345.125 USD")
            expect(disclosure.get_by_text("Fiscal year 2023-01-01 to 2023-12-31")).to_be_visible()
            heading = page.get_by_role("heading", name="Key financial facts")
            heading.scroll_into_view_if_needed()
            assert heading.evaluate(
                """element => {
                    const box = element.getBoundingClientRect();
                    return document.elementFromPoint(box.left + 8, box.top + 8) === element;
                }"""
            )
            assert disclosure.bounding_box()["height"] >= 44
            disclosure.tap()
            link = disclosure.locator("+ .panel a")
            expect(link).to_have_attribute(
                "href",
                "https://www.sec.gov/Archives/edgar/data/1/000000000124000001/"
                "0000000001-24-000001-index.htm",
            )
            expect(link).to_be_visible()
            disclosure.evaluate(
                """element => {
                    element.scrollIntoView({block: 'start'});
                    window.scrollBy(0, -16);
                }"""
            )
            assert disclosure.evaluate(
                """element => {
                    const box = element.getBoundingClientRect();
                    return element.contains(document.elementFromPoint(box.left + 16, box.top + 16));
                }"""
            )
            assert page.evaluate("document.documentElement.scrollWidth") == 390
            page.screenshot(path=SHOTS / f"complete-evidence-{theme}-390x844.png")
            page.goto(origin + f"/whats-new/runs/{paginated_id}")
            expect(page.get_by_role("heading", name="Company index")).to_be_visible()
            expect(page.get_by_text("Page 1 of 2", exact=True)).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth") == 390
            page.screenshot(path=SHOTS / f"paginated-run-{theme}-390x844.png")
            entry = page.locator(".company-index a[href='?page=2#c-6']")
            entry.tap()
            expect(page).to_have_url(origin + f"/whats-new/runs/{paginated_id}?page=2#c-6")
            expect(page.get_by_text("Page 2 of 2", exact=True)).to_be_attached()
            card = page.locator("article#c-6")
            expect(card.get_by_role("link", name="C6 · Company 6")).to_be_in_viewport()
            assert card.evaluate(
                """element => {
                    const box = element.getBoundingClientRect();
                    return box.top >= 0
                        && element.contains(document.elementFromPoint(box.left + 18, box.top + 18));
                }"""
            )
            assert page.evaluate("document.documentElement.scrollWidth") == 390
            assert not external
            browser.close()
        finally:
            server.should_exit = True
            thread.join(10)
