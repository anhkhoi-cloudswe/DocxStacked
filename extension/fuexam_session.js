/**
 * extension/fuexam_session.js
 * Module đồng bộ phiên đăng nhập fuexam.me cho extension DocxStacked.
 *
 * Quy tắc bảo mật:
 * 1. TUYỆT ĐỐI không log giá trị cookie (xf_user, xf_session, xf_csrf).
 * 2. Chỉ trích xuất cookies: xf_user, xf_session, xf_csrf, cf_clearance.
 * 3. Gửi về backend qua POST /api/auth/fuexam/extension-session với X-DocxStacked-Client.
 *
 * Cấu trúc top-level (MV3 Service Worker):
 *   - Tất cả hàm helper định nghĩa trước khi dùng.
 *   - MỘT listener onMessageExternal duy nhất xử lý PING, DOCXSTACKED_PAIR_CLIENT_ID, TRIGGER_FUEXAM_SYNC.
 *   - Alarm và cookie-change listener ở top-level.
 *   - Không có bất kỳ listener thứ hai nào.
 */

// --- Import FUOverflow service worker (không thay đổi) ---
importScripts("background.js");

console.info("[DocxStacked Fuexam] Service worker đã khởi động (v" + (chrome.runtime.getManifest().version || "?") + ")");

// --- Constants ---
const BACKEND_BASE_URL = "http://127.0.0.1:8000";
const EXT_HEADER = "kicplcdfmbcfjildbbimpfiljlmfokea";
const ALLOWED_COOKIE_NAMES = new Set(["xf_user", "xf_session", "xf_csrf", "cf_clearance"]);

let isSyncingFuexam = false;

// =========================================================================
// HELPER: lấy client_id đã ghép đôi với trang DocxStacked
// Thứ tự ưu tiên:
//   1. chrome.storage.local (đã lưu từ lần ghép trước)
//   2. scripting vào tab localhost:5173 / localhost:8000 để đọc localStorage
// KHÔNG tự sinh UUID - nếu không có thì trả null.
// =========================================================================
async function getDocxStackedClientId() {
  try {
    const stored = await chrome.storage.local.get(["docxstacked_client_id"]);
    if (stored.docxstacked_client_id) {
      return stored.docxstacked_client_id;
    }
  } catch (e) {
    console.warn("[DocxStacked Fuexam] chrome.storage.local.get lỗi:", e.message);
  }

  // Fallback: đọc từ tab DocxStacked đang mở
  try {
    const tabs = await chrome.tabs.query({ url: ["http://localhost:5173/*", "http://127.0.0.1:5173/*", "http://localhost:8000/*", "http://127.0.0.1:8000/*"] });
    for (const tab of tabs) {
      if (!tab.id) continue;
      try {
        const results = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          func: () => window.localStorage.getItem("docxstacked_client_id"),
        });
        const val = results && results[0] && results[0].result;
        if (val) {
          await chrome.storage.local.set({ docxstacked_client_id: val });
          console.info("[DocxStacked Fuexam] Đọc client_id từ tab:", val.slice(0, 8));
          return val;
        }
      } catch (_) {}
    }
  } catch (e) {
    console.warn("[DocxStacked Fuexam] Không thể đọc tab localStorage:", e.message);
  }

  console.warn("[DocxStacked Fuexam] Chưa ghép đôi với trang DocxStacked - client_id=null");
  return null;
}

// =========================================================================
// HELPER: lấy ingest token từ storage hoặc backend
// =========================================================================
async function getOrFetchIngestToken() {
  try {
    const data = await chrome.storage.local.get(["ingestToken"]);
    if (data && data.ingestToken && data.ingestToken.trim()) {
      return data.ingestToken.trim();
    }
    const resp = await fetch(`${BACKEND_BASE_URL}/api/settings`);
    if (resp.ok) {
      const json = await resp.json();
      const token = json.extension?.ingest_token;
      if (token) {
        await chrome.storage.local.set({ ingestToken: token });
        return token;
      }
    }
  } catch (_) {}
  return "";
}

// =========================================================================
// CORE: đồng bộ phiên fuexam.me lên backend
// =========================================================================
async function syncFuexamSession() {
  if (isSyncingFuexam) {
    console.info("[DocxStacked Fuexam] Đang đồng bộ, bỏ qua yêu cầu trùng.");
    return { ok: false, message: "Đang đồng bộ..." };
  }
  isSyncingFuexam = true;
  console.info("[DocxStacked Fuexam] Bắt đầu đồng bộ phiên fuexam.me...");

  try {
    const clientId = await getDocxStackedClientId();
    if (!clientId) {
      console.warn("[DocxStacked Fuexam] extension_not_paired: không có client_id.");
      isSyncingFuexam = false;
      return { ok: false, reason: "extension_not_paired", message: "Extension chưa ghép đôi với trang DocxStacked. Hãy mở lại trang." };
    }
    console.info("[DocxStacked Fuexam] Dùng client_id:", clientId.slice(0, 8));

    const allCookies = await chrome.cookies.getAll({ domain: "fuexam.me" });
    if (!allCookies || allCookies.length === 0) {
      isSyncingFuexam = false;
      console.warn("[DocxStacked Fuexam] Không tìm thấy cookie fuexam.me.");
      return { ok: false, message: "Không tìm thấy cookie nào cho domain fuexam.me." };
    }

    const relevantCookies = allCookies
      .filter((c) => ALLOWED_COOKIE_NAMES.has(c.name))
      .map((c) => ({
        name: c.name,
        value: c.value,
        domain: c.domain,
        path: c.path,
        secure: c.secure,
        httpOnly: c.httpOnly,
        sameSite: c.sameSite,
        expirationDate: c.expirationDate,
      }));

    const hasXfUser = relevantCookies.some((c) => c.name === "xf_user" && c.value && c.value.trim().length > 0);
    if (!hasXfUser) {
      isSyncingFuexam = false;
      console.warn("[DocxStacked Fuexam] Thiếu xf_user - chưa đăng nhập fuexam.me.");
      return { ok: false, message: "Chưa đăng nhập fuexam.me trên trình duyệt (thiếu xf_user)." };
    }

    const ingestToken = await getOrFetchIngestToken();
    const headers = {
      "Content-Type": "application/json",
      "X-DocxStacked-Ext": EXT_HEADER,
      "X-DocxStacked-Client": clientId,
    };
    if (ingestToken) headers["X-Ingest-Token"] = ingestToken;

    console.info("[DocxStacked Fuexam] POST /api/auth/fuexam/extension-session client=", clientId.slice(0, 8));
    const res = await fetch(`${BACKEND_BASE_URL}/api/auth/fuexam/extension-session`, {
      method: "POST",
      headers,
      body: JSON.stringify({ cookies: relevantCookies }),
    });
    console.info("[DocxStacked Fuexam] extension-session HTTP:", res.status);

    const data = await res.json().catch(() => ({}));
    isSyncingFuexam = false;
    if (res.ok && data.success) {
      console.info("[DocxStacked Fuexam] Đồng bộ thành công, tài khoản:", data.username || "?");
      return { ok: true, username: data.username };
    } else {
      console.warn("[DocxStacked Fuexam] Backend từ chối:", data.detail || data.message || "?");
      return { ok: false, message: data.detail || data.message };
    }
  } catch (err) {
    isSyncingFuexam = false;
    console.warn("[DocxStacked Fuexam] Lỗi kết nối đồng bộ:", err.message);
    return { ok: false, message: err.message };
  }
}

// =========================================================================
// HEARTBEAT: kiểm tra backend có cờ fuexam_sync_requested cho client_id không
// =========================================================================
async function checkBackendFuexamSyncRequest() {
  console.info("[DocxStacked Fuexam] Alarm chạy: checkBackendFuexamSyncRequest");
  const clientId = await getDocxStackedClientId();
  if (!clientId) {
    console.info("[DocxStacked Fuexam] Alarm: không có client_id, bỏ qua heartbeat.");
    return;
  }
  try {
    const res = await fetch(`${BACKEND_BASE_URL}/api/auth/extension-heartbeat`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-DocxStacked-Client": clientId,
      },
      body: JSON.stringify({
        ext_id: chrome.runtime.id,
        version: chrome.runtime.getManifest().version,
      }),
    });
    console.info("[DocxStacked Fuexam] heartbeat HTTP:", res.status, "client=", clientId.slice(0, 8));
    if (res.ok) {
      const data = await res.json();
      if (data && (data.fuexam_sync_requested || data.fueuxam_sync_requested)) {
        console.info("[DocxStacked Fuexam] Backend yêu cầu đồng bộ - gọi syncFuexamSession");
        await syncFuexamSession();
      }
    }
  } catch (e) {
    console.info("[DocxStacked Fuexam] heartbeat lỗi (backend offline?):", e.message);
  }
}

// =========================================================================
// TOP-LEVEL LISTENERS (MV3 - đăng ký một lần duy nhất)
// =========================================================================

// --- Alarm: heartbeat định kỳ 15 giây ---
chrome.alarms.create("fuexam_sync_check_alarm", { periodInMinutes: 0.25 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === "fuexam_sync_check_alarm") {
    checkBackendFuexamSyncRequest();
  }
});
console.info("[DocxStacked Fuexam] Listener alarm đã đăng ký: fuexam_sync_check_alarm");

// --- Cookie change: đồng bộ ngay khi xf_user/xf_session thay đổi ---
if (chrome.cookies && chrome.cookies.onChanged) {
  chrome.cookies.onChanged.addListener((changeInfo) => {
    if (
      changeInfo.cookie &&
      changeInfo.cookie.domain &&
      changeInfo.cookie.domain.includes("fuexam.me") &&
      ["xf_user", "xf_session"].includes(changeInfo.cookie.name) &&
      !changeInfo.removed
    ) {
      console.info("[DocxStacked Fuexam] Cookie fuexam.me thay đổi:", changeInfo.cookie.name, "- kích hoạt đồng bộ");
      checkBackendFuexamSyncRequest();
    }
  });
  console.info("[DocxStacked Fuexam] Listener cookies.onChanged đã đăng ký");
}

// --- onMessageExternal: MỘT LISTENER DUY NHẤT cho PING, PAIR, SYNC ---
chrome.runtime.onMessageExternal.addListener((message, _sender, sendResponse) => {
  if (!message || !message.type) return false;

  if (message.type === "PING") {
    console.info("[DocxStacked Fuexam] Nhận PING từ trang");
    sendResponse({ ok: true, version: chrome.runtime.getManifest().version, extId: chrome.runtime.id });
    return false;
  }

  if (message.type === "DOCXSTACKED_PAIR_CLIENT_ID" && message.clientId) {
    const cid = String(message.clientId);
    chrome.storage.local.set({ docxstacked_client_id: cid }, () => {
      console.info("[DocxStacked Fuexam] Ghép đôi client_id:", cid.slice(0, 8));
      sendResponse({ ok: true, clientId: cid, version: chrome.runtime.getManifest().version });
    });
    return true; // async
  }

  if (message.type === "TRIGGER_FUEXAM_SYNC" || message.type === "SYNC_FUEXAM_SESSION") {
    console.info("[DocxStacked Fuexam] Nhận yêu cầu đồng bộ từ trang");
    syncFuexamSession()
      .then((res) => sendResponse(res))
      .catch((err) => sendResponse({ ok: false, message: String(err) }));
    return true; // async
  }

  return false;
});
console.info("[DocxStacked Fuexam] Listener onMessageExternal đã đăng ký (duy nhất)");
