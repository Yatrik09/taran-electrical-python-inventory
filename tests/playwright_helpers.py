"""Cross-platform Playwright helpers for Streamlit E2E testing & visual QA."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import Browser, BrowserType, Page

ROOT_DIR = Path(__file__).resolve().parent.parent


def resolve_chromium_executable(chromium: BrowserType) -> str | None:
    """Resolve installed Chromium across CI Linux and local Windows ms-playwright cache."""
    env_path = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
    if env_path and Path(env_path).exists():
        return env_path

    default_path = Path(chromium.executable_path)
    if default_path.exists():
        return str(default_path)

    search_roots = [
        Path.home() / "AppData" / "Local" / "ms-playwright",
        Path.home() / ".cache" / "ms-playwright",
    ]
    for root in search_roots:
        if not root.exists():
            continue
        for candidate in sorted(root.glob("chromium-*/chrome-win64/chrome.exe"), reverse=True):
            if candidate.exists():
                return str(candidate)
        for candidate in sorted(root.glob("chromium-*/chrome-linux/chrome"), reverse=True):
            if candidate.exists():
                return str(candidate)
    return None


def launch_chromium(playwright_instance) -> Browser:
    exe = resolve_chromium_executable(playwright_instance.chromium)
    kwargs: dict[str, object] = {"headless": True}
    if exe:
        kwargs["executable_path"] = exe
    return playwright_instance.chromium.launch(**kwargs)


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_for_streamlit_ready(base_url: str, timeout_seconds: float = 45.0) -> None:
    import urllib.request

    deadline = time.monotonic() + timeout_seconds
    health_url = f"{base_url.rstrip('/')}/_stcore/health"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=2.0) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.4)
    raise RuntimeError(f"Streamlit server did not become healthy within {timeout_seconds}s at {health_url}")


@contextmanager
def run_streamlit_server(port: int | None = None) -> Iterator[str]:
    chosen_port = port or find_free_port()
    base_url = f"http://127.0.0.1:{chosen_port}"
    cmd = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(ROOT_DIR / "app.py"),
        "--server.port",
        str(chosen_port),
        "--server.address",
        "127.0.0.1",
        "--server.headless",
        "true",
        "--browser.gatherUsageStats",
        "false",
    ]
    env = os.environ.copy()
    env.setdefault("TARAN_ENABLE_LOCAL_OWNER_LOGIN", "0")
    proc = subprocess.Popen(
        cmd,
        cwd=str(ROOT_DIR),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    try:
        wait_for_streamlit_ready(base_url, timeout_seconds=50.0)
        yield base_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def wait_streamlit_idle(page: Page, timeout_ms: int = 25000) -> None:
    """Wait until Streamlit finishes running script, clears stale nodes, and settles."""
    page.wait_for_selector('[data-testid="stAppViewContainer"]', timeout=timeout_ms)
    page.wait_for_function(
        """() => {
            const status = document.querySelector('[data-testid="stStatusWidget"]');
            if (status && (status.querySelector('button') || (status.innerText || '').trim().length > 0)) {
                return false;
            }
            const stale = document.querySelector('[data-stale="true"]');
            if (stale) return false;
            return true;
        }""",
        timeout=timeout_ms,
    )
    page.wait_for_timeout(350)


def check_no_streamlit_exception(page: Page) -> None:
    exceptions = page.locator('[data-testid="stException"]').count()
    assert exceptions == 0, f"Found {exceptions} Streamlit exception widget(s) on {page.url}"


def measure_horizontal_overflow(page: Page) -> tuple[int, int]:
    dims = page.evaluate(
        "() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })"
    )
    return int(dims["scrollWidth"]), int(dims["innerWidth"])
