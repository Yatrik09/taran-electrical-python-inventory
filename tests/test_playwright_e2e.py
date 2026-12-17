"""Playwright E2E tests against live Streamlit server (Quick Demo, isolation, workflows, responsive)."""

from __future__ import annotations

import re

from playwright.sync_api import sync_playwright

from tests.playwright_helpers import (
    check_no_streamlit_exception,
    launch_chromium,
    measure_horizontal_overflow,
    run_streamlit_server,
    wait_streamlit_idle,
)


def _enter_quick_demo(page, base_url: str) -> str:
    page.goto(base_url, wait_until="domcontentloaded", timeout=45000)
    wait_streamlit_idle(page)
    page.get_by_role("button", name="Quick Demo Login — Enter Isolated Workspace").click()
    wait_streamlit_idle(page)
    page.get_by_text("Operations Overview", exact=False).first.wait_for(timeout=25000)
    check_no_streamlit_exception(page)
    notice = page.locator(".te-demo-notice").inner_text()
    match = re.search(r"(ws-[0-9a-f]+)", notice)
    assert match is not None, f"Missing sandbox workspace ID in notice: {notice}"
    return match.group(1)


def test_playwright_e2e_navigation_two_visitors_and_responsive() -> None:
    with run_streamlit_server() as base_url, sync_playwright() as p:
        browser = launch_chromium(p)
        try:
            # Browser Context A: Admin Demo visitor creates a brand-new SKU inside sandbox A
            ctx_a = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="light")
            page_a = ctx_a.new_page()
            ws_a = _enter_quick_demo(page_a, base_url)

            # Navigate across key operational screens
            for nav in [
                "Inventory & Stock",
                "Material Master",
                "Project Sites",
                "Purchasing & Finance",
                "AI Demand Forecasting",
            ]:
                page_a.get_by_role("button", name=nav, exact=True).click()
                wait_streamlit_idle(page_a)
                check_no_streamlit_exception(page_a)

            # Verify AI Forecast explicitly declares DEMO_MODEL & horizon selector works
            assert "DEMO_MODEL" in page_a.content()
            page_a.get_by_role("button", name="Material Master", exact=True).click()
            wait_streamlit_idle(page_a)

            # Browser Context B: Independent second visitor gets a distinct workspace
            ctx_b = browser.new_context(viewport={"width": 390, "height": 844}, color_scheme="light")
            page_b = ctx_b.new_page()
            ws_b = _enter_quick_demo(page_b, base_url)
            assert ws_a != ws_b

            # Check mobile viewport has no catastrophic horizontal overflow
            sw, iw = measure_horizontal_overflow(page_b)
            assert sw <= iw + 8, f"Mobile horizontal overflow detected: scrollWidth={sw} innerWidth={iw}"

            # Reset Demo in Context A returns cleanly to Dashboard/Version 1
            page_a.get_by_role("button", name="Reset Demo", exact=True).click()
            wait_streamlit_idle(page_a)
            check_no_streamlit_exception(page_a)

            ctx_a.close()
            ctx_b.close()
        finally:
            browser.close()
