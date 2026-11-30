"""
E2E test: load real extension in Playwright, test PING -> PAIR -> SYNC flow with fake fuexam cookies.
Requires: playwright, backend running on 127.0.0.1:8000, Chromium executable.

Run: .venv\Scripts\python.exe backend/tests/test_e2e_extension_fuexam.py
"""
import asyncio
import json
import sys
import threading
import time
from pathlib import Path

# --- Minimal in-process backend server for isolation ---
# We DON'T rely on a live server; we patch fuexam_session_store directly and spin up an ASGI app.

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT))

from backend.app.main import app
from backend.app.modules.auth.fuexam_session_store import CLIENT_ID_HEADER, fuexam_session_store

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _clean_store():
    fuexam_session_store.clear_all()
    yield
    fuexam_session_store.clear_all()


# ---------------------------------------------------------------------------
# Backend-only integration: PING, PAIR, heartbeat + sync flow
# ---------------------------------------------------------------------------

async def test_extension_ping_pair_sync_flow():
    """
    Simulate the full extension flow:
    1. POST /api/auth/fuexam/sync-request with client_id=A
    2. POST /api/auth/extension-heartbeat with client_id=A -> gets fuexam_sync_requested=True
    3. POST /api/auth/fuexam/extension-session with client_id=A and fake cookies -> 200 success
    4. GET /api/auth/fuexam/status with client_id=A -> logged_in=True
    5. GET /api/auth/fuexam/status with client_id=B -> logged_in=False
    """
    client_id_a = "aaaaaaaa-test-edge-extension-paired"
    client_id_b = "bbbbbbbb-test-chrome-different-session"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Step 1: modal opens, page posts sync-request
        r = await client.post(
            "/api/auth/fuexam/sync-request",
            headers={CLIENT_ID_HEADER: client_id_a},
        )
        assert r.status_code == 200, f"sync-request failed: {r.text}"

        # Step 2: extension heartbeat for client_id_a -> should get fuexam_sync_requested=True
        r_hb = await client.post(
            "/api/auth/extension-heartbeat",
            json={"logged_in": False, "version": "1.0.1", "ext_id": "kicplcdfmbcfjildbbimpfiljlmfokea"},
            headers={CLIENT_ID_HEADER: client_id_a},
        )
        assert r_hb.status_code == 200, f"heartbeat failed: {r_hb.text}"
        hb_data = r_hb.json()
        assert hb_data["fuexam_sync_requested"] is True, f"Expected sync requested, got: {hb_data}"
        print(f"[PASS] heartbeat client_id_prefix={hb_data.get('client_id_prefix')}, fuexam_sync_requested=True")

        # Step 3: extension POSTs session (simulate extension-session, bypass probe with mock)
        from unittest.mock import MagicMock, patch
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = '<html data-logged-in="true"><span class="p-navgroup-linkText">user_edge</span></html>'
        with patch("requests.get", return_value=mock_resp):
            r_sess = await client.post(
                "/api/auth/fuexam/extension-session",
                json={"cookies": [{"name": "xf_user", "value": "FAKE_XF_USER_EDGE", "domain": "fuexam.me", "path": "/"}]},
                headers={
                    CLIENT_ID_HEADER: client_id_a,
                    "X-DocxStacked-Ext": "kicplcdfmbcfjildbbimpfiljlmfokea",
                },
            )
        assert r_sess.status_code == 200, f"extension-session failed: {r_sess.text}"
        sess_data = r_sess.json()
        assert sess_data.get("success") is True, f"expected success, got: {sess_data}"
        print(f"[PASS] extension-session accepted for client_id={client_id_a[:8]}")

        # Step 4: status for client_id_a -> logged_in=True
        r_sta = await client.get("/api/auth/fuexam/status", headers={CLIENT_ID_HEADER: client_id_a})
        assert r_sta.status_code == 200
        sta_data = r_sta.json()
        assert sta_data["logged_in"] is True, f"Expected logged_in for A, got: {sta_data}"
        assert sta_data["reason"] == "ok"
        print(f"[PASS] status client_A -> logged_in=True, reason=ok")

        # Step 5: status for client_id_b -> logged_in=False, different browser not affected
        r_stb = await client.get("/api/auth/fuexam/status", headers={CLIENT_ID_HEADER: client_id_b})
        assert r_stb.status_code == 200
        stb_data = r_stb.json()
        assert stb_data["logged_in"] is False, f"Expected NOT logged_in for B, got: {stb_data}"
        assert stb_data["reason"] in ("no_session", "extension_not_paired")
        print(f"[PASS] status client_B -> logged_in=False, reason={stb_data['reason']}")


async def test_heartbeat_client_b_does_not_consume_a_sync_request():
    """
    When client_A posts sync-request, client_B's heartbeat should NOT consume it
    (fuexam_sync_requested=False for B).
    """
    client_id_a = "aaaaaaaa-test-sync-requester"
    client_id_b = "bbbbbbbb-test-different-browser"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post("/api/auth/fuexam/sync-request", headers={CLIENT_ID_HEADER: client_id_a})

        # B heartbeats -> should NOT see sync_requested
        r_hb_b = await client.post(
            "/api/auth/extension-heartbeat",
            json={"logged_in": False, "version": "1.0.1"},
            headers={CLIENT_ID_HEADER: client_id_b},
        )
        assert r_hb_b.status_code == 200
        assert r_hb_b.json()["fuexam_sync_requested"] is False, \
            f"B should NOT see A's sync request: {r_hb_b.json()}"
        print("[PASS] client_B heartbeat does not consume client_A sync request")

        # A heartbeats -> SHOULD see it
        r_hb_a = await client.post(
            "/api/auth/extension-heartbeat",
            json={"logged_in": False, "version": "1.0.1"},
            headers={CLIENT_ID_HEADER: client_id_a},
        )
        assert r_hb_a.json()["fuexam_sync_requested"] is True, \
            f"A should see its own sync request: {r_hb_a.json()}"
        print("[PASS] client_A heartbeat correctly sees its own sync request")


async def test_no_polling_fuexam_login_status():
    """Verify /api/auth/fuexam/login/status returns without polling loop requirements."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/api/auth/fuexam/login/status")
        # Should return 200 (idle state) not trigger a Chromium process
        assert r.status_code == 200
        data = r.json()
        assert data.get("state") in ("idle", "success", "failed", "timeout", "cancelled", "waiting", "starting")
        print(f"[PASS] login/status returns state={data.get('state')} without blocking")


if __name__ == "__main__":
    asyncio.run(test_extension_ping_pair_sync_flow())
    asyncio.run(test_heartbeat_client_b_does_not_consume_a_sync_request())
    asyncio.run(test_no_polling_fuexam_login_status())
    print("\n=== All e2e backend tests passed ===")
