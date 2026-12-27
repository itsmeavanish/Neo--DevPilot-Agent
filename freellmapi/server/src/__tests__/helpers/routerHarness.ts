/**
 * Test harness: a pristine Router (fresh in-memory DB, no cooldowns, no
 * sticky sessions) behind the real express app, with its upstreams replaced
 * by scripted fakes. Using a fresh module graph per test is what keeps one
 * test's failures from changing the next one's routing.
 *
 * A fake upstream is scripted PER ATTEMPT — "the first model tried fails like
 * this, the rest answer" — and records what was tried.
 */
import type { Express } from 'express';
import type { Database } from 'better-sqlite3';
import { expect, vi } from 'vitest';

/** How one upstream attempt goes. */
export type Plan =
  | { kind: 'status'; status: number; message: string; param?: string }
  | { kind: 'abort' }
  | { kind: 'stream'; frames: string[]; then?: 'close' | 'fail' }
  /** HTTP 200 with whatever body the upstream liked — a broken one, usually. */
  | { kind: 'raw'; text: string }
  | { kind: 'ok' };

export type Planner = (attempt: number, model: string) => Plan;
/** The first attempts go as scripted (in order); any further attempt answers normally. */
export const thenAnswers = (...steps: Plan[]): Planner => (attempt) => steps[attempt - 1] ?? answers();
/** Every attempt goes this way. */
export const always = (plan: Plan): Planner => () => plan;

export const answers = (): Plan => ({ kind: 'ok' });
export const emptyStream = (): Plan => ({ kind: 'stream', frames: [] });

const encoder = new TextEncoder();
export const sse = (payload: unknown) => `data: ${JSON.stringify(payload)}\n\n`;
export const DONE = 'data: [DONE]\n\n';
export const wireFrame = (payload: unknown) => JSON.stringify(payload);

export function textChunk(model: string, text: string): object {
  return {
    id: 'c1', object: 'chat.completion.chunk', created: 1, model,
    choices: [{ index: 0, delta: { content: text }, finish_reason: null }],
  };
}

export function completion(model: string, text: string): object {
  return {
    id: 'chatcmpl-1', object: 'chat.completion', created: 1, model,
    choices: [{ index: 0, message: { role: 'assistant', content: text }, finish_reason: 'stop' }],
    usage: { prompt_tokens: 3, completion_tokens: 2, total_tokens: 5 },
  };
}

function sseBody(frames: string[], then: 'close' | 'fail'): ReadableStream<Uint8Array> {
  let i = 0;
  return new ReadableStream<Uint8Array>({
    pull(controller) {
      if (i < frames.length) controller.enqueue(encoder.encode(frames[i++]));
      else if (then === 'fail') controller.error(new TypeError('terminated'));
      else controller.close();
    },
  });
}

function respond(plan: Plan, model: string, stream: boolean): Response {
  switch (plan.kind) {
    case 'status': {
      const error: Record<string, unknown> = { message: plan.message };
      if (plan.param) error.param = plan.param;
      return new Response(JSON.stringify({ error }), { status: plan.status });
    }
    case 'abort':
      throw new DOMException('This operation was aborted', 'AbortError');
    case 'stream':
      return new Response(sseBody(plan.frames, plan.then ?? 'close'), { status: 200 });
    case 'raw':
      return new Response(plan.text, { status: 200 });
    case 'ok':
      return stream
        ? new Response(sseBody([sse(textChunk(model, `answer from ${model}`)), DONE], 'close'), { status: 200 })
        : new Response(JSON.stringify(completion(model, `answer from ${model}`)), { status: 200 });
  }
}

/** One chat attempt an upstream saw. */
export interface Attempt {
  platform: string;
  model: string;
}

export interface Upstream {
  platform: string;
  /** API key the Router is given for this platform. */
  key: string;
  plan?: Planner;
}

export interface RouterHarness {
  app: Express;
  /** Bearer headers that pass the proxy's auth check. */
  auth: { Authorization: string };
  /** Bearer headers that pass the Admin key gate (every /api route except ping). */
  admin: { Authorization: string };
  db: Database;
  /** Every chat attempt the upstreams saw, in order. */
  tried: Attempt[];
  /** Swap the scripted upstreams for a per-model plan. */
  replan: (plan: (platform: string, model: string) => Plan) => void;
}

// Provider base URLs, by platform, as registered in providers/index.ts.
export const UPSTREAM_URL: Record<string, string> = {
  groq: 'https://api.groq.com/openai/v1/chat/completions',
  mistral: 'https://api.mistral.ai/v1/chat/completions',
};

// Hermetic by construction: the only URLs a test can fetch are the scripted
// chat-completions endpoints above and the harness's own loopback calls to the
// Router under test. ANYTHING else — another provider's host, a new endpoint
// on a known host — fails the test instead of silently reaching the network.
const LOOPBACK = /^https?:\/\/(?:127\.0\.0\.1|localhost|\[::1\])(?::\d+)?\//;

/** Model ids among the attempts (optionally only one platform's). */
export const modelsOf = (tried: Attempt[], platform?: string): string[] =>
  tried.filter(a => !platform || a.platform === platform).map(a => a.model);

/**
 * The Admin key the harness configures on every Router it starts. An obvious
 * fake — never a real credential. Tests that talk to the admin API (/api/*,
 * owner-only) send it with `adminHeaders()` or `router.admin`.
 */
export const ADMIN_KEY = 'router-admin-key-for-tests';
export const adminHeaders = () => ({ Authorization: `Bearer ${ADMIN_KEY}` });

export async function startRouter(upstreams: Upstream[]): Promise<RouterHarness> {
  vi.resetModules();
  process.env.ENCRYPTION_KEY = '0'.repeat(64);
  // Adding a key is an owner action, so the harness must be able to act as one.
  process.env.FREELLM_ADMIN_KEY = ADMIN_KEY;
  const db = await import('../../db/index.js');
  const { createApp } = await import('../../app.js');
  db.initDb(':memory:');
  const app = createApp();

  const origFetch = global.fetch;
  const tried: Attempt[] = [];
  const attemptCount = new Map<string, number>();
  let planFor = (platform: string, attempt: number, model: string): Plan =>
    upstreams.find(u => u.platform === platform)?.plan?.(attempt, model) ?? answers();
  vi.spyOn(global, 'fetch').mockImplementation(async (url, init) => {
    const urlStr = typeof url === 'string' ? url : url.toString();
    const platform = Object.entries(UPSTREAM_URL).find(([, prefix]) => urlStr.startsWith(prefix))?.[0];
    if (!platform) {
      if (!LOOPBACK.test(urlStr)) throw new Error(`Unscripted fetch in test (script it or mock it): ${urlStr}`);
      return origFetch(url, init);
    }
    const body = JSON.parse((init as RequestInit).body as string);
    const attempt = (attemptCount.get(platform) ?? 0) + 1;
    attemptCount.set(platform, attempt);
    tried.push({ platform, model: body.model });
    return respond(planFor(platform, attempt, body.model), body.model, body.stream === true);
  });

  for (const upstream of upstreams) {
    const added = await request(app, 'POST', '/api/keys', {
      platform: upstream.platform, key: upstream.key, label: `${upstream.platform}-test`,
    }, adminHeaders());
    expect(added.status).toBe(201);
  }

  return {
    app,
    // Read at use, not at start: an owner regenerating the key
    // (POST /api/settings/api-key/regenerate) changes what the proxy accepts.
    get auth() { return { Authorization: `Bearer ${db.getUnifiedApiKey()}` }; },
    admin: adminHeaders(),
    db: db.getDb(),
    tried,
    replan: (plan) => { planFor = (platform, _attempt, model) => plan(platform, model); },
  };
}

export async function request(
  app: Express,
  method: string,
  path: string,
  body?: unknown,
  headers: Record<string, string> = {},
): Promise<{ status: number; body: any; raw: string; headers: Headers }> {
  const server = app.listen(0);
  const addr = server.address() as { port: number };
  try {
    const res = await fetch(`http://127.0.0.1:${addr.port}${path}`, {
      method,
      headers: { 'Content-Type': 'application/json', ...headers },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const raw = await res.text();
    let json: any = null;
    try { json = JSON.parse(raw); } catch { /* SSE body */ }
    return { status: res.status, body: json, raw, headers: res.headers };
  } finally {
    server.close();
  }
}

export const chat = (messages: unknown[], extra: Record<string, unknown> = {}) => ({ messages, ...extra });
export const hi = (extra: Record<string, unknown> = {}) => chat([{ role: 'user', content: 'hi' }], extra);
export const hiStream = () => hi({ stream: true });
export const frames = (raw: string) => raw.split('\n').filter(l => l.startsWith('data: ')).map(l => l.slice(6));
export const errorOf = (frame: string) => JSON.parse(frame).error;

/** The proxy narrates every rotation on stdout; keep it out of the test log. */
export function quietLog() {
  vi.spyOn(console, 'log').mockImplementation(() => {});
  vi.spyOn(console, 'error').mockImplementation(() => {});
}
