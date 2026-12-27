const BASE = import.meta.env.BASE_URL.replace(/\/$/, '');
const ADMIN_KEY_STORAGE = 'freellmapi.adminKey';

/** Error raised by `apiFetch`. `type` is the server's machine-readable type. */
export class ApiError extends Error {
  readonly status: number;
  readonly type: string | undefined;

  constructor(message: string, status: number, type?: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.type = type;
  }
}

/** Admin routes — everything under /api/ except the public ping. */
export function isAdminRoute(path: string): boolean {
  return path.startsWith('/api/') && path !== '/api/ping';
}

/**
 * True when an admin route refused because no valid Admin key is present:
 * none configured on the server (503 admin_not_configured) or the stored one
 * is missing/wrong (401). Retrying cannot fix either — unlock instead.
 */
export function isLockedError(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    (error.type === 'admin_not_configured' || error.status === 401)
  );
}

/** The Admin key this browser holds, or '' while locked. */
export function getAdminKey(): string {
  return localStorage.getItem(ADMIN_KEY_STORAGE) ?? '';
}

/**
 * Remember the Admin key ("Unlock"). `''` forgets it ("Lock") — the dashboard
 * is locked again, which is also the default on a fresh browser.
 */
export function setAdminKey(key: string): void {
  const trimmed = key.trim();
  if (trimmed) localStorage.setItem(ADMIN_KEY_STORAGE, trimmed);
  else localStorage.removeItem(ADMIN_KEY_STORAGE);
}

export async function apiFetch<T>(path: string, options?: RequestInit): Promise<T> {
  const { headers: extraHeaders, ...rest } = options ?? {};
  const adminKey = getAdminKey();
  const res = await fetch(`${BASE}${path}`, {
    ...rest,
    headers: {
      'Content-Type': 'application/json',
      // The Admin key travels only to admin routes — never to the proxy
      // (/v1/*, which authenticates with the FreeLLM key) or public routes.
      ...(isAdminRoute(path) && adminKey ? { Authorization: `Bearer ${adminKey}` } : {}),
      ...extraHeaders,
    },
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({ error: { message: res.statusText } }));
    throw new ApiError(body.error?.message ?? `HTTP ${res.status}`, res.status, body.error?.type);
  }
  return res.json();
}
