"""Integration and unit tests for per-client_id Fuexam RAM session isolation and 1043 Q24 colon fix."""
import glob
import logging
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from backend.app.main import app
from backend.app.modules.auth.fuexam_session_store import (
    CLIENT_ID_HEADER,
    FuexamSessionStore,
    fuexam_session_store,
)


@pytest.fixture(autouse=True)
def _clean_store():
    fuexam_session_store.clear_all()
    yield
    fuexam_session_store.clear_all()


@pytest.mark.asyncio
async def test_client_a_sync_does_not_leak_to_client_b(caplog):
    secret_cookie_val = "SUPER_SECRET_XF_USER_VALUE_987654"
    payload = {
        "cookies": [
            {"name": "xf_user", "value": secret_cookie_val, "domain": "fuexam.me", "path": "/"},
            {"name": "xf_session", "value": "SECRET_SESS_123", "domain": "fuexam.me", "path": "/"},
        ]
    }
    from unittest.mock import MagicMock
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.text = '<html data-logged-in="true"><span class="p-navgroup-linkText">user_alpha</span></html>'
    with caplog.at_level(logging.INFO), patch(
        "requests.get",
        return_value=mock_resp,
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp_a = await client.post(
                "/api/auth/fuexam/extension-session",
                json=payload,
                headers={
                    CLIENT_ID_HEADER: "client-A-edge",
                    "X-DocxStacked-Ext": "kicplcdfmbcfjildbbimpfiljlmfokea",
                },
            )
            assert resp_a.status_code == 200

            status_a = await client.get("/api/auth/fuexam/status", headers={CLIENT_ID_HEADER: "client-A-edge"})
            assert status_a.status_code == 200
            assert status_a.json()["logged_in"] is True
            assert status_a.json()["username"]

            status_b = await client.get("/api/auth/fuexam/status", headers={CLIENT_ID_HEADER: "client-B-chrome"})
            assert status_b.status_code == 200
            assert status_b.json()["logged_in"] is False

    # Ensure cookie values are NEVER logged
    assert secret_cookie_val not in caplog.text
    assert "SECRET_SESS_123" not in caplog.text


@pytest.mark.asyncio
async def test_logout_a_does_not_affect_b():
    fuexam_session_store.set_session(
        "client-A",
        [{"name": "xf_user", "value": "val_A"}],
        username="userA",
    )
    fuexam_session_store.set_session(
        "client-B",
        [{"name": "xf_user", "value": "val_B"}],
        username="userB",
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        logout_a = await client.post("/api/auth/fuexam/logout", headers={CLIENT_ID_HEADER: "client-A"})
        assert logout_a.status_code == 200

        status_a = await client.get("/api/auth/fuexam/status", headers={CLIENT_ID_HEADER: "client-A"})
        assert status_a.json()["logged_in"] is False

        status_b = await client.get("/api/auth/fuexam/status", headers={CLIENT_ID_HEADER: "client-B"})
        assert status_b.json()["logged_in"] is True
        assert status_b.json()["username"] == "userB"


def test_ttl_expiration_and_extend():
    store = FuexamSessionStore(ttl_seconds=1, max_sessions=10)
    store.set_session("c1", [{"name": "xf_user", "value": "v1"}], ttl_seconds=1)
    assert store.get_cookies("c1") is not None
    assert store.extend_ttl("c1", extra_seconds=5) is True
    time.sleep(1.1)
    # Still alive because extended by 5s
    assert store.get_cookies("c1") is not None

    store.set_session("c2", [{"name": "xf_user", "value": "v2"}], ttl_seconds=0)
    assert store.get_cookies("c2") is None


def test_1043_q24_colon_not_clipped():
    from backend.app.modules.export.image_cropper import crop_question_single

    matches = glob.glob("data/cache/fuexam/**/hcm202-sp24-b5-fe_024-webp.webp", recursive=True)
    if not matches:
        pytest.skip("1043 Q24 raw image not present in data/cache")
    res = crop_question_single(Path(matches[0]))
    # Colon at x=1165..1167 must be included (box[2] >= 1168)
    assert res.box[2] >= 1168, f"Q24 right edge {res.box[2]} clipped colon"


@pytest.mark.asyncio
async def test_cors_preflight_allows_x_docxstacked_client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.options(
            "/api/auth/fuexam/status",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "X-DocxStacked-Client",
            },
        )
        assert resp.status_code == 200
        allow_headers = resp.headers.get("access-control-allow-headers", "").lower()
        assert "x-docxstacked-client" in allow_headers or "*" in allow_headers


@pytest.mark.asyncio
async def test_fuexam_status_reason_fields():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r_no_hdr = await client.get("/api/auth/fuexam/status")
        assert r_no_hdr.status_code == 200
        assert r_no_hdr.json()["reason"] == "extension_not_paired"

        r_no_sess = await client.get("/api/auth/fuexam/status", headers={CLIENT_ID_HEADER: "unpaired-123"})
        assert r_no_sess.status_code == 200
        assert r_no_sess.json()["reason"] == "no_session"
