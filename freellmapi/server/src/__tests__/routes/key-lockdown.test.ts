import { describe, it, expect, beforeAll, beforeEach, afterEach, vi } from 'vitest';
import type { Express, Request, Response } from 'express';
import { createApp } from '../../app.js';
import { initDb, getDb, getStaticApiKey, getUnifiedApiKey } from '../../db/index.js';
import { requireAdmin } from '../../middleware/adminAuth.js';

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
const freeLLMHeaders = () => ({ Authorization: `Bearer ${getUnifiedApiKey()}` });

describe('Key-serving routes need the Admin key (#18 lockdown)', () => {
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
    // The gate logs every refusal with peer and path; keep it out of the test log.
    vi.spyOn(console, 'warn').mockImplementation(() => {});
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

  it('reading the key fails closed (503) when no Admin key is configured', async () => {
    const { status, body, raw } = await request(app, 'GET', '/api/settings/api-key');

    expect(status).toBe(503);
    expect(body.error.type).toBe('admin_not_configured');
    expect(body.error.message).toContain('Admin key');
    expect(body.error.message).toContain('FREELLM_ADMIN_KEY');
    expect(raw).not.toContain(getUnifiedApiKey());
  });

  it('a whitespace-only Admin key counts as not configured', async () => {
    process.env.FREELLM_ADMIN_KEY = '   ';

    const { status, body, raw } = await request(app, 'GET', '/api/settings/api-key', undefined, {
      Authorization: 'Bearer   ',
    });

    expect(status).toBe(503);
    expect(body.error.type).toBe('admin_not_configured');
    expect(raw).not.toContain(getUnifiedApiKey());
  });

  it('reading the key requires the Admin key once one is configured', async () => {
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

  it('a padded Admin key — in the env or in the header — still matches', async () => {
    process.env.FREELLM_ADMIN_KEY = `  ${ADMIN_KEY}  `;

    const plainHeader = await request(app, 'GET', '/api/settings/api-key', undefined, adminHeaders());
    const paddedHeader = await request(app, 'GET', '/api/settings/api-key', undefined, {
      Authorization: `Bearer   ${ADMIN_KEY}   `,
    });

    expect(plainHeader.status).toBe(200);
    expect(paddedHeader.status).toBe(200);
  });

  it('the FreeLLM key itself is not an Admin key', async () => {
    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;

    const { status, raw } = await request(app, 'GET', '/api/settings/api-key', undefined, freeLLMHeaders());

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

  it('a whitespace-only FREELLM_STATIC_API_KEY is not set', () => {
    process.env.FREELLM_STATIC_API_KEY = '   ';
    initDb(':memory:');

    expect(getStaticApiKey()).toBeUndefined();
    // Generated fresh — not the blank value, which nothing could ever present.
    expect(getUnifiedApiKey()).toMatch(/^freellmapi-[0-9a-f]{48}$/);
  });

  it('a padded FREELLM_STATIC_API_KEY is used trimmed', () => {
    process.env.FREELLM_STATIC_API_KEY = '  freellmapi-padded-static  ';
    initDb(':memory:');

    expect(getStaticApiKey()).toBe('freellmapi-padded-static');
    expect(getUnifiedApiKey()).toBe('freellmapi-padded-static');
  });

  it('boot never prints the FreeLLM key', () => {
    const logged: string[] = [];
    const spy = vi.spyOn(console, 'log').mockImplementation((...args: unknown[]) => {
      logged.push(args.join(' '));
    });
    try {
      delete process.env.FREELLM_STATIC_API_KEY;
      initDb(':memory:'); // fresh database → a new key is generated right here
    } finally {
      spy.mockRestore();
    }

    const key = getUnifiedApiKey();
    expect(key).toMatch(/^freellmapi-/);
    expect(logged.length).toBeGreaterThan(0);
    expect(logged.some((line) => line.includes(key))).toBe(false);
  });

  it('chat completions are unaffected by the Admin key gate', async () => {
    // Seeding a provider key is an owner action (#47); the proxy call below is not.
    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;
    const added = await request(app, 'POST', '/api/keys', {
      platform: 'groq', key: 'gsk_lockdown_test', label: 'lockdown',
    }, adminHeaders());
    expect(added.status).toBe(201);
    delete process.env.FREELLM_ADMIN_KEY;

    // Fake upstream: the request must clear proxy auth and reach routing
    // with no Admin key configured and no admin header sent.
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
    }, freeLLMHeaders());

    expect(status).toBe(200);
    expect(body.choices[0].message.content).toBe('pong');

    const unauthenticated = await request(app, 'POST', '/v1/chat/completions', {
      messages: [{ role: 'user', content: 'ping' }],
    });
    expect(unauthenticated.status).toBe(401);
  });
});

// The gate's own decision, without HTTP in the way (Node trims header values,
// so padding on the wire is exercised here rather than through the server).
describe('requireAdmin decision', () => {
  function decide(authorization?: string) {
    const req = { headers: authorization === undefined ? {} : { authorization } } as unknown as Request;
    const status = vi.fn();
    const json = vi.fn();
    const res = { status, json } as unknown as Response;
    status.mockReturnValue(res);
    json.mockReturnValue(res);
    const next = vi.fn();

    requireAdmin(req, res, next);

    return {
      status: status.mock.calls[0]?.[0] as number | undefined,
      type: json.mock.calls[0]?.[0]?.error?.type,
      passed: next.mock.calls.length === 1,
    };
  }

  beforeEach(() => {
    vi.spyOn(console, 'warn').mockImplementation(() => {}); // the gate logs every refusal
  });

  afterEach(() => {
    delete process.env.FREELLM_ADMIN_KEY;
    delete process.env.FREELLM_STATIC_API_KEY;
    vi.restoreAllMocks();
  });

  it('passes only when the bearer matches the configured Admin key', () => {
    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;

    expect(decide(`Bearer ${ADMIN_KEY}`).passed).toBe(true);
    expect(decide(`bearer ${ADMIN_KEY}`).passed).toBe(true);
    expect(decide()).toMatchObject({ status: 401, passed: false });
    expect(decide('Bearer wrong')).toMatchObject({ status: 401, passed: false });
    expect(decide('Bearer   ')).toMatchObject({ status: 401, passed: false });
  });

  it('needs the Bearer scheme: the key alone, under another scheme, or with extra words is no token', () => {
    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;

    expect(decide(ADMIN_KEY)).toMatchObject({ status: 401, passed: false });
    expect(decide(`Basic ${ADMIN_KEY}`)).toMatchObject({ status: 401, passed: false });
    expect(decide(`Bearer ${ADMIN_KEY} extra`)).toMatchObject({ status: 401, passed: false });
  });

  it('trims both the configured key and the presented one', () => {
    process.env.FREELLM_ADMIN_KEY = `  ${ADMIN_KEY}  `;

    expect(decide(`Bearer ${ADMIN_KEY}`).passed).toBe(true);
    expect(decide(`Bearer   ${ADMIN_KEY}   `)).toMatchObject({ passed: true });
    expect(decide(`Bearer ${ADMIN_KEY}x`)).toMatchObject({ status: 401, passed: false });
  });

  it('is locked (503) when the Admin key is unset or whitespace-only', () => {
    delete process.env.FREELLM_ADMIN_KEY;
    expect(decide(`Bearer ${ADMIN_KEY}`)).toMatchObject({ status: 503, type: 'admin_not_configured', passed: false });

    process.env.FREELLM_ADMIN_KEY = '';
    expect(decide(`Bearer `)).toMatchObject({ status: 503, type: 'admin_not_configured' });

    process.env.FREELLM_ADMIN_KEY = '   ';
    expect(decide(`Bearer   `)).toMatchObject({ status: 503, type: 'admin_not_configured' });
  });

  it('is locked (503) when the Admin key is the FreeLLM key', () => {
    process.env.FREELLM_STATIC_API_KEY = ADMIN_KEY;
    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;

    expect(decide(`Bearer ${ADMIN_KEY}`)).toMatchObject({ status: 503, type: 'admin_not_configured', passed: false });
  });
});
