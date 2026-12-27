import type { Request, Response, NextFunction } from 'express';
import { timingSafeStringEqual } from '../lib/crypto.js';

/** Env var holding the Router's admin credential (owner-only routes). */
const ADMIN_KEY_ENV = 'FREELLM_ADMIN_KEY';

/**
 * Gate for owner-only routes — the ones that hand out or replace the proxy
 * API key (`/api/settings/api-key`, `/api/settings/api-key/regenerate`).
 *
 * Fails closed: with no FREELLM_ADMIN_KEY configured there is no way to tell
 * the owner from anyone else, so the route answers 503 instead of running
 * open. The proxy API key itself is deliberately NOT accepted here — it is
 * exactly what these routes reveal.
 *
 * 503 admin_not_configured — no FREELLM_ADMIN_KEY on the server
 * 401 authentication_error — missing or wrong `Authorization: Bearer` value
 */
export function requireAdmin(req: Request, res: Response, next: NextFunction): void {
  const expected = process.env[ADMIN_KEY_ENV];
  if (!expected) {
    res.status(503).json({
      error: {
        message: `Admin API is locked: set ${ADMIN_KEY_ENV} on this Router to read or rotate the API key.`,
        type: 'admin_not_configured',
      },
    });
    return;
  }

  const provided = req.headers.authorization?.replace(/^Bearer\s+/i, '');
  if (!provided || !timingSafeStringEqual(provided, expected)) {
    res.status(401).json({
      error: { message: 'Invalid admin key', type: 'authentication_error' },
    });
    return;
  }

  next();
}
