import type { Request, Response, NextFunction } from 'express';
import { timingSafeStringEqual } from '../lib/crypto.js';

/** Env var holding the Router's Admin key (owner-only routes). */
const ADMIN_KEY_ENV = 'FREELLM_ADMIN_KEY';

/**
 * The configured Admin key, or '' when there is none. Surrounding whitespace
 * is never part of a key: a whitespace-only value is "not configured", not a
 * secret that only a blank header would match.
 */
function configuredAdminKey(): string {
  return (process.env[ADMIN_KEY_ENV] ?? '').trim();
}

/**
 * Gate for owner-only routes — the ones that hand out or replace the
 * FreeLLM key (`/api/settings/api-key`, `/api/settings/api-key/regenerate`).
 *
 * Fails closed: with no Admin key configured there is no way to tell the
 * owner from anyone else, so the route answers 503 instead of running open.
 * The FreeLLM key itself is deliberately NOT accepted here — it is exactly
 * what these routes reveal.
 *
 * 503 admin_not_configured — no Admin key configured on this Router
 * 401 authentication_error — missing or wrong `Authorization: Bearer` value
 */
export function requireAdmin(req: Request, res: Response, next: NextFunction): void {
  const expected = configuredAdminKey();
  if (!expected) {
    res.status(503).json({
      error: {
        message: `Locked: no Admin key is configured. Set ${ADMIN_KEY_ENV} on this Router to read or rotate the FreeLLM key.`,
        type: 'admin_not_configured',
      },
    });
    return;
  }

  const provided = req.headers.authorization?.replace(/^Bearer\s+/i, '').trim();
  if (!provided || !timingSafeStringEqual(provided, expected)) {
    res.status(401).json({
      error: { message: 'Invalid Admin key', type: 'authentication_error' },
    });
    return;
  }

  next();
}
