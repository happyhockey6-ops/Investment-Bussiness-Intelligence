"""Touch and keyboard research flows against an isolated, local fixture."""

import os
import re
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from tests.browser.serve_search_any_ticker import fixture_app

pytestmark = pytest.mark.browser
SHOTS = Path(__file__).resolve().parents[1] / "screenshots/issue12"


@pytest.fixture(scope="module")
def origin():
    with fixture_app() as app, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.02)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(10)


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_research_phone(origin, theme):
    # Installed only for the dedicated browser step.
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE_PATH"))
        context = browser.new_context(
            viewport={"width": 390, "height": 844},
            is_mobile=True,
            has_touch=True,
            java_script_enabled=False,
            device_scale_factor=1,
            color_scheme=theme,
        )
        external = []

        def guard(route):
            if not route.request.url.startswith(origin + "/"):
                external.append(route.request.url)
                route.abort()
            else:
                route.continue_()

        context.route("**/*", guard)
        page = context.new_page()

        def shot(name):
            assert page.evaluate("document.documentElement.scrollWidth <= 390")
            page.screenshot(path=SHOTS / f"{name}-{theme}-390x844.png")

        def align(locator):
            locator.evaluate("el => el.scrollIntoView({block:'center'})")
            box = locator.bounding_box()
            assert page.evaluate("window.scrollX") == 0
            assert 0 <= box["x"] and box["x"] + box["width"] <= 390
            return box

        page.goto(origin)
        shot("search")
        page.get_by_role("searchbox").fill("corp")
        page.get_by_role("button", name="Research").tap()
        expect(page.locator(".directory-results li")).to_have_count(4)
        shot("results")
        page.get_by_role("link", name="NVIDIA CORP", exact=False).tap()
        expect(page.get_by_role("heading", name="Not yet ingested")).to_be_visible()
        shot("not-ingested")
        page.goto(origin + "/companies/AAPL?as_of=2026-11-16T00:00:00Z")
        shot("company-top")
        revenue = page.locator("#income .item").first
        first = revenue.locator(".value").first
        for _ in range(20):
            page.keyboard.press("Tab")
            if first.evaluate("el => el === document.activeElement"):
                break
        expect(first).to_be_focused()
        page.keyboard.press("Enter")
        panel = revenue.locator(".panel").first
        expect(panel).to_be_visible()
        page.keyboard.press("Enter")
        expect(panel).to_be_hidden()

        for label in ("Revenue", "Net income", "Total assets"):
            # "Cost of revenue" also contains Revenue; match the leading label.
            card = page.locator(".item").filter(
                has=page.get_by_role("heading", name=re.compile("^" + label + r"\b"))
            )
            recent = card.locator(".years summary")
            expect(recent).to_have_count(2)
            for value in recent.all():
                assert align(value)["height"] >= 44
                assert (
                    value.locator(".number").evaluate(
                        "el=>parseFloat(getComputedStyle(el).fontSize)"
                    )
                    >= 15
                )
            for value in recent.all():
                value.tap()
                opened = value.locator("+ .panel")
                expect(opened).to_be_visible()
                if label == "Revenue":
                    expect(opened.get_by_role("link").first).to_be_visible()
                assert align(opened)["width"] >= card.bounding_box()["width"] - 36
                value.tap()

        align(first)
        first.tap()
        period = panel.get_by_text("Fiscal year 2017-10-01 to 2018-09-29", exact=True)
        amount = panel.get_by_text("265,595,000,000 USD", exact=True).first
        revenue.evaluate("el => window.scrollBy(0, el.getBoundingClientRect().top - 72)")
        for field in (period, amount):
            expect(field).to_be_in_viewport(ratio=1)
            assert field.bounding_box()["y"] >= page.locator("nav").bounding_box()["height"]
        shot("company-evidence-open")
        first.tap()
        history = revenue.locator(".history")
        history.locator(":scope > summary").tap()
        expect(history.locator(".fy")).to_have_text(["FY2018", "FY2017", "FY2016"])
        align(history)
        shot("company-all-years")
        older = history.locator(".value").last
        older.tap()
        expect(older.locator("+ .panel")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= 390")
        older.tap()
        for key in ("income", "cash-flow", "balance-sheet", "metrics"):
            page.locator(f"nav a[href='#{key}']").tap()
            expect(page).to_have_url(re.compile("#" + key + "$"))
            assert page.locator(f"#{key} h2").bounding_box()["y"] >= 0
            assert page.locator(f"#{key} h2").bounding_box()["y"] < 844
        shot("metrics")
        assert external == []
        browser.close()
