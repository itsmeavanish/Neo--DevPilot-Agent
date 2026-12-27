/**
 * Verified models: a model counts as verified only while a recent probe of
 * it passed. The probe is `verifyModels()` (the same function the manual
 * probe script and the in-process schedule call); its result is read back
 * through the model catalog endpoints.
 */
import { describe, it, expect, afterEach, vi } from 'vitest';
import { startRouter, request, always, modelsOf, quietLog } from '../helpers/routerHarness.js';

const GROQ_UP = { platform: 'groq', key: 'gsk_verify_test', plan: always({ kind: 'ok' }) };
const MISTRAL_404 = {
  platform: 'mistral', key: 'mistral_verify_test',
  plan: always({ kind: 'status', status: 404, message: 'model not found' }),
};
const PROBE = { limit: 0, force: true, gapMs: 0 };

const T0 = new Date('2026-12-27T12:00:00Z');
const HOUR = 60 * 60 * 1000;

/** Groq's enabled models in the order the Router would try them. */
const groqByPriority = (db: { prepare: (sql: string) => { all: () => Array<{ model_id: string }> } }) =>
  db.prepare(`
    SELECT m.model_id FROM models m
    JOIN fallback_config fc ON fc.model_db_id = m.id
    WHERE m.platform = 'groq' AND m.enabled = 1
    ORDER BY fc.priority, m.id
  `).all().map(r => r.model_id);

const catalog = async (router: Awaited<ReturnType<typeof startRouter>>) => {
  const openai = await request(router.app, 'GET', '/v1/models');
  expect(openai.status).toBe(200);
  const dashboard = await request(router.app, 'GET', '/api/models', undefined, router.admin);
  expect(dashboard.status).toBe(200);
  return { openai: openai.body.data, dashboard: dashboard.body };
};

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  delete process.env.ENCRYPTION_KEY;
  for (const key of Object.keys(process.env)) if (key.startsWith('MODEL_VERIFY_')) delete process.env[key];
});

describe('Model catalog', () => {
  it('lists every enabled model as unverified until a probe has run; "auto" is not a model', async () => {
    const router = await startRouter([GROQ_UP]);

    const { openai, dashboard } = await catalog(router);

    expect(openai[0].id).toBe('auto');
    expect(openai[0]).not.toHaveProperty('verified');
    const models = openai.slice(1);
    expect(models.length).toBeGreaterThan(5);
    for (const m of models) expect(m).toMatchObject({ verified: false, verified_at: null });
    for (const m of dashboard) expect(m).toMatchObject({ verified: false, verifiedAt: null });
  });

  it('a model that answers the probe is verified, with the time it did; one that fails is not', async () => {
    quietLog();
    const router = await startRouter([GROQ_UP, MISTRAL_404]);
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(T0);
    const { verifyModels } = await import('../../services/verify.js');

    const outcomes = await verifyModels(PROBE);

    expect(outcomes.filter(o => o.ok).map(o => o.modelId).sort()).toEqual(modelsOf(router.tried, 'groq').sort());
    expect(outcomes.filter(o => !o.ok).map(o => o.modelId).sort()).toEqual(modelsOf(router.tried, 'mistral').sort());

    const { openai, dashboard } = await catalog(router);
    const byId = new Map(openai.slice(1).map(m => [m.id, m]));
    const dashById = new Map(dashboard.map(m => [m.modelId, m]));
    for (const modelId of modelsOf(router.tried, 'groq')) {
      expect(byId.get(modelId)).toMatchObject({ verified: true, verified_at: T0.toISOString() });
      expect(dashById.get(modelId)).toMatchObject({ verified: true, verifiedAt: T0.toISOString() });
    }
    for (const modelId of modelsOf(router.tried, 'mistral')) {
      expect(byId.get(modelId)).toMatchObject({ verified: false, verified_at: null });
      expect(dashById.get(modelId)).toMatchObject({ verified: false, verifiedAt: null });
    }
  });

  it('a verification only counts while it is recent', async () => {
    const router = await startRouter([GROQ_UP]);
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(T0);
    const { verifyModels } = await import('../../services/verify.js');
    const [outcome] = await verifyModels({ ...PROBE, limit: 1 });
    expect(outcome.ok).toBe(true);
    const verified = async () => (await catalog(router)).openai.find(m => m.id === outcome.modelId).verified;

    vi.setSystemTime(new Date(T0.getTime() + 24 * HOUR));
    expect(await verified()).toBe(true);

    // Default recency window is 48h; a day later that is gone.
    vi.setSystemTime(new Date(T0.getTime() + 49 * HOUR));
    expect(await verified()).toBe(false);
  });

  it('a model that fails its re-probe stops being verified', async () => {
    quietLog();
    const router = await startRouter([GROQ_UP]);
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(T0);
    const { verifyModels } = await import('../../services/verify.js');
    const [outcome] = await verifyModels({ ...PROBE, limit: 1 });

    router.replan(() => ({ kind: 'status', status: 500, message: 'upstream down' }));
    vi.setSystemTime(new Date(T0.getTime() + 25 * HOUR)); // past the 24h probe interval
    const again = (await verifyModels({ limit: 0, gapMs: 0 })).find(o => o.modelId === outcome.modelId);

    expect(again).toMatchObject({ ok: false, error: expect.stringContaining('API error 500') });
    const { openai } = await catalog(router);
    expect(openai.find(m => m.id === outcome.modelId)).toMatchObject({ verified: false, verified_at: null });
  });

  it('a run probes at most the batch, never-probed first in routing order, and later runs carry on', async () => {
    quietLog();
    const router = await startRouter([GROQ_UP]);
    const { verifyModels } = await import('../../services/verify.js');
    const order = groqByPriority(router.db);
    expect(order.length).toBeGreaterThan(4);

    const first = await verifyModels({ ...PROBE, limit: 4 });
    expect(first.map(o => o.modelId)).toEqual(order.slice(0, 4));

    const second = await verifyModels({ limit: 4, gapMs: 0 });
    expect(second.map(o => o.modelId)).toEqual(order.slice(4, 8));

    const third = await verifyModels({ limit: 4, gapMs: 0 });
    expect(third.map(o => o.modelId)).toEqual(order.slice(8));

    // Everything was probed inside the interval — nothing is due.
    expect(await verifyModels({ gapMs: 0 })).toEqual([]);
  });

  it('a model that cannot be routed right now is left for the next run, not marked failed', async () => {
    const router = await startRouter([GROQ_UP]);
    const { verifyModels } = await import('../../services/verify.js');
    const { setCooldown } = await import('../../services/ratelimit.js');
    const keyId = (router.db.prepare("SELECT id FROM api_keys WHERE platform = 'groq'").get() as { id: number }).id;
    const [cooling] = groqByPriority(router.db);
    setCooldown('groq', cooling, keyId, HOUR);

    const outcomes = await verifyModels({ ...PROBE, limit: 1 });

    expect(outcomes.map(o => o.modelId)).toEqual([groqByPriority(router.db)[1]]);
    const row = router.db.prepare('SELECT verified_at, probed_at FROM models WHERE model_id = ?').get(cooling) as { verified_at: string | null; probed_at: string | null };
    expect(row).toEqual({ verified_at: null, probed_at: null });
  });
});

describe('Model verification schedule', () => {
  async function scheduledRuns(env: Record<string, string>) {
    const router = await startRouter([GROQ_UP]);
    const models = groqByPriority(router.db).length;
    Object.assign(process.env, env);
    vi.useFakeTimers(); // time only moves when the test says so
    const verify = await import('../../services/verify.js');
    verify.startModelVerifier();
    /** Advance the clock, letting every run that starts inside the window finish. */
    const probesAfter = async (ms: number) => {
      await vi.advanceTimersByTimeAsync(ms);
      return router.tried.length;
    };
    return { verify, probesAfter, models };
  }

  // The first run starts 15s after boot and pauses between probes.
  const firstRunWindow = 15_000 + 20 * 1_500;

  it('probes shortly after start, then again one interval after that run', async () => {
    const { verify, probesAfter, models } = await scheduledRuns({ MODEL_VERIFY_INTERVAL_HOURS: '24' });
    try {
      const firstRun = await probesAfter(firstRunWindow);
      expect(firstRun).toBe(models); // every enabled Groq model, once

      expect(await probesAfter(23 * HOUR)).toBe(firstRun); // not due until a full interval later
      expect(await probesAfter(2 * HOUR)).toBe(firstRun * 2); // due → probed again
    } finally {
      verify.stopModelVerifier();
    }
  });

  it('a zero interval is a misconfiguration, not a hot loop of probes', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const { verify, probesAfter, models } = await scheduledRuns({ MODEL_VERIFY_INTERVAL_HOURS: '0' });
    try {
      const firstRun = await probesAfter(firstRunWindow);
      expect(firstRun).toBe(models);

      // Falls back to the default interval: an hour later, nothing more.
      expect(await probesAfter(1 * HOUR)).toBe(firstRun);
    } finally {
      verify.stopModelVerifier();
    }
    expect(warn).toHaveBeenCalledWith(expect.stringMatching(/MODEL_VERIFY_INTERVAL_HOURS=0 .*default \(24h\)/));
  });

  it('an interval below one hour is raised to one hour and said so at startup', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    // 0.001h is 3.6 seconds: a probe of every provider, for as long as the process lives.
    const { verify, probesAfter, models } = await scheduledRuns({ MODEL_VERIFY_INTERVAL_HOURS: '0.001' });
    try {
      const firstRun = await probesAfter(firstRunWindow);
      expect(firstRun).toBe(models);

      expect(await probesAfter(59 * 60_000)).toBe(firstRun); // the floor is an hour
      expect(await probesAfter(2 * 60_000)).toBe(firstRun * 2);
    } finally {
      verify.stopModelVerifier();
    }
    expect(warn).toHaveBeenCalledWith(expect.stringMatching(/MODEL_VERIFY_INTERVAL_HOURS=0\.001 .*1h minimum/));
  });

  it('a warning is said once, not on every read of the setting', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const { verify, probesAfter } = await scheduledRuns({ MODEL_VERIFY_INTERVAL_HOURS: '0.001' });
    try {
      await probesAfter(firstRunWindow + 2 * HOUR); // two runs, several reads
    } finally {
      verify.stopModelVerifier();
    }
    expect(warn.mock.calls.filter(call => String(call[0]).includes('MODEL_VERIFY_INTERVAL_HOURS'))).toHaveLength(1);
  });

  it('the probe can be switched off', async () => {
    const log = vi.spyOn(console, 'log').mockImplementation(() => {});
    const { verify, probesAfter } = await scheduledRuns({ MODEL_VERIFY_ENABLED: 'false' });
    try {
      expect(await probesAfter(48 * HOUR)).toBe(0);
    } finally {
      verify.stopModelVerifier();
    }
    expect(log).toHaveBeenCalledWith(expect.stringMatching(/verification is off/));
  });

  it('a TTL below one hour does not un-verify everything between runs; zero means the default', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const router = await startRouter([GROQ_UP]);
    process.env.MODEL_VERIFY_TTL_HOURS = '0';
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(T0);
    const { verifyModels, startModelVerifier, stopModelVerifier } = await import('../../services/verify.js');
    startModelVerifier(); // the settings are read — and corrected — at startup
    stopModelVerifier();

    const [outcome] = await verifyModels({ ...PROBE, limit: 1 });
    const verified = async () => (await catalog(router)).openai.find(m => m.id === outcome.modelId).verified;
    expect(await verified()).toBe(true);

    vi.setSystemTime(new Date(T0.getTime() + 47 * HOUR)); // still inside the default 48h window
    expect(await verified()).toBe(true);

    expect(warn).toHaveBeenCalledWith(expect.stringMatching(/MODEL_VERIFY_TTL_HOURS=0 .*default \(48h\)/));
  });
});
