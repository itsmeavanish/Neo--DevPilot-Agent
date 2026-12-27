/**
 * The Router's admin API is owner-only. #18 locked the two routes that hand
 * out the FreeLLM key; this is the rest — provider keys, the fallback chain,
 * the model catalog, analytics, key health — behind the same Admin key gate,
 * exercised through the mounted Express app exactly as the dashboard does.
 */
import { describe, it, expect, beforeAll, beforeEach, afterEach, vi } from 'vitest';
import type { Express } from 'express';
import { createApp } from '../../app.js';
import { initDb, getDb, getUnifiedApiKey } from '../../db/index.js';
import { request, quietLog, ADMIN_KEY, adminHeaders } from '../helpers/routerHarness.js';

const freeLLMHeaders = () => ({ Authorization: `Bearer ${getUnifiedApiKey()}` });

/** Every route of the admin API: method, path, and a body the route accepts. */
const ADMIN_ROUTES: [method: string, path: string, body?: unknown][] = [
  ['GET', '/api/keys'],
  ['POST', '/api/keys', { platform: 'groq', key: 'gsk_lockdown_test', label: 'lockdown' }],
  ['DELETE', '/api/keys/99999'],
  ['PATCH', '/api/keys/99999', { enabled: false }],
  ['PATCH', '/api/keys/platform/groq', { enabled: false }],
  ['GET', '/api/fallback'],
  ['PUT', '/api/fallback', []],
  ['POST', '/api/fallback/sort/intelligence'],
  ['GET', '/api/fallback/token-usage'],
  ['GET', '/api/models'],
  ['GET', '/api/analytics/summary'],
  ['GET', '/api/analytics/by-model'],
  ['GET', '/api/analytics/by-platform'],
  ['GET', '/api/analytics/timeline'],
  ['GET', '/api/analytics/error-distribution'],
  ['GET', '/api/analytics/errors'],
  ['GET', '/api/health'],
  ['POST', '/api/health/check/99999'],
  ['POST', '/api/health/check-all'],
  ['GET', '/api/settings/api-key'],
  ['POST', '/api/settings/api-key/regenerate'],
];

describe('Admin API needs the Admin key (#47)', () => {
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

  /** Hermetic: Groq's chat endpoint is scripted, loopback is real, anything else fails. */
  function scriptUpstream() {
    const realFetch = global.fetch;
    vi.spyOn(global, 'fetch').mockImplementation(async (url, init) => {
      const target = typeof url === 'string' ? url : url.toString();
      if (target.startsWith('https://api.groq.com/openai/v1/chat/completions')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            id: 'chatcmpl-lockdown', object: 'chat.completion', created: 1, model: 'openai/gpt-oss-120b',
            choices: [{ index: 0, message: { role: 'assistant', content: 'pong' }, finish_reason: 'stop' }],
            usage: { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 },
          }),
        } as Response;
      }
      if (!/^http:\/\/127\.0\.0\.1:\d+\//.test(target)) throw new Error(`Unscripted fetch in test: ${target}`);
      return realFetch(url, init);
    });
  }

  for (const [method, path, body] of ADMIN_ROUTES) {
    it(`${method} ${path} fails closed (503) with no Admin key configured`, async () => {
      const { status, body: error, raw } = await request(app, method, path, body);

      expect(status).toBe(503);
      expect(error.error.type).toBe('admin_not_configured');
      expect(error.error.message).toContain('FREELLM_ADMIN_KEY');
      expect(raw).not.toContain(getUnifiedApiKey());
    });

    it(`${method} ${path} needs the Admin key once one is configured`, async () => {
      process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;

      const anonymous = await request(app, method, path, body);
      expect(anonymous.status).toBe(401);
      expect(anonymous.body.error.type).toBe('authentication_error');
      expect(anonymous.raw).not.toContain(ADMIN_KEY);

      // The FreeLLM key unlocks nothing here, and neither does a near miss.
      const proxyKey = await request(app, method, path, body, freeLLMHeaders());
      expect(proxyKey.status).toBe(401);
      const wrong = await request(app, method, path, body, { Authorization: `Bearer ${ADMIN_KEY}x` });
      expect(wrong.status).toBe(401);
    });

    it(`${method} ${path} still answers the owner`, async () => {
      quietLog(); // health checks of the fake key report a transport error
      process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;

      const { status } = await request(app, method, path, body, adminHeaders());

      // Reached the handler: the route's own answer, never the gate's.
      expect([200, 201, 400, 404]).toContain(status);
    });
  }

  it('a refused mutation changes nothing', async () => {
    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;
    const added = await request(app, 'POST', '/api/keys', {
      platform: 'groq', key: 'gsk_lockdown_test', label: 'lockdown',
    }, adminHeaders());
    const id = added.body.id;

    const chain = (await request(app, 'GET', '/api/fallback', undefined, adminHeaders())).body;
    // A valid payload for every mutation: were it accepted, each read below would change.
    const mutations: [method: string, path: string, body?: unknown][] = [
      ['POST', '/api/keys', { platform: 'groq', key: 'gsk_intruder_key', label: 'intruder' }],
      ['DELETE', `/api/keys/${id}`],
      ['PATCH', `/api/keys/${id}`, { enabled: false }],
      ['PATCH', '/api/keys/platform/groq', { enabled: false }],
      ['PUT', '/api/fallback', chain.map((e: any, i: number) => ({
        modelDbId: e.modelDbId, priority: chain.length - i, enabled: !e.enabled,
      }))],
      ['POST', '/api/fallback/sort/speed'],
      ['POST', '/api/settings/api-key/regenerate'],
      ['POST', `/api/health/check/${id}`],
      ['POST', '/api/health/check-all'],
    ];

    /** Everything the mutations above could change, read as the owner. */
    const snapshot = async () => ({
      keys: (await request(app, 'GET', '/api/keys', undefined, adminHeaders())).body,
      health: (await request(app, 'GET', '/api/health', undefined, adminHeaders())).body,
      chain: (await request(app, 'GET', '/api/fallback', undefined, adminHeaders())).body
        .map((e: any) => [e.modelDbId, e.priority, e.enabled]),
      unifiedKey: (await request(app, 'GET', '/api/settings/api-key', undefined, adminHeaders())).body.apiKey,
    });

    const refused: [label: string, configure: () => void, headers: Record<string, string>][] = [
      ['no Admin key configured', () => { delete process.env.FREELLM_ADMIN_KEY; }, {}],
      ['anonymous', () => {}, {}],
      ['the FreeLLM key', () => {}, freeLLMHeaders()],
      ['a wrong Admin key', () => {}, { Authorization: `Bearer ${ADMIN_KEY}x` }],
    ];

    for (const [label, configure, headers] of refused) {
      const before = await snapshot();
      configure();
      for (const [method, path, body] of mutations) {
        const { status } = await request(app, method, path, body, headers);
        const expected = label === 'no Admin key configured' ? 503 : 401;
        expect(status, `${method} ${path} as ${label}`).toBe(expected);
      }
      process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;
      expect(await snapshot(), `after ${label}`).toEqual(before);
    }
  });

  it('/api/ping stays public: it is the liveness probe', async () => {
    const locked = await request(app, 'GET', '/api/ping');
    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;
    const configured = await request(app, 'GET', '/api/ping');

    expect(locked.status).toBe(200);
    expect(configured.status).toBe(200);
    // Public, so it says nothing about this Router beyond "I am up".
    expect(Object.keys(configured.body).sort()).toEqual(['status', 'timestamp']);
  });

  it('the gate covers the whole /api namespace, not a list of known routes', async () => {
    for (const path of ['/api', '/api/', '/api/nope', '/api/future/feature', '/api/keys/']) {
      expect((await request(app, 'GET', path)).status, path).toBe(503);
    }
    // Express matches paths case-insensitively, and so must the gate.
    expect((await request(app, 'GET', '/API/KEYS')).status).toBe(503);

    // Odd spellings match no router at all: neither the gate nor any admin data.
    for (const path of ['/%61pi/keys', '//api/keys', '/api;ping']) {
      const { status, headers } = await request(app, 'GET', path);
      expect([401, 503, 404], path).toContain(status);
      expect(headers.get('content-type'), path).not.toContain('application/json');
    }

    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;
    expect((await request(app, 'GET', '/api/nope')).status).toBe(401);
  });

  it('proxy-key callers see no change on /v1 while the gate is active', async () => {
    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;
    const seeded = await request(app, 'POST', '/api/keys', {
      platform: 'groq', key: 'gsk_lockdown_test', label: 'lockdown',
    }, adminHeaders());
    expect(seeded.status).toBe(201);
    scriptUpstream();

    const models = await request(app, 'GET', '/v1/models', undefined, freeLLMHeaders());
    expect(models.status).toBe(200);
    expect(models.body.data[0].id).toBe('auto');

    const chat = await request(app, 'POST', '/v1/chat/completions', {
      messages: [{ role: 'user', content: 'ping' }],
    }, freeLLMHeaders());
    expect(chat.status).toBe(200);
    expect(chat.body.choices[0].message.content).toBe('pong');

    // The Admin key is an owner credential, not a proxy credential.
    const adminOnProxy = await request(app, 'POST', '/v1/chat/completions', {
      messages: [{ role: 'user', content: 'ping' }],
    }, adminHeaders());
    expect(adminOnProxy.status).toBe(401);
    expect(adminOnProxy.body.error.type).toBe('authentication_error');
  });
});
