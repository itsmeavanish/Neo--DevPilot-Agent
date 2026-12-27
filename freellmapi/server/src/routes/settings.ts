import { Router } from 'express';
import type { Request, Response } from 'express';
import { getPermanentApiKey, regenerateUnifiedKey } from '../db/index.js';
import { requireAdmin } from '../middleware/adminAuth.js';

export const settingsRouter = Router();

// Owner-only: both routes reveal or replace the FreeLLM key, so they sit
// behind the Admin key gate (`requireAdmin`). Until FREELLM_ADMIN_KEY is
// configured they answer 503 — they are never open, even on a fresh deployment.

// Get the unified API key (returns the permanent static key if configured)
settingsRouter.get('/api-key', requireAdmin, (_req: Request, res: Response) => {
  res.json({ apiKey: getPermanentApiKey() });
});

// Regenerate the unified API key (no-op if static key is configured)
settingsRouter.post('/api-key/regenerate', requireAdmin, (_req: Request, res: Response) => {
  const newKey = regenerateUnifiedKey();
  res.json({ apiKey: newKey });
});
