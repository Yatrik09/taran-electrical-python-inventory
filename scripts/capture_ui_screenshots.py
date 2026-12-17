"""Capture crisp desktop, tablet, and mobile screenshots of the running Streamlit app."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.playwright_helpers import (  # noqa: E402
    check_no_streamlit_exception,
    launch_chromium,
    measure_horizontal_overflow,
    run_streamlit_server,
    wait_streamlit_idle,
)


def main() -> int:
    out_dir = ROOT / "docs" / "ui-review"
    out_dir.mkdir(parents=True, exist_ok=True)
    report: dict[str, object] = {"desktop": {}, "responsive": {}, "errors": []}

    with run_streamlit_server() as base_url, sync_playwright() as p:
        browser = launch_chromium(p)
        try:
            # 1. Desktop 1440x900 full tour
            ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="light")
            page = ctx.new_page()
            page_errors: list[str] = []
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            page.goto(base_url, wait_until="domcontentloaded", timeout=45000)
            wait_streamlit_idle(page)
            page.get_by_text("Quick Demo Login", exact=False).first.wait_for(timeout=20000)
            check_no_streamlit_exception(page)
            sw, iw = measure_horizontal_overflow(page)
            report["desktop"]["landing"] = {"scrollWidth": sw, "innerWidth": iw}
            page.screenshot(path=str(out_dir / "landing-desktop.png"), full_page=False)

            page.get_by_role("button", name="Quick Demo Login — Enter Isolated Workspace").click()
            wait_streamlit_idle(page)
            page.get_by_text("Operations Overview", exact=False).first.wait_for(timeout=25000)
            check_no_streamlit_exception(page)

            nav_map = [
                ("Dashboard", "dashboard-desktop.png"),
                ("Inventory & Stock", "inventory-desktop.png"),
                ("Material Master", "materials-desktop.png"),
                ("Inward & Outward", "inward-outward-desktop.png"),
                ("Project Sites", "sites-desktop.png"),
                ("Purchasing & Finance", "procurement-desktop.png"),
                ("Reports & Analytics", "reports-desktop.png"),
                ("AI Demand Forecasting", "ai-desktop.png"),
                ("Roles, Audit & Reset", "admin-desktop.png"),
            ]
            for nav_label, filename in nav_map:
                if nav_label != "Dashboard":
                    page.get_by_role("button", name=nav_label, exact=True).click()
                    wait_streamlit_idle(page)
                check_no_streamlit_exception(page)
                sw, iw = measure_horizontal_overflow(page)
                report["desktop"][nav_label] = {"scrollWidth": sw, "innerWidth": iw}
                page.screenshot(path=str(out_dir / filename), full_page=False)

            ctx.close()

            # 2. Multi-viewport checks (1280x800, 768x1024, 390x844)
            viewports = [
                ("laptop_1280x800", 1280, 800, "dashboard-1280.png"),
                ("tablet_768x1024", 768, 1024, "dashboard-tablet.png"),
                ("mobile_390x844", 390, 844, "dashboard-mobile.png"),
            ]
            for label, w, h, fname in viewports:
                vctx = browser.new_context(viewport={"width": w, "height": h}, color_scheme="light")
                vpage = vctx.new_page()
                vpage.on("pageerror", lambda err: page_errors.append(str(err)))
                vpage.goto(base_url, wait_until="domcontentloaded", timeout=45000)
                wait_streamlit_idle(vpage)
                vpage.get_by_role("button", name="Quick Demo Login — Enter Isolated Workspace").click()
                wait_streamlit_idle(vpage)
                vpage.get_by_text("Operations Overview", exact=False).first.wait_for(timeout=25000)
                check_no_streamlit_exception(vpage)
                vpage.evaluate("window.scrollTo(0, 0)")
                vpage.wait_for_timeout(150)
                sw, iw = measure_horizontal_overflow(vpage)
                report["responsive"][label] = {"scrollWidth": sw, "innerWidth": iw}
                vpage.screenshot(path=str(out_dir / fname), full_page=False)
                vctx.close()

            report["errors"] = page_errors
        finally:
            browser.close()

    (out_dir / "capture_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
