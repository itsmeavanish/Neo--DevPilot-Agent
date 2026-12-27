/**
 * Router failover, driven through the real HTTP app against a fake upstream.
 *
 * Every test starts from a pristine Router (fresh in-memory DB, no cooldowns,
 * no sticky sessions) so one test's failures cannot change the next one's
 * routing. The fake upstream is scripted PER ATTEMPT — "the first model the
 * Router tries fails like this, the rest answer" — and records which models
 * were tried, in order. Nothing here depends on catalog order.
 */
import { describe, it, expect, afterEach, vi } from 'vitest';
import type { Express } from 'express';

const GROQ = 'https://api.groq.com/openai/v1/chat/completions';
const encoder = new TextEncoder();

/** How one upstream attempt goes. */
type Plan =
  | { kind: 'status'; status: number; message: string; param?: string }
  | { kind: 'abort' }
  | { kind: 'stream'; frames: string[]; then?: 'close' | 'fail' }
  | { kind: 'ok' };

type Planner = (attempt: number, model: string) => Plan;

const sse = (payload: unknown) => `data: ${JSON.stringify(payload)}\n\n`;
const DONE = 'data: [DONE]\n\n';
const wireFrame = (payload: unknown) => JSON.stringify(payload);

function textChunk(model: string, text: string): object {
  return {
    id: 'c1', object: 'chat.completion.chunk', created: 1, model,
    choices: [{ index: 0, delta: { content: text }, finish_reason: null }],
  };
}

function completion(model: string, text: string): object {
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

function answer(plan: Plan, model: string, stream: boolean): Response {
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
    case 'ok':
      return stream
        ? new Response(sseBody([sse(textChunk(model, `answer from ${model}`)), DONE], 'close'), { status: 200 })
        : new Response(JSON.stringify(completion(model, `answer from ${model}`)), { status: 200 });
  }
}

/** What the fake upstream says about one model. */
const answers = (): Plan => ({ kind: 'ok' });
const emptyStream = (): Plan => ({ kind: 'stream', frames: [] });

type Planner = (attempt: number, model: string) => Plan;
/** The first attempts go as scripted (in order); any further attempt answers normally. */
const thenAnswers = (...steps: Plan[]): Planner => (attempt) => steps[attempt - 1] ?? answers();
/** Every attempt goes this way. */
const always = (plan: Plan): Planner => () => plan;

/**
 * Start a pristine Router with one Groq key and a scripted upstream.
 * `replan` swaps in a per-model script once a test knows which model was tried.
 */
async function startRouter(initial: Planner) {
  vi.resetModules();
  process.env.ENCRYPTION_KEY = '0'.repeat(64);
  const db = await import('../../db/index.js');
  const { createApp } = await import('../../app.js');
  db.initDb(':memory:');
  const app = createApp();

  const origFetch = global.fetch;
  const tried: string[] = [];
  let plan = initial;
  vi.spyOn(global, 'fetch').mockImplementation(async (url, init) => {
    const urlStr = typeof url === 'string' ? url : url.toString();
    if (!urlStr.startsWith(GROQ)) return origFetch(url, init);
    const body = JSON.parse((init as RequestInit).body as string);
    tried.push(body.model);
    return answer(plan(tried.length, body.model), body.model, body.stream === true);
  });

  const addKey = await request(app, 'POST', '/api/keys', { platform: 'groq', key: 'gsk_failover_test', label: 'failover' });
  expect(addKey.status).toBe(201);
  return {
    app,
    auth: { Authorization: `Bearer ${db.getUnifiedApiKey()}` },
    tried,
    replan: (perModel: (model: string) => Plan) => { plan = (_attempt, model) => perModel(model); },
  };
}

async function request(app: Express, method: string, path: string, body?: unknown, headers: Record<string, string> = {}) {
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

const chat = (messages: unknown[], extra: Record<string, unknown> = {}) => ({ messages, ...extra });
const hi = (extra: Record<string, unknown> = {}) => chat([{ role: 'user', content: 'hi' }], extra);
const hiStream = () => hi({ stream: true });
const frames = (raw: string) => raw.split('\n').filter(l => l.startsWith('data: ')).map(l => l.slice(6));
const errorOf = (frame: string) => JSON.parse(frame).error;

// The proxy narrates every rotation on stdout; keep it out of the test log.
function quietLog() {
  vi.spyOn(console, 'log').mockImplementation(() => {});
  vi.spyOn(console, 'error').mockImplementation(() => {});
}

afterEach(() => {
  vi.restoreAllMocks();
  delete process.env.ENCRYPTION_KEY;
});

describe('failover before the first token, decided by the upstream status code', () => {
  it.each([[429, 'Rate limit reached'], [408, 'Request Timeout'], [503, 'Service Unavailable']] as const)(
    'HTTP %s from the first model rotates to the next one',
    async (status, message) => {
      quietLog();
      const { app, auth, tried } = await startRouter(thenAnswers({ kind: 'status', status, message }));

      const res = await request(app, 'POST', '/v1/chat/completions', hi(), auth);

      expect(res.status).toBe(200);
      expect(tried).toHaveLength(2);
      expect(tried[1]).not.toBe(tried[0]);
      expect(res.headers.get('x-fallback-attempts')).toBe('1');
      expect(res.body.choices[0].message.content).toBe(`answer from ${tried[1]}`);
    },
  );

  it('an upstream timeout rotates to the next model', async () => {
    quietLog();
    const { app, auth, tried } = await startRouter(thenAnswers({ kind: 'abort' }));

    const res = await request(app, 'POST', '/v1/chat/completions', hi(), auth);

    expect(res.status).toBe(200);
    expect(tried).toHaveLength(2);
    expect(res.body.choices[0].message.content).toBe(`answer from ${tried[1]}`);
  });

  it('HTTP 429 before the first chunk rotates and the client only sees the second stream', async () => {
    quietLog();
    const { app, auth, tried } = await startRouter(thenAnswers({ kind: 'status', status: 429, message: 'Rate limit reached' }));

    const res = await request(app, 'POST', '/v1/chat/completions', hiStream(), auth);

    expect(res.status).toBe(200);
    expect(res.headers.get('content-type')).toContain('text/event-stream');
    expect(res.headers.get('x-fallback-attempts')).toBe('1');
    expect(tried).toHaveLength(2);
    expect(frames(res.raw)).toEqual([wireFrame(textChunk(tried[1], `answer from ${tried[1]}`)), '[DONE]']);
  });

  it('an in-band upstream error before any token rotates to the next model', async () => {
    quietLog();
    // Some providers answer 200 and then report the failure as a data frame.
    const { app, auth, tried } = await startRouter(thenAnswers({ kind: 'stream', frames: [sse({ error: { message: 'No endpoints found', code: 404 } })] }));

    const res = await request(app, 'POST', '/v1/chat/completions', hiStream(), auth);

    expect(res.status).toBe(200);
    expect(tried).toHaveLength(2);
    expect(res.headers.get('x-fallback-attempts')).toBe('1');
    expect(frames(res.raw)).toEqual([wireFrame(textChunk(tried[1], `answer from ${tried[1]}`)), '[DONE]']);
  });
});

describe('fails fast', () => {
  it('a 400 that is not a tools rejection is returned to the client after ONE attempt', async () => {
    const { app, auth, tried } = await startRouter(thenAnswers({ kind: 'status', status: 400, message: 'max_tokens must be <= 8192' }));

    const res = await request(app, 'POST', '/v1/chat/completions', hi({ max_tokens: 9000 }), auth);

    expect(res.status).toBe(502);
    expect(res.body.error.type).toBe('provider_error');
    expect(res.body.error.upstream_status).toBe(400);
    expect(res.body.error.message).toContain('max_tokens must be <= 8192');
    expect(tried).toHaveLength(1);
  });

  it('a client mistake does not sideline the healthy model for the next request', async () => {
    const { app, auth, tried } = await startRouter(always({ kind: 'status', status: 400, message: 'invalid temperature' }));

    const first = await request(app, 'POST', '/v1/chat/completions', hi(), auth);
    const second = await request(app, 'POST', '/v1/chat/completions', hi(), auth);

    // The model said no to a bad request; it is not on cooldown, so it is
    // still first in line for the next one.
    expect(first.status).toBe(502);
    expect(tried).toHaveLength(2);
    expect(tried[1]).toBe(tried[0]);
    expect(second.status).toBe(502);
  });
});

describe('tools rejected', () => {
  const tools = [{ type: 'function', function: { name: 'get_weather', parameters: { type: 'object' } } }];

  it('a 400 that rejects tool calling rotates to a model that supports tools', async () => {
    quietLog();
    const { app, auth, tried } = await startRouter(thenAnswers({ kind: 'status', status: 400, message: 'Tool calling is not supported for this model' }));

    const res = await request(app, 'POST', '/v1/chat/completions', hi({ tools }), auth);

    expect(res.status).toBe(200);
    expect(tried).toHaveLength(2);
    expect(res.headers.get('x-fallback-attempts')).toBe('1');
  });

  it('when every model rejects tools the client gets tools_unsupported, not a rate limit', async () => {
    quietLog();
    const { app, auth, tried } = await startRouter(always({ kind: 'status', status: 400, message: 'tools is not supported for this model', param: 'tools' }));

    const res = await request(app, 'POST', '/v1/chat/completions', hi({ tools }), auth);

    expect(tried.length).toBeGreaterThan(1);
    expect(res.status).toBe(400);
    expect(res.body.error).toMatchObject({ type: 'invalid_request_error', code: 'tools_unsupported', upstream_status: 400 });
  });
});

describe('partial-stream failure', () => {
  it('ends with one explicit stream_error frame and no [DONE]', async () => {
    quietLog();
    const { app, auth, tried } = await startRouter(thenAnswers({ kind: 'stream', frames: [sse(textChunk('m', 'The answer is '))], then: 'fail' }));

    const res = await request(app, 'POST', '/v1/chat/completions', hiStream(), auth);

    const events = frames(res.raw);
    expect(res.status).toBe(200);
    // Tokens that did arrive are kept…
    expect(JSON.parse(events[0]).choices[0].delta.content).toBe('The answer is ');
    // …and the stream ends with exactly one terminal error — never a [DONE].
    expect(events).toHaveLength(2);
    expect(events).not.toContain('[DONE]');
    expect(errorOf(events[1]).type).toBe('stream_error');
    expect(errorOf(events[1]).message).toContain('stream interrupted');
    // Tokens already left this model, so there is no rotation mid-answer.
    expect(tried).toHaveLength(1);
  });

  it('an in-band upstream error after the first token becomes the terminal stream_error frame', async () => {
    quietLog();
    const upstreamError = sse({ error: { message: 'Provider returned error', code: 502 } });
    const { app, auth, tried } = await startRouter(thenAnswers({ kind: 'stream', frames: [sse(textChunk('m', 'partial')), upstreamError, DONE] }));

    const res = await request(app, 'POST', '/v1/chat/completions', hiStream(), auth);

    const events = frames(res.raw);
    // The upstream's own frame is not passed through: one failure, one frame.
    expect(events).toHaveLength(2);
    expect(events).not.toContain('[DONE]');
    expect(errorOf(events[1])).toMatchObject({ type: 'stream_error', upstream_status: 502 });
    expect(tried).toHaveLength(1);
  });
});

describe('zero-chunk upstream stream', () => {
  it('is an error that rotates to the next model, not a success', async () => {
    quietLog();
    const { app, auth, tried } = await startRouter(thenAnswers(emptyStream()));

    const res = await request(app, 'POST', '/v1/chat/completions', hiStream(), auth);

    expect(res.status).toBe(200);
    expect(tried).toHaveLength(2);
    expect(res.headers.get('x-fallback-attempts')).toBe('1');
    expect(frames(res.raw)).toEqual([wireFrame(textChunk(tried[1], `answer from ${tried[1]}`)), '[DONE]']);
  });

  it('does not become the conversation\'s sticky model', async () => {
    quietLog();
    const router = await startRouter(thenAnswers(emptyStream()));
    const turn = (reply: string) => chat([
      { role: 'user', content: 'explain sticky sessions' },
      { role: 'assistant', content: reply },
      { role: 'user', content: 'go on' },
    ], { stream: true });

    // Turn 1: the first model streams nothing, the second answers.
    await request(router.app, 'POST', '/v1/chat/completions', turn('first turn'), router.auth);
    const [emptyModel, answeringModel] = router.tried;
    expect(answeringModel).toBeDefined();
    expect(answeringModel).not.toBe(emptyModel);

    // Turn 2 of the same conversation: the model that actually answered is
    // the sticky one, so it is tried first — not the model that streamed nothing.
    router.replan((model) => (model === emptyModel ? emptyStream() : answers()));
    router.tried.length = 0;
    const second = await request(router.app, 'POST', '/v1/chat/completions', turn('first turn again'), router.auth);

    expect(second.status).toBe(200);
    expect(router.tried[0]).toBe(answeringModel);
    expect(frames(second.raw)).toEqual([wireFrame(textChunk(answeringModel, `answer from ${answeringModel}`)), '[DONE]']);
  });

  it('when every stream is empty the client gets an error, not an empty success', async () => {
    quietLog();
    const { app, auth } = await startRouter(always(emptyStream()));

    const res = await request(app, 'POST', '/v1/chat/completions', hiStream(), auth);

    expect(res.status).toBe(429);
    expect(res.body.error.type).toBe('rate_limit_error');
    expect(res.body.error.message).toContain('empty stream');
  });
});
