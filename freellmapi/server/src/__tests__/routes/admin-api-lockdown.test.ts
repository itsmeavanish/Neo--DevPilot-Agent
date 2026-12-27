/**
 * The Router's admin API is owner-only. #18 locked the two routes that hand
 * out the FreeLLM key; this is the rest — provider keys, the fallback chain,
 * the model catalog, analytics, key health — behind the same Admin key gate,
 * exercised through the mounted Express app exactly as the dashboard does.
 *
 * It runs on the shared harness, so it is hermetic by construction: no
 * provider can be reached unless a test scripts it.
 */
import { describe, it, expect, beforeAll, beforeEach, afterAll, vi } from 'vitest';
import type { Express } from 'express';
import { startRouter, request, ADMIN_KEY, type RouterHarness } from '../helpers/routerHarness.js';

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
  let router: RouterHarness;
  let app: Express;

  beforeAll(async () => {
    router = await startRouter([]); // no scripted upstream: any provider call fails the test
    app = router.app;
    // Expected chatter, kept out of the test log: the gate's refusal line
    // (asserted once, below) and the health routes' "Checking N keys".
    vi.spyOn(console, 'log').mockImplementation(() => {});
    vi.spyOn(console, 'warn').mockImplementation(() => {});
  });

  afterAll(() => {
    for (const name of ['FREELLM_ADMIN_KEY', 'FREELLM_STATIC_API_KEY', 'ENCRYPTION_KEY']) delete process.env[name];
  });

  beforeEach(() => {
    delete process.env.FREELLM_ADMIN_KEY;
    delete process.env.FREELLM_STATIC_API_KEY;
    router.db.prepare('DELETE FROM api_keys').run();
    router.db.prepare('DELETE FROM requests').run();
  });

  const freeLLMKey = () => router.auth.Authorization.replace(/^Bearer /, '');

  for (const [method, path, body] of ADMIN_ROUTES) {
    it(`${method} ${path} fails closed (503) with no Admin key configured`, async () => {
      const { status, body: error, raw } = await request(app, method, path, body);

      expect(status).toBe(503);
      expect(error.error.type).toBe('admin_not_configured');
      expect(error.error.message).toContain('FREELLM_ADMIN_KEY');
      expect(raw).not.toContain(freeLLMKey());
    });

    it(`${method} ${path} needs the Admin key once one is configured`, async () => {
      process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;

      const anonymous = await request(app, method, path, body);
      expect(anonymous.status).toBe(401);
      expect(anonymous.body.error.type).toBe('authentication_error');
      expect(anonymous.raw).not.toContain(ADMIN_KEY);

      // The FreeLLM key unlocks nothing here, and neither does a near miss.
      const proxyKey = await request(app, method, path, body, router.auth);
      expect(proxyKey.status).toBe(401);
      const wrong = await request(app, method, path, body, { Authorization: `Bearer ${ADMIN_KEY}x` });
      expect(wrong.status).toBe(401);
    });

    it(`${method} ${path} still answers the owner`, async () => {
      process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;

      const { status } = await request(app, method, path, body, router.admin);

      // Reached the handler: the route's own answer, never the gate's.
      expect([200, 201, 400, 404]).toContain(status);
    });
  }

  it('the Bearer scheme is required — the key alone is not a credential header', async () => {
    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;

    for (const authorization of [
      ADMIN_KEY, // no scheme
      `Basic ${ADMIN_KEY}`, // another scheme
      `Bearer ${ADMIN_KEY} extra`, // not one token
    ]) {
      const { status } = await request(app, 'GET', '/api/keys', undefined, { authorization });
      expect(status, authorization).toBe(401);
    }
    // The scheme is case-insensitive, as HTTP says it is.
    const lowerCase = await request(app, 'GET', '/api/keys', undefined, { authorization: `bearer ${ADMIN_KEY}` });
    expect(lowerCase.status).toBe(200);
  });

  it('the FreeLLM key cannot double as the Admin key, even padded to match', async () => {
    const shared = 'freellmapi-shared-key-for-tests';
    process.env.FREELLM_STATIC_API_KEY = `  ${shared}  `;
    process.env.FREELLM_ADMIN_KEY = shared;

    const { status, body, raw } = await request(app, 'GET', '/api/keys', undefined, {
      Authorization: `Bearer ${shared}`,
    });

    expect(status).toBe(503);
    expect(body.error.type).toBe('admin_not_configured');
    expect(body.error.message).toContain('FREELLM_ADMIN_KEY');
    expect(raw).not.toContain(shared);

    // It stays what it is: the proxy still takes it as the FreeLLM key.
    const proxied = await request(app, 'POST', '/v1/chat/completions', {
      messages: [{ role: 'user', content: 'ping' }],
    }, { Authorization: `Bearer ${shared}` });
    expect([429, 502, 503]).toContain(proxied.status); // past auth, refused by routing: no keys
  });

  it('startup says the admin API is locked, and why — never a key value', async () => {
    const { reportAdminKeyAtStartup } = await import('../../middleware/adminAuth.js');
    const errors = vi.spyOn(console, 'error').mockImplementation(() => {});
    const warnings = vi.mocked(console.warn);
    const said = () => [...warnings.mock.calls, ...errors.mock.calls].flat().map(String).join('\n');

    try {
      reportAdminKeyAtStartup(); // nothing configured: a warning
      expect(said()).toContain('FREELLM_ADMIN_KEY');
      expect(errors).not.toHaveBeenCalled();

      const shared = 'freellmapi-another-shared-key';
      process.env.FREELLM_STATIC_API_KEY = shared;
      process.env.FREELLM_ADMIN_KEY = shared;
      reportAdminKeyAtStartup(); // configured, but as the FreeLLM key: an error
      expect(errors).toHaveBeenCalledTimes(1);
      expect(said()).toContain('is the FreeLLM key');
      expect(said()).not.toContain(shared);

      process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;
      warnings.mockClear();
      errors.mockClear();
      reportAdminKeyAtStartup(); // fine: nothing to say
      expect(warnings).not.toHaveBeenCalled();
      expect(errors).not.toHaveBeenCalled();
    } finally {
      errors.mockRestore();
    }
  });

  it('a refused Admin key is logged with peer and path, never the key or its query', async () => {
    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;
    const warnings = vi.mocked(console.warn);
    warnings.mockClear();

    const { status, raw } = await request(app, 'GET', '/api/keys?range=7d', undefined, {
      Authorization: `Bearer ${ADMIN_KEY}x`,
    });

    expect(status).toBe(401);
    expect(warnings).toHaveBeenCalledTimes(1);
    const line = String(warnings.mock.calls[0][0]);
    expect(line).toContain('GET /api/keys from 127.0.0.1');
    expect(line).not.toContain(ADMIN_KEY);
    expect(line).not.toContain('range=7d');
    expect(raw).not.toContain(ADMIN_KEY);
  });

  it('a refused mutation changes nothing', async () => {
    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;
    const added = await request(app, 'POST', '/api/keys', {
      platform: 'groq', key: 'gsk_lockdown_test', label: 'lockdown',
    }, router.admin);
    const id = added.body.id;

    const chain = (await request(app, 'GET', '/api/fallback', undefined, router.admin)).body;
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
      keys: (await request(app, 'GET', '/api/keys', undefined, router.admin)).body,
      health: (await request(app, 'GET', '/api/health', undefined, router.admin)).body,
      chain: (await request(app, 'GET', '/api/fallback', undefined, router.admin)).body
        .map((e: any) => [e.modelDbId, e.priority, e.enabled]),
      unifiedKey: (await request(app, 'GET', '/api/settings/api-key', undefined, router.admin)).body.apiKey,
    });

    const refused: [label: string, configure: () => void, headers: Record<string, string>][] = [
      ['no Admin key configured', () => { delete process.env.FREELLM_ADMIN_KEY; }, {}],
      ['anonymous', () => {}, {}],
      ['the FreeLLM key', () => {}, router.auth],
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

    // Odd spellings match no router at all — neither the gate nor any admin
    // route. What stands in for them depends on the deployment (no dashboard
    // built, one under a dot-directory, a normal one serving its index.html),
    // so assert only what matters: never an admin answer.
    for (const path of ['/%61pi/keys', '//api/keys', '/api;ping']) {
      const { status, headers } = await request(app, 'GET', path);
      const notAnAdminAnswer = status === 401 || status === 503
        || !headers.get('content-type')?.includes('json');
      expect(notAnAdminAnswer, path).toBe(true);
    }

    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;
    expect((await request(app, 'GET', '/api/nope')).status).toBe(401);
  });

  it('proxy-key callers see no change on /v1 while the gate is active', async () => {
    process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;
    const seeded = await request(app, 'POST', '/api/keys', {
      platform: 'groq', key: 'gsk_lockdown_test', label: 'lockdown',
    }, router.admin);
    expect(seeded.status).toBe(201);
    router.replan(() => ({ kind: 'ok' }));

    const models = await request(app, 'GET', '/v1/models', undefined, router.auth);
    expect(models.status).toBe(200);
    expect(models.body.data[0].id).toBe('auto');

    const chat = await request(app, 'POST', '/v1/chat/completions', {
      messages: [{ role: 'user', content: 'ping' }],
    }, router.auth);
    expect(chat.status).toBe(200);
    expect(chat.body.choices[0].message.content).toBe(`answer from ${chat.body.model}`);

    // The Admin key is an owner credential, not a proxy credential.
    const adminOnProxy = await request(app, 'POST', '/v1/chat/completions', {
      messages: [{ role: 'user', content: 'ping' }],
    }, router.admin);
    expect(adminOnProxy.status).toBe(401);
    expect(adminOnProxy.body.error.type).toBe('authentication_error');
  });
});
