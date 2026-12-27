import type { Request, Response, NextFunction } from 'express';
import { getStaticApiKey } from '../db/index.js';
import { timingSafeStringEqual } from '../lib/crypto.js';

/** Env var holding the Router's Admin key (owner-only routes). */
const ADMIN_KEY_ENV = 'FREELLM_ADMIN_KEY';

/**
 * The key this Router accepts as its Admin key, or the reason it accepts none.
 *
 * Surrounding whitespace is never part of a key: a whitespace-only value is
 * "not configured", not a secret that only a blank header would match.
 *
 * The FreeLLM key is refused. It is what every proxy caller presents — and
 * what the settings routes reveal — so as an Admin key it would hand all of
 * them the whole admin API.
 */
type AdminKey = { key: string } | { problem: 'not_configured' | 'is_proxy_key' };

function adminKey(): AdminKey {
  const key = (process.env[ADMIN_KEY_ENV] ?? '').trim();
  if (!key) return { problem: 'not_configured' };
  return getStaticApiKey() === key ? { problem: 'is_proxy_key' } : { key };
}

type Problem = Exclude<AdminKey, { key: string }>['problem'];

/** What a locked Router answers (503 `admin_not_configured`). Never a key's value. */
const LOCKED: Record<Problem, string> = {
  not_configured: `Locked: no Admin key is configured. Set ${ADMIN_KEY_ENV} on this Router to use its admin API and dashboard.`,
  is_proxy_key: `Locked: ${ADMIN_KEY_ENV} is the FreeLLM key, so it is refused as an Admin key. Set ${ADMIN_KEY_ENV} on this Router to a different value.`,
};

/**
 * Say at startup when the admin API is locked, and why — once, here, rather
 * than on every refused request. Never a key's value: logs are collected and
 * read far more widely than any secret.
 */
export function reportAdminKeyAtStartup(): void {
  const configured = adminKey();
  if ('key' in configured) return;
  const line = `[Auth] ${LOCKED[configured.problem]}`;
  if (configured.problem === 'is_proxy_key') console.error(line);
  else console.warn(line);
}

/**
 * The token of an `Authorization: Bearer <token>` header. Anything else — no
 * header, another scheme, the bare key, extra words — is no token at all.
 * The scheme itself is case-insensitive, as HTTP says it is.
 */
function bearerToken(authorization: string | undefined): string {
  return /^Bearer\s+(\S+)\s*$/i.exec(authorization ?? '')?.[1] ?? '';
}

/** What an admin route was asked for: the path, never the query, capped for the log. */
function pathOf(req: Request): string {
  return (req.originalUrl ?? `${req.baseUrl}${req.url}`).split('?')[0].slice(0, 200);
}

/** The TCP peer, as the Router sees it (an IPv4-mapped address is still that IPv4 address). */
function peerOf(req: Request): string {
  return req.socket?.remoteAddress?.replace(/^::ffff:/i, '') ?? 'unknown peer';
}

/**
 * Gate for the Router's admin API: every route under /api except the public
 * `/api/ping` liveness probe — provider keys, the fallback chain, the model
 * catalog, analytics, key health, and the FreeLLM key itself. It is mounted
 * once, on `/api` (see app.ts), so nothing under that prefix is reachable
 * without the Admin key, including routes added later.
 *
 * Fails closed: with no usable Admin key configured there is no way to tell
 * the owner from anyone else, so the route answers 503 instead of running open.
 *
 * 503 admin_not_configured — no Admin key configured, or it is the FreeLLM key
 * 401 authentication_error — a missing or wrong `Authorization: Bearer` value
 */
export function requireAdmin(req: Request, res: Response, next: NextFunction): void {
  const configured = adminKey();
  if (!('key' in configured)) {
    res.status(503).json({
      error: { message: LOCKED[configured.problem], type: 'admin_not_configured' },
    });
    return;
  }

  const presented = bearerToken(req.headers.authorization);
  if (!presented || !timingSafeStringEqual(presented, configured.key)) {
    console.warn(`[Auth] Admin key refused: ${req.method} ${pathOf(req)} from ${peerOf(req)}`);
    res.status(401).json({
      error: { message: 'Invalid Admin key', type: 'authentication_error' },
    });
    return;
  }

  next();
}
