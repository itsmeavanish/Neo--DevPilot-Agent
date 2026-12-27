import { describe, it, expect, beforeAll, beforeEach, afterEach, vi } from 'vitest';
import type { Express } from 'express';
import { createApp } from '../../app.js';
import { initDb, getDb, getUnifiedApiKey } from '../../db/index.js';

async function request(app: Express, method: string, path: string, body?: any, headers: Record<string, string> = {}) {
  const server = app.listen(0);
  const addr = server.address() as any;
  const url = `http://127.0.0.1:${addr.port}${path}`;

  const res = await fetch(url, {
    method,
    headers: { ...(body ? { 'Content-Type': 'application/json' } : {}), ...headers },
    body: body ? JSON.stringify(body) : undefined,
  });

  const data = await res.text();
  server.close();

  let json: any = null;
  try { json = JSON.parse(data); } catch {}

  return { status: res.status, body: json, headers: res.headers, raw: data };
}

const ADMIN_KEY = 'router-admin-key-for-tests';
const adminHeaders = () => ({ Authorization: `Bearer ${ADMIN_KEY}` });
const proxyHeaders = () => ({ Authorization: `Bearer ${getUnifiedApiKey()}` });

describe('Key-serving routes are admin-only (#18 lockdown)', () => {
  let app: Express;

  beforeAll(() => {
    process.env.ENCRYPTION_KEY = '0'.repeat(64);
    initDb(':memory:');
    app = createApp();
  });

  beforeEach(() => {
    delete process.env.FREELLM_ADMIN_KEY;
    delete process.env.FREELLM_STATIC_API_KEY;
    const db = getDb();
    db.prepare('DELETE FROM api_keys').run();
    db.prepare('DELETE FROM requests').run();
  });

  afterEach(() => {
    delete process.env.FREELLM_ADMIN_KEY;
    delete process.env.FREELLM_STATIC_API_KEY;
    vi.restoreAllMocks();
  });

  it('GET /v1/device-key no longer exists', async () => {
    const { status, raw } = await request(app, 'GET', '/v1/device-key');

    expect(status).toBe(404);
    expect(raw).not.toContain(getUnifiedApiKey());
  });

  it('reading the key fails closed (503) when no admin key is configured', async () => {
    const { status, body, raw } = await request(app, 'GET', '/api/settings/api-key');

    expect(status).toBe(503);
    expect(body.error.type).toBe('admin_not_configured');
    expect(body.error.message).toContain('FREELLM_ADMIN_KEY');
    expect(raw).not.toContain(getUnifiedApiKey());
  });

  it('reading the key requires the admin key once one is configured', async () => {
    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;

    const missing = await request(app, 'GET', '/api/settings/api-key');
    const wrong = await request(app, 'GET', '/api/settings/api-key', undefined, { Authorization: 'Bearer nope' });
    const right = await request(app, 'GET', '/api/settings/api-key', undefined, adminHeaders());

    expect(missing.status).toBe(401);
    expect(missing.raw).not.toContain(getUnifiedApiKey());
    expect(wrong.status).toBe(401);
    expect(right.status).toBe(200);
    expect(right.body.apiKey).toBe(getUnifiedApiKey());
  });

  it('the proxy key itself is not an admin credential', async () => {
    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;

    const { status, raw } = await request(app, 'GET', '/api/settings/api-key', undefined, proxyHeaders());

    expect(status).toBe(401);
    expect(raw).not.toContain(ADMIN_KEY);
  });

  it('regenerating the key is admin-only and leaves it untouched otherwise', async () => {
    const before = getUnifiedApiKey();

    const noAdminConfigured = await request(app, 'POST', '/api/settings/api-key/regenerate');
    expect(noAdminConfigured.status).toBe(503);
    expect(getUnifiedApiKey()).toBe(before);

    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;
    const anonymous = await request(app, 'POST', '/api/settings/api-key/regenerate');
    expect(anonymous.status).toBe(401);
    expect(getUnifiedApiKey()).toBe(before);

    const owner = await request(app, 'POST', '/api/settings/api-key/regenerate', undefined, adminHeaders());
    expect(owner.status).toBe(200);
    expect(getUnifiedApiKey()).not.toBe(before);
    expect(owner.body.apiKey).toBe(getUnifiedApiKey());
  });

  it('a static key cannot be rotated, even by the admin', async () => {
    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;
    process.env.FREELLM_STATIC_API_KEY = 'freellmapi-static-key-for-tests';
    const { body, status } = await request(app, 'POST', '/api/settings/api-key/regenerate', undefined, adminHeaders());

    expect(status).toBe(200);
    expect(body.apiKey).toBe('freellmapi-static-key-for-tests');
  });

  it('chat completions are unaffected by the admin gate', async () => {
    const added = await request(app, 'POST', '/api/keys', {
      platform: 'groq', key: 'gsk_lockdown_test', label: 'lockdown',
    });
    expect(added.status).toBe(201);

    // Fake upstream: the request must clear proxy auth and reach routing
    // with no admin key configured and no admin header sent.
    const origFetch = global.fetch;
    vi.spyOn(global, 'fetch').mockImplementation(async (url, init) => {
      const urlStr = typeof url === 'string' ? url : url.toString();
      if (urlStr.includes('api.groq.com/openai/v1/chat/completions')) {
        return {
          ok: true,
          json: () => Promise.resolve({
            id: 'chatcmpl-lockdown',
            object: 'chat.completion',
            created: 123,
            model: 'openai/gpt-oss-120b',
            choices: [{ index: 0, message: { role: 'assistant', content: 'pong' }, finish_reason: 'stop' }],
            usage: { prompt_tokens: 5, completion_tokens: 3, total_tokens: 8 },
          }),
        } as any;
      }
      return origFetch(url, init);
    });

    const { status, body } = await request(app, 'POST', '/v1/chat/completions', {
      messages: [{ role: 'user', content: 'ping' }],
    }, proxyHeaders());

    expect(status).toBe(200);
    expect(body.choices[0].message.content).toBe('pong');

    const unauthenticated = await request(app, 'POST', '/v1/chat/completions', {
      messages: [{ role: 'user', content: 'ping' }],
    });
    expect(unauthenticated.status).toBe(401);
  });
});
