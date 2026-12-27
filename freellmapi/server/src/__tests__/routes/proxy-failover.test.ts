/**
 * Router failover, driven through the real HTTP app against a scripted
 * upstream (see helpers/routerHarness.ts). Nothing here depends on catalog
 * order: tests say "the first model the Router tries fails like this".
 */
import { describe, it, expect, afterEach, vi } from 'vitest';
import {
  startRouter, thenAnswers, always, answers, emptyStream, sse, DONE, wireFrame,
  textChunk, request, chat, hi, hiStream, frames, errorOf, modelsOf, quietLog,
} from '../helpers/routerHarness.js';

const GROQ = { platform: 'groq', key: 'gsk_failover_test' };
/** Start a pristine Router with one Groq key and a scripted upstream. */
const groqRouter = (plan: ReturnType<typeof thenAnswers>) => startRouter([{ ...GROQ, plan }]);

afterEach(() => {
  vi.restoreAllMocks();
  delete process.env.ENCRYPTION_KEY;
});

describe('failover before the first token, decided by the upstream status code', () => {
  it.each([[429, 'Rate limit reached'], [408, 'Request Timeout'], [503, 'Service Unavailable']] as const)(
    'HTTP %s from the first model rotates to the next one',
    async (status, message) => {
      quietLog();
      const router = await groqRouter(thenAnswers({ kind: 'status', status, message }));

      const res = await request(router.app, 'POST', '/v1/chat/completions', hi(), router.auth);

      const tried = modelsOf(router.tried);
      expect(res.status).toBe(200);
      expect(tried).toHaveLength(2);
      expect(tried[1]).not.toBe(tried[0]);
      expect(res.headers.get('x-fallback-attempts')).toBe('1');
      expect(res.body.choices[0].message.content).toBe(`answer from ${tried[1]}`);
    },
  );

  it('an upstream timeout rotates to the next model', async () => {
    quietLog();
    const router = await groqRouter(thenAnswers({ kind: 'abort' }));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hi(), router.auth);

    expect(res.status).toBe(200);
    expect(router.tried).toHaveLength(2);
    expect(res.body.choices[0].message.content).toBe(`answer from ${router.tried[1].model}`);
  });

  it('HTTP 429 before the first chunk rotates and the client only sees the second stream', async () => {
    quietLog();
    const router = await groqRouter(thenAnswers({ kind: 'status', status: 429, message: 'Rate limit reached' }));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hiStream(), router.auth);

    expect(res.status).toBe(200);
    expect(res.headers.get('content-type')).toContain('text/event-stream');
    expect(res.headers.get('x-fallback-attempts')).toBe('1');
    expect(router.tried).toHaveLength(2);
    expect(frames(res.raw)).toEqual([wireFrame(textChunk(router.tried[1].model, `answer from ${router.tried[1].model}`)), '[DONE]']);
  });

  it('an in-band upstream error before any token rotates to the next model', async () => {
    quietLog();
    // Some providers answer 200 and then report the failure as a data frame.
    const router = await groqRouter(thenAnswers({
      kind: 'stream', frames: [sse({ error: { message: 'No endpoints found', code: 404 } })],
    }));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hiStream(), router.auth);

    expect(res.status).toBe(200);
    expect(router.tried).toHaveLength(2);
    expect(res.headers.get('x-fallback-attempts')).toBe('1');
    expect(frames(res.raw)).toEqual([wireFrame(textChunk(router.tried[1].model, `answer from ${router.tried[1].model}`)), '[DONE]']);
  });
});

describe('fails fast', () => {
  it('a 400 that is not a tools rejection is returned to the client after ONE attempt', async () => {
    const router = await groqRouter(thenAnswers({ kind: 'status', status: 400, message: 'max_tokens must be <= 8192' }));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hi({ max_tokens: 9000 }), router.auth);

    expect(res.status).toBe(502);
    expect(res.body.error.type).toBe('provider_error');
    expect(res.body.error.upstream_status).toBe(400);
    expect(res.body.error.message).toContain('max_tokens must be <= 8192');
    expect(router.tried).toHaveLength(1);
  });

  it('a client mistake does not sideline the healthy model for the next request', async () => {
    const router = await groqRouter(always({ kind: 'status', status: 400, message: 'invalid temperature' }));

    const first = await request(router.app, 'POST', '/v1/chat/completions', hi(), router.auth);
    const second = await request(router.app, 'POST', '/v1/chat/completions', hi(), router.auth);

    // The model said no to a bad request; it is not on cooldown, so it is
    // still first in line for the next one.
    expect(first.status).toBe(502);
    expect(second.status).toBe(502);
    expect(modelsOf(router.tried)).toEqual([router.tried[0].model, router.tried[0].model]);
  });
});

describe('tools rejected', () => {
  const tools = [{ type: 'function', function: { name: 'get_weather', parameters: { type: 'object' } } }];

  it('a 400 that rejects tool calling rotates to a model that supports tools', async () => {
    quietLog();
    const router = await groqRouter(thenAnswers({
      kind: 'status', status: 400, message: 'Tool calling is not supported for this model',
    }));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hi({ tools }), router.auth);

    expect(res.status).toBe(200);
    expect(router.tried).toHaveLength(2);
    expect(res.headers.get('x-fallback-attempts')).toBe('1');
  });

  it('when every model rejects tools the client gets tools_unsupported, not a rate limit', async () => {
    quietLog();
    const router = await groqRouter(always({
      kind: 'status', status: 400, message: 'tools is not supported for this model', param: 'tools',
    }));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hi({ tools }), router.auth);

    expect(router.tried.length).toBeGreaterThan(1);
    expect(res.status).toBe(400);
    expect(res.body.error).toMatchObject({ type: 'invalid_request_error', code: 'tools_unsupported', upstream_status: 400 });
  });
});

describe('partial-stream failure', () => {
  it('ends with one explicit stream_error frame and no [DONE]', async () => {
    quietLog();
    const router = await groqRouter(thenAnswers({
      kind: 'stream', frames: [sse(textChunk('m', 'The answer is '))], then: 'fail',
    }));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hiStream(), router.auth);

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
    expect(router.tried).toHaveLength(1);
  });

  it('an in-band upstream error after the first token becomes the terminal stream_error frame', async () => {
    quietLog();
    const upstreamError = sse({ error: { message: 'Provider returned error', code: 502 } });
    const router = await groqRouter(thenAnswers({
      kind: 'stream', frames: [sse(textChunk('m', 'partial')), upstreamError, DONE],
    }));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hiStream(), router.auth);

    const events = frames(res.raw);
    // The upstream's own frame is not passed through: one failure, one frame.
    expect(events).toHaveLength(2);
    expect(events).not.toContain('[DONE]');
    expect(errorOf(events[1])).toMatchObject({ type: 'stream_error', upstream_status: 502 });
    expect(router.tried).toHaveLength(1);
  });
});

describe('zero-chunk upstream stream', () => {
  it('is an error that rotates to the next model, not a success', async () => {
    quietLog();
    const router = await groqRouter(thenAnswers(emptyStream()));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hiStream(), router.auth);

    expect(res.status).toBe(200);
    expect(router.tried).toHaveLength(2);
    expect(res.headers.get('x-fallback-attempts')).toBe('1');
    expect(frames(res.raw)).toEqual([wireFrame(textChunk(router.tried[1].model, `answer from ${router.tried[1].model}`)), '[DONE]']);
  });

  it('does not become the conversation\'s sticky model', async () => {
    quietLog();
    const router = await groqRouter(thenAnswers(emptyStream()));
    const turn = () => chat([
      { role: 'user', content: 'explain sticky sessions' },
      { role: 'assistant', content: 'first turn' },
      { role: 'user', content: 'go on' },
    ], { stream: true });

    // Turn 1: the first model streams nothing, the second answers.
    const first = await request(router.app, 'POST', '/v1/chat/completions', turn(), router.auth);
    const [emptyModel, answeringModel] = modelsOf(router.tried);
    expect(first.status).toBe(200);
    expect(answeringModel).toBeDefined();
    expect(answeringModel).not.toBe(emptyModel);

    // Turn 2 of the same conversation: the model that actually answered is
    // the sticky one, so it is tried first — not the model that streamed nothing.
    router.replan((_platform, model) => (model === emptyModel ? emptyStream() : answers()));
    router.tried.length = 0;
    const second = await request(router.app, 'POST', '/v1/chat/completions', turn(), router.auth);

    expect(second.status).toBe(200);
    expect(modelsOf(router.tried)).toEqual([answeringModel]);
    expect(frames(second.raw)).toEqual([wireFrame(textChunk(answeringModel!, `answer from ${answeringModel}`)), '[DONE]']);
  });

  it('when every stream is empty the client gets an error, not an empty success', async () => {
    quietLog();
    const router = await groqRouter(always(emptyStream()));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hiStream(), router.auth);

    expect(res.status).toBe(429);
    expect(res.body.error.type).toBe('rate_limit_error');
    expect(res.body.error.message).toContain('empty stream');
  });
});
