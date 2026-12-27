/**
 * The harness is what makes the suite hermetic: a test that reaches a URL
 * nobody scripted must fail loudly, never quietly hit the network.
 */
import { describe, it, expect, afterEach, vi } from 'vitest';
import { startRouter, UPSTREAM_URL } from './routerHarness.js';

afterEach(() => {
  vi.restoreAllMocks();
  delete process.env.ENCRYPTION_KEY;
});

describe('routerHarness', () => {
  it('any fetch that is neither a scripted upstream nor loopback fails the test', async () => {
    await startRouter([{ platform: 'groq', key: 'gsk_harness_test', plan: () => ({ kind: 'ok' }) }]);

    for (const url of [
      'https://api.groq.com/openai/v1/models', // a known provider host, an unscripted endpoint
      'https://generativelanguage.googleapis.com/v1beta/models', // a provider the test never declared
      'https://example.com/anything',
    ]) {
      await expect(fetch(url)).rejects.toThrow(/Unscripted fetch in test/);
    }
  });

  it('a scripted upstream is answered and loopback is left to the real fetch', async () => {
    const router = await startRouter([{ platform: 'groq', key: 'gsk_harness_test', plan: () => ({ kind: 'ok' }) }]);

    const res = await fetch(UPSTREAM_URL.groq, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model: 'probe', messages: [] }),
    });
    expect(res.status).toBe(200);
    expect(router.tried).toHaveLength(1);

    // A port nobody listens on: the real fetch runs, and fails as itself.
    await expect(fetch('http://127.0.0.1:1/health')).rejects.toThrow(/fetch failed/);
  });
});
