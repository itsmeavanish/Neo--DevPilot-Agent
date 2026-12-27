const BASE = import.meta.env.BASE_URL.replace(/\/$/, '');
const ADMIN_KEY_STORAGE = 'freellmapi.adminKey';

/** Owner credential for the admin-gated routes (read / rotate the API key). */
function getAdminKey(): string {
  return localStorage.getItem(ADMIN_KEY_STORAGE) ?? '';
}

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
      ...(adminKey ? { Authorization: `Bearer ${adminKey}` } : {}),
      ...extraHeaders,
    },
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({ error: { message: res.statusText } }));
    throw new Error(body.error?.message ?? `HTTP ${res.status}`);
  }
  return res.json();
}
