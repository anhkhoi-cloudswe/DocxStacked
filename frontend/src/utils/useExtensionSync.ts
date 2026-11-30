/**
 * useExtensionSync.ts
 * Page-driven PING -> PAIR -> SYNC flow with step-by-step diagnostics.
 * Heartbeat is ONLY a fallback; the page initiates every sync.
 */
import { useState, useCallback, useRef } from 'react';
import { getClientId, CLIENT_ID_HEADER } from './clientId';

export type SyncStepStatus = 'pending' | 'running' | 'ok' | 'fail' | 'skip';

export interface SyncStep {
  key: string;
  label: string;
  status: SyncStepStatus;
  detail?: string;
}

export interface ExtensionSyncState {
  steps: SyncStep[];
  running: boolean;
  done: boolean;
  success: boolean;
  username?: string;
  error?: string;
}

function makeSteps(): SyncStep[] {
  return [
    { key: 'ping', label: 'PING extension', status: 'pending' },
    { key: 'pair', label: 'Ghép đôi client_id', status: 'pending' },
    { key: 'sync', label: 'Đồng bộ phiên fuexam.me', status: 'pending' },
    { key: 'verify', label: 'Xác nhận backend', status: 'pending' },
  ];
}

type CR = typeof window & {
  chrome?: {
    runtime?: {
      sendMessage: (extId: string, msg: unknown, cb: (res: unknown) => void) => void;
      lastError?: { message?: string };
    };
  };
};

function sendExtMsg(extId: string, msg: unknown, timeoutMs = 10000): Promise<{ ok: boolean; res?: unknown; err?: string }> {
  return new Promise((resolve) => {
    const cr = window as CR;
    if (!cr.chrome?.runtime?.sendMessage) {
      resolve({ ok: false, err: 'chrome.runtime.sendMessage không tồn tại (Extension chưa cài hoặc không active)' });
      return;
    }
    let settled = false;
    const timer = setTimeout(() => {
      if (!settled) { settled = true; resolve({ ok: false, err: `Timeout ${timeoutMs / 1000}s — extension không phản hồi` }); }
    }, timeoutMs);
    try {
      cr.chrome.runtime.sendMessage(extId, msg, (res: unknown) => {
        clearTimeout(timer);
        if (settled) return;
        settled = true;
        const le = (window as CR).chrome?.runtime?.lastError;
        if (le) {
          resolve({ ok: false, err: le.message || String(le) });
        } else {
          resolve({ ok: true, res });
        }
      });
    } catch (e) {
      clearTimeout(timer);
      if (!settled) { settled = true; resolve({ ok: false, err: String(e) }); }
    }
  });
}

export function useExtensionSync(extensionId: string) {
  const [state, setState] = useState<ExtensionSyncState>({
    steps: makeSteps(),
    running: false,
    done: false,
    success: false,
  });
  const runningRef = useRef(false);

  const setStep = useCallback((key: string, patch: Partial<SyncStep>) => {
    setState((prev) => ({
      ...prev,
      steps: prev.steps.map((s) => (s.key === key ? { ...s, ...patch } : s)),
    }));
  }, []);

  const run = useCallback(async () => {
    if (runningRef.current) return;
    runningRef.current = true;
    const clientId = getClientId();
    setState({ steps: makeSteps(), running: true, done: false, success: false });

    // ── Step 1: PING ──────────────────────────────────────────────────
    setStep('ping', { status: 'running', detail: `Gửi PING tới ${extensionId.slice(0, 8)}…` });
    const pingResult = await sendExtMsg(extensionId, { type: 'PING' }, 8000);
    if (!pingResult.ok) {
      setStep('ping', { status: 'fail', detail: pingResult.err });
      setStep('pair', { status: 'skip', detail: 'Bỏ qua (PING thất bại)' });
      setStep('sync', { status: 'skip', detail: 'Bỏ qua' });
      setStep('verify', { status: 'skip', detail: 'Bỏ qua' });
      setState((p) => ({ ...p, running: false, done: true, success: false, error: pingResult.err }));
      runningRef.current = false;
      return;
    }
    const pingData = pingResult.res as { version?: string; extId?: string } | undefined;
    const realExtId = pingData?.extId || '(không có extId trong phản hồi)';
    setStep('ping', { status: 'ok', detail: `version=${pingData?.version || '?'}, realExtId=${realExtId.slice(0, 8)}` });

    // ── Step 2: PAIR ──────────────────────────────────────────────────
    setStep('pair', { status: 'running', detail: `client_id trang: ${clientId.slice(0, 8)}…` });
    const pairResult = await sendExtMsg(extensionId, { type: 'DOCXSTACKED_PAIR_CLIENT_ID', clientId }, 8000);
    if (!pairResult.ok) {
      setStep('pair', { status: 'fail', detail: pairResult.err });
      setStep('sync', { status: 'skip', detail: 'Bỏ qua (ghép đôi thất bại)' });
      setStep('verify', { status: 'skip', detail: 'Bỏ qua' });
      setState((p) => ({ ...p, running: false, done: true, success: false, error: pairResult.err }));
      runningRef.current = false;
      return;
    }
    const pairedCid = (pairResult.res as { clientId?: string } | undefined)?.clientId;
    setStep('pair', { status: 'ok', detail: `Ghép đôi OK — ext lưu client_id=${pairedCid ? pairedCid.slice(0, 8) : '?'}` });

    // ── Step 3: SYNC ──────────────────────────────────────────────────
    setStep('sync', { status: 'running', detail: 'Extension đọc cookie fuexam.me…' });
    const syncResult = await sendExtMsg(extensionId, { type: 'TRIGGER_FUEXAM_SYNC' }, 20000);
    if (!syncResult.ok) {
      setStep('sync', { status: 'fail', detail: syncResult.err });
      setStep('verify', { status: 'skip', detail: 'Bỏ qua' });
      setState((p) => ({ ...p, running: false, done: true, success: false, error: syncResult.err }));
      runningRef.current = false;
      return;
    }
    const syncData = syncResult.res as { ok?: boolean; message?: string; reason?: string; username?: string } | undefined;
    if (!syncData?.ok) {
      const msg = syncData?.message || syncData?.reason || 'Extension từ chối đồng bộ';
      setStep('sync', { status: 'fail', detail: msg });
      setStep('verify', { status: 'skip', detail: 'Bỏ qua' });
      setState((p) => ({ ...p, running: false, done: true, success: false, error: msg }));
      runningRef.current = false;
      return;
    }
    setStep('sync', { status: 'ok', detail: `Extension gửi cookies — username=${syncData.username || '?'}` });

    // ── Step 4: VERIFY via backend status ─────────────────────────────
    setStep('verify', { status: 'running', detail: 'GET /api/auth/fuexam/status…' });
    try {
      const r = await fetch('/api/auth/fuexam/status', {
        headers: { [CLIENT_ID_HEADER]: clientId },
      });
      const data = await r.json() as { logged_in?: boolean; username?: string; reason?: string };
      if (data.logged_in && data.username) {
        setStep('verify', { status: 'ok', detail: `logged_in=true, user=${data.username}` });
        setState((p) => ({ ...p, running: false, done: true, success: true, username: data.username }));
      } else {
        const detail = `logged_in=${data.logged_in}, reason=${data.reason}`;
        setStep('verify', { status: 'fail', detail });
        setState((p) => ({ ...p, running: false, done: true, success: false, error: detail }));
      }
    } catch (e) {
      const msg = `Không gọi được backend: ${String(e)}`;
      setStep('verify', { status: 'fail', detail: msg });
      setState((p) => ({ ...p, running: false, done: true, success: false, error: msg }));
    }
    runningRef.current = false;
  }, [extensionId, setStep]);

  const reset = useCallback(() => {
    runningRef.current = false;
    setState({ steps: makeSteps(), running: false, done: false, success: false });
  }, []);

  return { state, run, reset };
}
