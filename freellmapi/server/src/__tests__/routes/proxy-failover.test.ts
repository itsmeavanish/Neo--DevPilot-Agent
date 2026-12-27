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
  it('a 400 that is about the request, not the model, is returned to the client after ONE attempt', async () => {
    const router = await groqRouter(always({ kind: 'status', status: 400, message: 'invalid temperature' }));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hi(), router.auth);

    expect(res.status).toBe(502);
    expect(res.body.error).toMatchObject({ type: 'provider_error', upstream_status: 400 });
    expect(res.body.error.message).toContain('invalid temperature');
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

describe('a 200 that is not an answer', () => {
  it('a 200 whose body is not JSON rotates to the next model', async () => {
    quietLog();
    const router = await groqRouter(thenAnswers({ kind: 'raw', text: '<html>Just a moment...</html>' }));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hi(), router.auth);

    expect(res.status).toBe(200);
    expect(router.tried).toHaveLength(2);
    expect(res.headers.get('x-fallback-attempts')).toBe('1');
    expect(res.body.choices[0].message.content).toBe(`answer from ${router.tried[1].model}`);
  });

  it('a 200 without a body at all rotates too (stream)', async () => {
    quietLog();
    const router = await groqRouter(thenAnswers({ kind: 'raw', text: '' }));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hiStream(), router.auth);

    expect(res.status).toBe(200);
    expect(router.tried).toHaveLength(2);
    expect(frames(res.raw)).toEqual([wireFrame(textChunk(router.tried[1].model, `answer from ${router.tried[1].model}`)), '[DONE]']);
  });

  it('a stream whose last frame arrives without a trailing newline is delivered whole', async () => {
    // The upstream closed the connection right after its last token.
    const chunk = wireFrame(textChunk('m', 'the last word'));
    const router = await groqRouter(always({ kind: 'raw', text: `data: ${chunk}` }));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hiStream(), router.auth);

    expect(res.status).toBe(200);
    expect(JSON.parse(frames(res.raw)[0]).choices[0].delta.content).toBe('the last word');
  });
});

describe('the request does not fit this model', () => {
  it('a 400 about the model\'s context window or output cap rotates to a model that fits', async () => {
    quietLog();
    const router = await groqRouter(thenAnswers({
      kind: 'status', status: 400, message: "This model's maximum context length is 8192 tokens. However, you requested 20000 tokens",
    }));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hi({ max_tokens: 16000 }), router.auth);

    expect(res.status).toBe(200);
    expect(router.tried).toHaveLength(2);
    expect(res.headers.get('x-fallback-attempts')).toBe('1');
  });

  it('when no model fits, the client is told the request is too large — not rate-limited', async () => {
    quietLog();
    const router = await groqRouter(always({ kind: 'status', status: 400, message: 'max_tokens must be <= 8192' }));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hi({ max_tokens: 9000 }), router.auth);

    expect(router.tried.length).toBeGreaterThan(1);
    expect(res.status).toBe(413);
    expect(res.body.error).toMatchObject({ type: 'request_too_large', code: 'context_length_exceeded', upstream_status: 400 });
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

  it('a 400 about the tools that is not a known rejection fails fast, says so, and is logged', async () => {
    // E.g. a tool schema the provider will not validate: about the tools, but
    // no other model would take it either — rotating would sideline them all.
    quietLog();
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const router = await groqRouter(always({
      kind: 'status', status: 400, message: "tools[0].function.parameters: In context, property 'unit' is not defined",
    }));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hi({ tools }), router.auth);

    expect(res.status).toBe(502);
    expect(res.body.error).toMatchObject({ type: 'provider_error', code: 'tools_check_unknown', upstream_status: 400 });
    expect(res.body.error.message).toContain("property 'unit' is not defined");
    expect(router.tried).toHaveLength(1);
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0][0])).toContain('tools_check_unknown');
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

  it('when every stream is empty the client is told that, not that it was rate-limited', async () => {
    quietLog();
    const router = await groqRouter(always(emptyStream()));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hiStream(), router.auth);

    expect(res.status).toBe(502);
    expect(res.body.error).toMatchObject({ type: 'empty_stream', upstream_status: null });
    expect(res.body.error.message).toContain('empty stream');
  });
});

describe('when every model has failed, the client is told what the last failure was', () => {
  // It used to be 429 "All models rate-limited" whatever had happened.
  it.each([
    [{ kind: 'status', status: 401, message: 'Invalid API Key' }, 502, 'upstream_auth_error', 401],
    [{ kind: 'status', status: 403, message: 'Organization account is not active' }, 502, 'upstream_auth_error', 403],
    [{ kind: 'status', status: 402, message: 'A payment method is required' }, 502, 'upstream_payment_required', 402],
    [{ kind: 'status', status: 404, message: 'No endpoints found' }, 404, 'model_not_found', 404],
    [{ kind: 'status', status: 429, message: 'Rate limit reached' }, 429, 'rate_limit_error', 429],
    [{ kind: 'status', status: 500, message: 'Internal Server Error' }, 502, 'upstream_error', 500],
    [{ kind: 'abort' }, 504, 'upstream_timeout', null],
    [{ kind: 'raw', text: '<html>Just a moment...</html>' }, 502, 'upstream_error', null],
  ] as const)('%j', async (plan, status, type, upstreamStatus) => {
    quietLog();
    const router = await groqRouter(always(plan));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hi(), router.auth);

    expect(router.tried.length).toBeGreaterThan(1);
    expect(res.status).toBe(status);
    expect(res.body.error).toMatchObject({ type, upstream_status: upstreamStatus });
    if ('message' in plan) expect(res.body.error.message).toContain(plan.message);
  });

  it('a chain that ends in a different failure reports the last one', async () => {
    quietLog();
    // The first model's key is dead; every other one is rate-limited.
    const deadKey = { kind: 'status' as const, status: 401, message: 'Invalid API Key' };
    const limited = { kind: 'status' as const, status: 429, message: 'Rate limit reached' };
    const router = await groqRouter(thenAnswers(deadKey, ...Array(40).fill(limited)));

    const res = await request(router.app, 'POST', '/v1/chat/completions', hi(), router.auth);

    expect(res.status).toBe(429);
    expect(res.body.error).toMatchObject({ type: 'rate_limit_error', upstream_status: 429 });
    expect(res.body.error.message).toContain('Rate limit reached');
  });
});
