const CLIENT_ID_STORAGE_KEY = 'docxstacked_client_id';
export const CLIENT_ID_HEADER = 'X-DocxStacked-Client';

function generateUuid(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    const v = c === 'x' ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

export function getClientId(): string {
  try {
    let id = localStorage.getItem(CLIENT_ID_STORAGE_KEY);
    if (!id) {
      id = generateUuid();
      localStorage.setItem(CLIENT_ID_STORAGE_KEY, id);
    }
    return id;
  } catch {
    return generateUuid();
  }
}

export const EXTENSION_ID = 'kicplcdfmbcfjildbbimpfiljlmfokea';

export function pairExtensionWithClientId(): Promise<boolean> {
  return new Promise((resolve) => {
    try {
      const w = window as unknown as { chrome?: { runtime?: { sendMessage?: (id: string, msg: unknown, cb?: (res: unknown) => void) => void; lastError?: unknown } } };
      if (!w.chrome?.runtime?.sendMessage) {
        resolve(false);
        return;
      }
      w.chrome.runtime.sendMessage(
        EXTENSION_ID,
        { type: 'DOCXSTACKED_PAIR_CLIENT_ID', clientId: getClientId() },
        (res: unknown) => {
          if (w.chrome?.runtime?.lastError) {
            resolve(false);
            return;
          }
          resolve(Boolean((res as { ok?: boolean } | undefined)?.ok));
        },
      );
    } catch {
      resolve(false);
    }
  });
}

let installed = false;

export function installClientIdFetchInterceptor(): void {
  if (installed || typeof window === 'undefined') return;
  installed = true;

  const clientId = getClientId();
  (window as unknown as Record<string, unknown>).__DOCXSTACKED_CLIENT_ID__ = clientId;
  void pairExtensionWithClientId();

  const originalFetch = window.fetch.bind(window);
  window.fetch = (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
    if (url.startsWith('/api') || url.includes('localhost:8000/api') || url.includes('127.0.0.1:8000/api')) {
      const headers = new Headers(init?.headers || (input instanceof Request ? input.headers : undefined));
      if (!headers.has(CLIENT_ID_HEADER)) {
        headers.set(CLIENT_ID_HEADER, getClientId());
      }
      return originalFetch(input, { ...init, headers });
    }
    return originalFetch(input, init);
  };
}
