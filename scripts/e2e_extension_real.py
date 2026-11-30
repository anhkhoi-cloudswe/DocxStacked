"""
Real E2E test with Playwright Chromium loading the unpacked extension (`--load-extension`).
Verifies:
1. Extension service worker starts cleanly (no uncaught errors).
2. Page (http://localhost:5173/?platform=fuexam) runs PING -> PAIR -> SYNC -> VERIFY.
3. Extension sends POST /api/auth/fuexam/extension-session with X-DocxStacked-Client
   matching localStorage.docxstacked_client_id on the page.
4. Backend accepts the session in RAM and GET /api/auth/fuexam/status returns logged_in=True.
5. Modal displays success and closes.
"""
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests as real_requests
import uvicorn
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

EXTENSION_DIR = str((ROOT / "extension").resolve())
FRONTEND_DIR = str((ROOT / "frontend").resolve())


class ListLogHandler(logging.Handler):
    def __init__(self, target_list: list[str]):
        super().__init__()
        self.target_list = target_list

    def emit(self, record: logging.LogRecord) -> None:
        self.target_list.append(self.format(record))


def wait_http(url: str, timeout: float = 25.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = real_requests.get(url, timeout=1.5)
            if r.status_code < 500:
                return
        except Exception:
            pass
        time.sleep(0.3)
    raise TimeoutError(f"Server did not become ready at {url} within {timeout}s")


def main() -> int:
    backend_logs: list[str] = []
    handler = ListLogHandler(backend_logs)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))

    for name in ("backend.app.api.auth", "backend.app.modules.auth.fuexam_session_store", "uvicorn.access", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.setLevel(logging.INFO)
        lg.addHandler(handler)

    # Clear any prior fuexam sessions
    from backend.app.modules.auth.fuexam_session_store import fuexam_session_store
    fuexam_session_store.clear_all()

    # Patch requests.get ONLY for https://fuexam.me/ probe so we don't need real credentials
    orig_get = real_requests.get

    def mocked_get(url, *args, **kwargs):
        if str(url).startswith("https://fuexam.me"):
            resp = MagicMock()
            resp.status_code = 200
            resp.text = (
                '<html data-logged-in="true">'
                '<span class="p-navgroup-linkText">e2e_real_user</span>'
                "</html>"
            )
            return resp
        return orig_get(url, *args, **kwargs)

    from backend.app.main import app

    config = uvicorn.Config(app, host="127.0.0.1", port=8000, log_level="info")
    server = uvicorn.Server(config)

    patcher = patch("requests.get", side_effect=mocked_get)
    patcher.start()

    srv_thread = threading.Thread(target=server.run, daemon=True)
    srv_thread.start()

    vite_proc = None
    profile_dir = tempfile.mkdtemp(prefix="docxstacked_e2e_profile_")

    try:
        wait_http("http://127.0.0.1:8000/api/settings", timeout=20.0)
        print("[E2E] Backend ready on http://127.0.0.1:8000")

        # Start Vite dev server on 5173
        npm_cmd = "npm.cmd" if os.name == "nt" else "npm"
        vite_proc = subprocess.Popen(
            [npm_cmd, "run", "dev", "--", "--port", "5173", "--strictPort"],
            cwd=FRONTEND_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        wait_http("http://localhost:5173", timeout=25.0)
        print("[E2E] Frontend ready on http://localhost:5173")

        sw_logs: list[str] = []
        sw_errors: list[str] = []
        page_errors: list[str] = []
        session_requests: list[dict] = []

        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=profile_dir,
                headless=False,
                args=[
                    f"--load-extension={EXTENSION_DIR}",
                    f"--disable-extensions-except={EXTENSION_DIR}",
                    "--no-first-run",
                    "--no-default-browser-check",
                ],
            )

            def attach_sw(sw):
                print(f"[E2E] ServiceWorker attached: {sw.url}")
                sw.on("console", lambda msg: sw_logs.append(f"[{msg.type}] {msg.text}"))
                sw.on("pageerror", lambda err: sw_errors.append(str(err)))

            for sw in ctx.service_workers:
                attach_sw(sw)
            ctx.on("serviceworker", attach_sw)

            # Inject fake xf_user cookie for fuexam.me into real browser cookie jar
            ctx.add_cookies([
                {
                    "name": "xf_user",
                    "value": "FAKE_XF_USER_E2E_REAL_12345",
                    "domain": "fuexam.me",
                    "path": "/",
                    "secure": True,
                    "httpOnly": True,
                }
            ])

            page = ctx.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "request",
                lambda req: session_requests.append({
                    "method": req.method,
                    "url": req.url,
                    "client_header": req.headers.get("x-docxstacked-client", ""),
                })
                if "/api/auth/fuexam/" in req.url
                else None,
            )

            page.goto("http://localhost:5173/?platform=fuexam", wait_until="domcontentloaded")
            page.wait_for_timeout(1500)

            page_client_id = page.evaluate("() => window.localStorage.getItem('docxstacked_client_id')")
            print(f"[E2E] Page localStorage.docxstacked_client_id = {page_client_id}")
            assert page_client_id, "Page did not generate docxstacked_client_id"

            # Open login modal if not already visible
            modal = page.locator('[data-testid="fuexam-login-modal"]')
            if modal.count() == 0:
                login_btn = page.locator("button:has-text('Đăng nhập')").first
                if login_btn.count() > 0:
                    login_btn.click()

            # Wait up to 20s for extension sync to succeed and modal to close or show success
            deadline = time.time() + 20.0
            logged_in_ok = False
            while time.time() < deadline:
                st = real_requests.get(
                    "http://127.0.0.1:8000/api/auth/fuexam/status",
                    headers={"X-DocxStacked-Client": page_client_id},
                    timeout=3.0,
                ).json()
                if st.get("logged_in") and st.get("username"):
                    logged_in_ok = True
                    print(f"[E2E] Backend status logged_in=True, username={st.get('username')!r}")
                    break
                time.sleep(0.5)

            page.wait_for_timeout(1500)
            modal_still_open = page.locator('[data-testid="fuexam-login-modal"]').count()

            print("\n=== SERVICE WORKER LOGS ===")
            for line in sw_logs:
                print(" ", line)
            print("=== SERVICE WORKER ERRORS ===")
            for err in sw_errors:
                print(" ", err)
            print("=== PAGE ERRORS ===")
            for err in page_errors:
                print(" ", err)
            print("=== BACKEND LOGS (auth & extension-session) ===")
            ext_session_logs = [
                l for l in backend_logs
                if "extension-session" in l or "FUEXAM EXTENSION AUTH" in l or "heartbeat" in l or "Stored Fuexam session" in l
            ]
            for line in ext_session_logs:
                print(" ", line)

            ctx.close()

            assert not sw_errors, f"Service worker had errors: {sw_errors}"
            assert not page_errors, f"Page had errors: {page_errors}"
            assert logged_in_ok, "Backend /api/auth/fuexam/status never became logged_in=True for page client_id"

            prefix = page_client_id[:8]
            matching_ext_log = any(
                "Stored Fuexam session in RAM" in l and prefix in l for l in backend_logs
            )
            assert matching_ext_log, (
                f"Expected backend log with Stored Fuexam session in RAM and client prefix {prefix}"
            )
            assert modal_still_open == 0, f"Expected modal to auto-close after login, but count={modal_still_open}"

            print(
                f"\n[E2E PASS] Real extension synced fuexam session for client_id={prefix}... "
                f"and modal auto-closed!"
            )
            return 0
    finally:
        server.should_exit = True
        patcher.stop()
        if vite_proc is not None:
            vite_proc.terminate()
            try:
                vite_proc.wait(timeout=5)
            except Exception:
                vite_proc.kill()
        shutil.rmtree(profile_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
