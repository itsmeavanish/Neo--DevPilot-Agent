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
 * Why the Router refused an admin route. Either way retrying cannot fix it —
 * unlock (or configure the Router) instead.
 *
 * `not_configured` — no Admin key is set on this Router (503), so no key can
 * work until the operator sets one; `message` is the server's own words.
 * `key_refused` — a key is configured and the one sent, if any, was not it (401).
 */
export type Lock =
  | { reason: 'not_configured'; message: string }
  | { reason: 'key_refused' };

/** The lock behind an error, or undefined when it is not one. */
export function toLock(error: unknown): Lock | undefined {
  if (!(error instanceof ApiError)) return undefined;
  if (error.type === 'admin_not_configured') return { reason: 'not_configured', message: error.message };
  return error.status === 401 ? { reason: 'key_refused' } : undefined;
}

export function isLockedError(error: unknown): boolean {
  return toLock(error) !== undefined;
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
