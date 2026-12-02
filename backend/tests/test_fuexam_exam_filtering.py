"""
backend/tests/test_fuexam_exam_filtering.py
Kiểm thử toàn diện việc lọc đề theo môn và theo loại trên màn Chọn môn (fuexam + shared UI):
1. "PRJ302 - FA26 - PE - NO1 HCM" thuộc PRJ302 và KHÔNG thuộc HCM202 (không khớp chuỗi con).
2. Chọn Đề FE thì chỉ hiện FE và RE, tuyệt đối không có PE hay dòng "PE chưa hỗ trợ trên fuexam".
3. Môn không có PE (HCM202 từ fixture thật) không hiện nút "Đề PE (Thực hành)" và không hiện nội dung PE.
4. Môn có PE (PRJ302 từ fixture thật) hiện nút PE, và khi chọn Đề PE trên fuexam chỉ hiện thông báo ngắn, không liệt kê từng đề, không tính vào số đề N.
5. Áp dụng cho cả FUOverflow trên cùng component ScreenSelectSubject, và nhiều môn cùng lúc.
"""

import functools
import http.server
import json
import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from playwright.sync_api import sync_playwright

from backend.app.api import subjects as subjects_api
from backend.app.main import app
from backend.app.modules.crawler.fuexam_subjects import (
    classify_fuexam_thread_tokens,
    extract_fuexam_thread_subject_code,
    load_subject_map,
    parse_fuexam_forum_threads,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"
DIST_DIR = Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"


# ---------------------------------------------------------------------------
# 1. Unit tests: token-based subject matching & exam type classification
# ---------------------------------------------------------------------------


def test_subject_assignment_exact_first_token_no_substring():
    known_codes = set(load_subject_map().keys())
    assert "HCM202" in known_codes
    assert "PRJ302" in known_codes

    # "PRJ302 - FA26 - PE - NO1 HCM" phải thuộc PRJ302, KHÔNG thuộc HCM202
    assert extract_fuexam_thread_subject_code("PRJ302 - FA26 - PE - NO1 HCM", known_codes) == "PRJ302"
    assert extract_fuexam_thread_subject_code("prj302 - fa26 - pe - no1 hcm", known_codes) == "PRJ302"
    assert extract_fuexam_thread_subject_code("HCM202 - FA26 - FE - RE", known_codes) == "HCM202"

    # Không khớp chuỗi con hoặc full-text
    assert extract_fuexam_thread_subject_code("HCM - FA26 - FE", known_codes) is None
    assert extract_fuexam_thread_subject_code("Đề thi thử HCM202 FA26", known_codes) is None
    assert extract_fuexam_thread_subject_code("Tải ảnh", known_codes) is None


def test_classify_tokens_rejects_random_substrings():
    # Chữ "re" trong "Software", "pe" trong "Paper"/"Open", "fe" trong "Reference" KHÔNG phải token loại đề
    t_type, tags, _ = classify_fuexam_thread_tokens("PRJ302 - FA26 - Software Reference Paper Open")
    assert t_type is None
    assert tags == []

    # Token hợp lệ
    assert classify_fuexam_thread_tokens("HCM202 - FA26 - FE - RE", "Đề Thi FE")[:2] == ("FE", ["FE", "RE"])
    assert classify_fuexam_thread_tokens("HCM202 - SU26 - C1FE", "Đề Thi FE")[:2] == ("FE", ["FE"])
    assert classify_fuexam_thread_tokens("HCM202 - SU26 - B5 - FE", "Đề Thi FE")[:2] == ("FE", ["FE", "B5"])
    assert classify_fuexam_thread_tokens("PRJ302 - FA26 - PE - NO1 HCM", "Đề Thi PE")[:2] == ("PE", ["PE"])
    assert classify_fuexam_thread_tokens("PRN232 - SU26 - B5 - PE - RE - NO4", "Đề Thi PE")[:2] == (
        "PE",
        ["RE", "PE", "B5"],
    )


def test_parse_real_hcm202_and_prj302_fixtures_and_log_unknown(caplog):
    known_codes = set(load_subject_map().keys())
    hcm_html = (FIXTURES_DIR / "fuexam_hcm202_forum_real.html").read_text(encoding="utf-8")
    prj_html = (FIXTURES_DIR / "fuexam_prj302_forum_real.html").read_text(encoding="utf-8")

    # 1. HCM202 real fixture: 18 đề FE/RE, không có PE, không có PRJ302
    hcm_parsed = parse_fuexam_forum_threads(hcm_html, "HCM202", known_codes=known_codes)
    assert len(hcm_parsed) == 18
    assert all(item["assigned_subject"] == "HCM202" for item in hcm_parsed)
    assert all(item["exam_type"] == "FE" for item in hcm_parsed)
    assert any(item["id"] == 476 and item["title"] == "HCM202 - SU26 - C1FE" for item in hcm_parsed)

    # 2. PRJ302 real fixture: 2 đề FE + 6 đề PE (gồm #1347 PRJ302 - FA26 - PE - NO1 HCM)
    prj_parsed = parse_fuexam_forum_threads(prj_html, "PRJ302", known_codes=known_codes)
    assert len(prj_parsed) == 8
    assert sum(1 for item in prj_parsed if item["exam_type"] == "FE") == 2
    assert sum(1 for item in prj_parsed if item["exam_type"] == "PE") == 6
    t1347 = next(item for item in prj_parsed if item["id"] == 1347)
    assert t1347["title"] == "PRJ302 - FA26 - PE - NO1 HCM"
    assert t1347["assigned_subject"] == "PRJ302"
    assert t1347["exam_type"] == "PE"

    # 3. Giả lập thread PRJ302 #1347 và thread không rõ môn ("Tải ảnh" #857) bị lẫn vào trang HCM202:
    #    cả hai phải bị loại khỏi danh sách HCM202 và ghi log cảnh báo
    contaminated_html = hcm_html.replace(
        '<div class="structItemContainer">',
        '<div class="structItemContainer">'
        '<div class="structItem structItem--thread"><div class="structItem-title">'
        '<span class="label">Đề Thi PE</span>'
        '<a href="/threads/prj302-fa26-pe-no1-hcm.1347/">PRJ302 - FA26 - PE - NO1 HCM</a>'
        '</div></div>'
        '<div class="structItem structItem--thread"><div class="structItem-title">'
        '<a href="/threads/tai-anh.857/">Tải ảnh</a>'
        '</div></div>',
        1,
    )
    with caplog.at_level(logging.WARNING):
        cleaned = parse_fuexam_forum_threads(contaminated_html, "HCM202", known_codes=known_codes)

    assert all(item["id"] not in (1347, 857) for item in cleaned)
    assert len(cleaned) == 18
    assert any("1347" in rec.message and "PRJ302" in rec.message for rec in caplog.records)
    assert any("857" in rec.message and "không xác định được mã môn" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# 2. Backend API tests using real HTML fixtures (no hardcoded 1347/857)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_fuexam_hcm202_and_prj302_real_fixtures():
    hcm_html = (FIXTURES_DIR / "fuexam_hcm202_forum_real.html").read_text(encoding="utf-8")
    prj_html = (FIXTURES_DIR / "fuexam_prj302_forum_real.html").read_text(encoding="utf-8")

    class FakeSession:
        def get(self, url, timeout=15):
            if "hcm202" in url.lower():
                return SimpleNamespace(status_code=200, text=hcm_html)
            if "prj302" in url.lower():
                return SimpleNamespace(status_code=200, text=prj_html)
            return SimpleNamespace(status_code=404, text="")

    subjects_api._fuexam_crawled_cache.clear()
    with patch("backend.app.modules.crawler.fuexam_crawler.get_authenticated_session", return_value=FakeSession()):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # HCM202 exam-types: chỉ có FE, RE, B5; KHÔNG có PE
            r_hcm_types = await client.get("/api/subjects/HCM202/exam-types?platform=fuexam")
            assert r_hcm_types.status_code == 200
            hcm_types = r_hcm_types.json()
            assert hcm_types["has_fe"] is True
            assert hcm_types["has_pe"] is False
            assert hcm_types["available_types"] == ["FE", "RE", "B5"]
            assert hcm_types["counts"]["PE"] == 0
            assert hcm_types["counts"]["FE"] == 18

            # HCM202 FE: 18 đề FE/RE, không có PE, không có PRJ302 #1347, không có #857
            r_hcm_fe = await client.get("/api/subjects/HCM202/exams?platform=fuexam&type=FE")
            assert r_hcm_fe.status_code == 200
            hcm_fe = r_hcm_fe.json()
            assert len(hcm_fe) == 18
            assert all(e["exam_type"] == "FE" for e in hcm_fe)
            assert all("PRJ302" not in e["title"] for e in hcm_fe)
            assert all("PE chưa hỗ trợ" not in (e.get("warning") or "") for e in hcm_fe)
            # Thứ tự kỳ mới nhất trước: FA26 đầu tiên, SP24 cuối cùng
            assert hcm_fe[0]["term"] == "FA26"
            assert hcm_fe[-1]["term"] == "SP24"

            # HCM202 PE: rỗng
            r_hcm_pe = await client.get("/api/subjects/HCM202/exams?platform=fuexam&type=PE")
            assert r_hcm_pe.status_code == 200
            assert r_hcm_pe.json() == []

            # PRJ302 exam-types: có cả FE và PE
            r_prj_types = await client.get("/api/subjects/PRJ302/exam-types?platform=fuexam")
            assert r_prj_types.status_code == 200
            prj_types = r_prj_types.json()
            assert prj_types["has_fe"] is True
            assert prj_types["has_pe"] is True
            assert "PE" in prj_types["available_types"]
            assert prj_types["counts"]["FE"] == 2
            assert prj_types["counts"]["PE"] == 6

            # PRJ302 FE: chỉ 2 đề FE, không có PE
            r_prj_fe = await client.get("/api/subjects/PRJ302/exams?platform=fuexam&type=FE")
            assert r_prj_fe.status_code == 200
            prj_fe = r_prj_fe.json()
            assert len(prj_fe) == 2
            assert all(e["exam_type"] == "FE" for e in prj_fe)

            # PRJ302 PE: chỉ 6 đề PE (gồm #1347 PRJ302 - FA26 - PE - NO1 HCM)
            r_prj_pe = await client.get("/api/subjects/PRJ302/exams?platform=fuexam&type=PE")
            assert r_prj_pe.status_code == 200
            prj_pe = r_prj_pe.json()
            assert len(prj_pe) == 6
            assert all(e["exam_type"] == "PE" for e in prj_pe)
            assert any(e["id"] == 1347 and e["title"] == "PRJ302 - FA26 - PE - NO1 HCM" for e in prj_pe)


# ---------------------------------------------------------------------------
# 3. Playwright UI tests on compiled frontend/dist
# ---------------------------------------------------------------------------


class _SPAHandler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        url_path = self.path.split("?")[0]
        fs_path = Path(self.directory) / url_path.lstrip("/")
        if not fs_path.is_file() and not url_path.startswith("/assets/"):
            self.path = "/index.html"
        return super().do_GET()

    def log_message(self, format, *args):
        pass


class _DistServer:
    def __init__(self, directory: Path):
        self.directory = directory
        self.server = None
        self.thread = None
        self.port = 0

    def start(self):
        handler = functools.partial(_SPAHandler, directory=str(self.directory))
        self.server = http.server.HTTPServer(("127.0.0.1", 0), handler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()


@pytest.fixture(scope="module")
def ui_dist_server():
    assert (DIST_DIR / "index.html").exists(), "frontend/dist/index.html must exist"
    srv = _DistServer(DIST_DIR)
    srv.start()
    yield f"http://127.0.0.1:{srv.port}"
    srv.stop()


def _build_fixture_payloads():
    known_codes = set(load_subject_map().keys())
    hcm_html = (FIXTURES_DIR / "fuexam_hcm202_forum_real.html").read_text(encoding="utf-8")
    prj_html = (FIXTURES_DIR / "fuexam_prj302_forum_real.html").read_text(encoding="utf-8")
    hcm_parsed = parse_fuexam_forum_threads(hcm_html, "HCM202", known_codes=known_codes)
    prj_parsed = parse_fuexam_forum_threads(prj_html, "PRJ302", known_codes=known_codes)

    def to_exam_json(items):
        out = []
        for it in items:
            out.append({
                "id": it["id"],
                "subject_id": it["id"],
                "title": it["title"],
                "url": it["url"],
                "exam_type": it["exam_type"],
                "term": it["term"],
                "post_date": it["post_date"].isoformat() if it["post_date"] else None,
                "question_count": None,
                "compiled": False,
                "has_file": False,
                "missing_file": False,
                "download_url": None,
                "is_valid_exam": it["is_valid_exam"],
                "warning": it["warning"],
                "type_tags": it["type_tags"],
                "platform": "fuexam",
            })
        return out

    return to_exam_json(hcm_parsed), to_exam_json(prj_parsed)


def test_ui_fuexam_hcm202_no_pe_and_prj302_has_pe_and_multi_subject(ui_dist_server):
    """
    Playwright kiểm chứng đầy đủ trên giao diện thật (dùng dữ liệu từ fixture thật):
    - HCM202: không hiện nút Đề PE, không có nội dung PE, không có PRJ302, đếm đúng 4 đề FE.
    - PRJ302: hiện nút Đề PE; chọn FE chỉ thấy 2 đề FE; chọn PE chỉ hiện 1 thông báo ngắn và số đề = 0.
    - Chọn nhiều môn (HCM202 + PRJ302): hiện nút PE, nhưng chọn HCM202 ở PE báo HCM202 không có PE.
    """
    hcm_all, prj_all = _build_fixture_payloads()
    hcm_fe = [e for e in hcm_all if e["exam_type"] == "FE"]
    prj_fe = [e for e in prj_all if e["exam_type"] == "FE"]
    prj_pe = [e for e in prj_all if e["exam_type"] == "PE"]

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 840})
        page = context.new_page()

        page.route("**/api/health", lambda r: r.fulfill(status=200, content_type="application/json", body='{"status":"healthy"}'))
        page.route("**/api/settings*", lambda r: r.fulfill(status=200, content_type="application/json", body="{}"))
        page.route("**/api/jobs/active", lambda r: r.fulfill(status=200, content_type="application/json", body="null"))
        page.route("**/api/auth/fuexam/status", lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"logged_in": True, "status_code": "logged_in", "username": "Tester"}),
        ))
        page.route("**/api/subjects?*", lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "items": [
                    {"id": 204, "code": "HCM202", "name": "HCM202", "forum_url": "https://fuexam.me/forums/hcm202.204/", "exam_count": 0, "platform": "fuexam"},
                    {"id": 203, "code": "PRJ302", "name": "PRJ302", "forum_url": "https://fuexam.me/forums/prj302.203/", "exam_count": 0, "platform": "fuexam"},
                ],
                "total": 2,
            }),
        ))
        page.route("**/api/subjects/HCM202/exam-types*", lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "subject_code": "HCM202", "platform": "fuexam",
                "available_types": ["FE", "RE", "B5"], "has_fe": True, "has_pe": False,
                "counts": {"FE": len(hcm_fe), "RE": 5, "PE": 0, "B5": 5},
            }),
        ))
        page.route("**/api/subjects/PRJ302/exam-types*", lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "subject_code": "PRJ302", "platform": "fuexam",
                "available_types": ["FE", "PE", "B5"], "has_fe": True, "has_pe": True,
                "counts": {"FE": len(prj_fe), "RE": 0, "PE": len(prj_pe), "B5": 3},
            }),
        ))
        page.route("**/api/subjects/HCM202/exams*", lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps([] if "type=PE" in r.request.url else hcm_fe),
        ))
        page.route("**/api/subjects/PRJ302/exams*", lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(prj_pe if "type=PE" in r.request.url else prj_fe),
        ))

        page.add_init_script("localStorage.setItem('docxstacked_platform', 'fuexam');")
        page.goto(ui_dist_server)
        page.wait_for_selector("text=HCM202", timeout=6000)

        # 1. Chọn môn HCM202 (không có PE)
        page.locator("[data-testid='checkbox-subject-HCM202']").check()
        page.wait_for_selector("text=Danh sách đề FE của môn HCM202", timeout=5000)
        page.wait_for_timeout(300)

        body_text = page.locator("body").inner_text()
        assert "PRJ302 - FA26 - PE - NO1 HCM" not in body_text
        assert "PE chưa hỗ trợ trên fuexam" not in body_text
        assert page.locator("[data-testid='btn-exam-type-pe']").count() == 0
        assert "Đề PE (Thực hành)" not in body_text
        assert "1 môn · 4 đề FE · tạo 4 file .docx" in body_text
        assert page.locator("button:has-text('Bắt đầu soạn đề (4 đề)')").is_visible()

        # 2. Chọn thêm PRJ302 (có PE) -> nút PE hiện ra, tổng đề FE = 4 + 2 = 6
        page.locator("[data-testid='checkbox-subject-PRJ302']").check()
        page.wait_for_selector("text=Danh sách đề FE của môn PRJ302", timeout=5000)
        page.wait_for_selector("[data-testid='btn-exam-type-pe']", timeout=5000)

        body_text_prj = page.locator("body").inner_text()
        assert "PRJ302 - FA26 - PE - NO1 HCM" not in body_text_prj
        assert "2 môn · 6 đề FE · tạo 6 file .docx" in body_text_prj
        assert page.locator("button:has-text('Bắt đầu soạn đề (6 đề)')").is_visible()

        # 3. Nhấn Đề PE (Thực hành) trên PRJ302 -> chỉ hiện 1 thông báo ngắn, không liệt kê từng đề, số đề = 0
        page.click("[data-testid='btn-exam-type-pe']")
        page.wait_for_selector("[data-testid='fuexam-pe-unsupported-notice']", timeout=5000)
        notice_prj = page.locator("[data-testid='fuexam-pe-unsupported-notice']").inner_text()
        assert "chưa hỗ trợ" in notice_prj.lower()
        assert "PRJ302 - FA26 - PE - NO1 HCM" not in page.locator("body").inner_text()
        assert page.locator("button:has-text('Chưa có đề để biên soạn')").is_disabled()

        # 4. Khi đang ở PE, chuyển sang xem HCM202 -> báo HCM202 không có đề PE
        page.locator("[data-testid='subject-row-HCM202']").click()
        page.wait_for_selector("[data-testid='fuexam-pe-unsupported-notice']", timeout=5000)
        assert "Môn HCM202 không có đề PE" in page.locator("[data-testid='fuexam-pe-unsupported-notice']").inner_text()

        browser.close()


def test_ui_fuoverflow_hides_pe_when_subject_has_no_pe(ui_dist_server):
    """Cùng component ScreenSelectSubject trên FUOverflow cũng ẩn nút PE khi môn không có PE."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 840})
        page = context.new_page()

        page.route("**/api/health", lambda r: r.fulfill(status=200, content_type="application/json", body='{"status":"healthy"}'))
        page.route("**/api/settings*", lambda r: r.fulfill(status=200, content_type="application/json", body="{}"))
        page.route("**/api/jobs/active", lambda r: r.fulfill(status=200, content_type="application/json", body="null"))
        page.route("**/api/auth/status", lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"logged_in": True, "status_code": "logged_in", "auth_source": "extension", "username": "FUOUser"}),
        ))
        page.route("**/api/subjects?*", lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "items": [{"id": 1, "code": "HCM202", "name": "Tư tưởng Hồ Chí Minh", "forum_url": "https://fuoverflow.com/forums/HCM202/", "exam_count": 2, "platform": "fuoverflow"}],
                "total": 1,
            }),
        ))
        page.route("**/api/subjects/HCM202/exam-types*", lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "subject_code": "HCM202", "platform": "fuoverflow",
                "available_types": ["FE"], "has_fe": True, "has_pe": False,
                "counts": {"FE": 1, "RE": 0, "PE": 0, "B5": 0},
            }),
        ))
        page.route("**/api/subjects/HCM202/exams*", lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps([{
                "id": 9001, "subject_id": 1, "title": "HCM202 - FA26 - FE",
                "url": "https://fuoverflow.com/threads/9001/", "exam_type": "FE",
                "term": "FA26", "question_count": 50, "is_valid_exam": True, "platform": "fuoverflow",
            }]),
        ))

        page.add_init_script("""
            localStorage.setItem('docxstacked_platform', 'fuoverflow');
            window.__DOCXSTACKED_AUTH_LOGGED_IN__ = true;
            window.__DOCXSTACKED_AUTH_USERNAME__ = "FUOUser";
        """)
        page.goto(ui_dist_server)
        page.wait_for_selector("text=HCM202", timeout=6000)
        page.click("text=HCM202")
        page.wait_for_selector("text=HCM202 - FA26 - FE", timeout=5000)
        assert page.locator("[data-testid='btn-exam-type-pe']").count() == 0

        browser.close()
