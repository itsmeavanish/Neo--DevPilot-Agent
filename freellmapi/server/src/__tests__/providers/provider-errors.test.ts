import { describe, it, expect, vi, afterEach } from 'vitest';
import { OpenAICompatProvider } from '../../providers/openai-compat.js';
import { GoogleProvider } from '../../providers/google.js';
import { CohereProvider } from '../../providers/cohere.js';
import { CloudflareProvider } from '../../providers/cloudflare.js';
import { ProviderError, type BaseProvider } from '../../providers/base.js';

const messages = [{ role: 'user' as const, content: 'hi' }];

// One provider per wire format. Each must report the SAME facts — upstream
// status, parsed body — so the router can decide failover without reading
// the message back out of a string.
const cases: Array<[string, BaseProvider, string, string]> = [
  ['OpenAI-compatible', new OpenAICompatProvider({ platform: 'groq', name: 'Groq', baseUrl: 'https://api.test/v1' }), 'Groq', 'k'],
  ['Google', new GoogleProvider(), 'Google AI Studio', 'k'],
  ['Cohere', new CohereProvider(), 'Cohere', 'k'],
  ['Cloudflare', new CloudflareProvider(), 'Cloudflare Workers AI', 'acct:tok'],
];

afterEach(() => vi.restoreAllMocks());

describe('Provider failures carry the upstream status', () => {
  describe.each(cases)('%s', (_label, provider, name, key) => {
    it('a non-2xx response is a ProviderError with its status and body', async () => {
      const body = { error: { message: 'Rate limit reached', type: 'rate_limit' } };
      vi.spyOn(global, 'fetch').mockResolvedValueOnce(
        new Response(JSON.stringify(body), { status: 429, statusText: 'Too Many Requests' }),
      );

      const failure = await provider.chatCompletion(key, messages, 'some-model').catch((e: unknown) => e);

      expect(failure).toBeInstanceOf(ProviderError);
      const err = failure as ProviderError;
      expect(err.kind).toBe('http');
      expect(err.status).toBe(429);
      expect(err.body).toEqual(body);
      // Message format is unchanged: logs and dashboards still read it.
      expect(err.message).toBe(`${name} API error 429: Rate limit reached`);
    });

    it('a request that hit the timeout is a ProviderError with no status', async () => {
      vi.spyOn(global, 'fetch').mockRejectedValueOnce(
        new DOMException('This operation was aborted', 'AbortError'),
      );

      const failure = await provider.chatCompletion(key, messages, 'some-model').catch((e: unknown) => e);

      expect(failure).toBeInstanceOf(ProviderError);
      expect((failure as ProviderError).kind).toBe('timeout');
      expect((failure as ProviderError).status).toBeUndefined();
      expect((failure as ProviderError).message).toContain(name);
    });

    it('a connection failure is a ProviderError naming the transport code', async () => {
      vi.spyOn(global, 'fetch').mockRejectedValueOnce(
        new TypeError('fetch failed', { cause: Object.assign(new Error('connect refused'), { code: 'ECONNREFUSED' }) }),
      );

      const failure = await provider.chatCompletion(key, messages, 'some-model').catch((e: unknown) => e);

      expect(failure).toBeInstanceOf(ProviderError);
      expect((failure as ProviderError).kind).toBe('network');
      expect((failure as ProviderError).status).toBeUndefined();
      expect((failure as ProviderError).message).toContain('ECONNREFUSED');
    });
  });

  it('Cloudflare reads the message from its errors[] array', async () => {
    vi.spyOn(global, 'fetch').mockResolvedValueOnce(
      new Response(JSON.stringify({ errors: [{ message: 'workers ai down' }] }), { status: 503, statusText: 'Service Unavailable' }),
    );
    const failure = await new CloudflareProvider().chatCompletion('acct:tok', messages, 'm').catch((e: unknown) => e);
    expect((failure as ProviderError).message).toBe('Cloudflare Workers AI API error 503: workers ai down');
  });

  it('a body that is not JSON falls back to the status text', async () => {
    vi.spyOn(global, 'fetch').mockResolvedValueOnce(
      new Response('<html>bad gateway</html>', { status: 502, statusText: 'Bad Gateway' }),
    );
    const failure = await new GoogleProvider().chatCompletion('k', messages, 'm').catch((e: unknown) => e);
    expect((failure as ProviderError).status).toBe(502);
    expect((failure as ProviderError).message).toBe('Google AI Studio API error 502: Bad Gateway');
  });

  it('a stream whose connection dies before any data is a network ProviderError', async () => {
    const body = new ReadableStream<Uint8Array>({
      pull(_controller) {
        throw new TypeError('terminated');
      },
    });
    vi.spyOn(global, 'fetch').mockResolvedValueOnce(new Response(body, { status: 200 }));

    const gen = new OpenAICompatProvider({ platform: 'groq', name: 'Groq', baseUrl: 'https://api.test/v1' })
      .streamChatCompletion('k', messages, 'm');
    const failure = await gen.next().then((r) => r, (e: unknown) => e);

    expect(failure).toBeInstanceOf(ProviderError);
    expect((failure as ProviderError).kind).toBe('network');
  });

  it('a body read that dies halfway through is a network ProviderError', async () => {
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode('{"choices": ['));
        controller.error(new TypeError('terminated'));
      },
    });
    vi.spyOn(global, 'fetch').mockResolvedValueOnce(new Response(body, { status: 200 }));

    const failure = await new OpenAICompatProvider({ platform: 'groq', name: 'Groq', baseUrl: 'https://api.test/v1' })
      .chatCompletion('k', messages, 'm').catch((e: unknown) => e);

    expect(failure).toBeInstanceOf(ProviderError);
    expect(failure).toMatchObject({ kind: 'network', status: undefined });
  });
});

/**
 * A 200 is not an answer by itself: the body has to be the JSON (or the SSE
 * frames) the provider promised. None of these paths may throw a bare
 * SyntaxError or TypeError — the Router only knows how to rotate on a
 * ProviderError.
 */
describe('a 2xx response that is not the answer it claims to be', () => {
  const okBody = JSON.stringify(completion());

  describe.each(cases)('%s', (_label, provider, name, key) => {
    // V8's JSON.parse message quotes the start of what arrived (e.g.
    // `Unexpected token '<', "<html>…" is not valid JSON`); the exact wording
    // belongs to the engine, so only the Router's own part is asserted.
    it.each([
      ['no body at all', () => new Response(null, { status: 200 }), 'a body that is not JSON ('],
      ['an empty body', () => new Response('', { status: 200 }), 'a body that is not JSON ('],
      ['an HTML interstitial', () => new Response('<html>Just a moment...</html>', { status: 200 }), 'a body that is not JSON ('],
      ['JSON that is not an object', () => new Response('[]', { status: 200 }), 'a JSON body that is not an object: []'],
    ])('non-streaming: %s is a protocol ProviderError', async (_case, make, expected) => {
      vi.spyOn(global, 'fetch').mockResolvedValueOnce(make());

      const failure = await provider.chatCompletion(key, messages, 'some-model').catch((e: unknown) => e);

      expect(failure).toBeInstanceOf(ProviderError);
      expect(failure).toMatchObject({ kind: 'protocol' });
      expect((failure as ProviderError).status).toBeUndefined();
      const message = (failure as ProviderError).message as string;
      expect(message.startsWith(`${name} returned 200 with ${expected}`)).toBe(true);
    });

    it('streaming: a 200 without a body is a protocol ProviderError', async () => {
      vi.spyOn(global, 'fetch').mockResolvedValueOnce(new Response(null, { status: 200 }));

      const failure = await provider.streamChatCompletion(key, messages, 'some-model').next().then((r) => r, (e: unknown) => e);

      expect(failure).toBeInstanceOf(ProviderError);
      expect(failure).toMatchObject({ kind: 'protocol' });
    });

    it('a 200 with a well-formed body still answers', async () => {
      // Google's wire format is not OpenAI's, so only the shared property is
      // asserted here: a good body does not raise.
      vi.spyOn(global, 'fetch').mockResolvedValueOnce(new Response(provider instanceof GoogleProvider
        ? JSON.stringify({ candidates: [{ content: { parts: [{ text: 'hi there' }] } }] })
        : okBody, { status: 200 }));
      const result = await provider.chatCompletion(key, messages, 'some-model');
      expect(result.choices[0].message.content).toBe('hi there');
    });
  });

  // OpenAI-style SSE: `data: {chunk}` frames closed by `data: [DONE]`.
  const openAiStyle = cases.filter(([label]) => label !== 'Google');
  const sseResponse = (text: string) => new Response(text, { status: 200 });
  const chunkJson = (text: string) => JSON.stringify({
    id: 'c1', object: 'chat.completion.chunk', created: 1, model: 'm',
    choices: [{ index: 0, delta: { content: text }, finish_reason: null }],
  });

  describe.each(openAiStyle)('%s stream', (_label, provider, name, key) => {
    it('a frame that is not a JSON object is dropped and the stream goes on — it never throws a bare error', async () => {
      // Dropped, not thrown: one bad chunk must not take the rest of the
      // answer down (the policy providers/google.test.ts pins).
      vi.spyOn(global, 'fetch').mockResolvedValueOnce(sseResponse(
        `data: ${chunkJson('one ')}\n\ndata: {"choices": [{"index": 0, "delta": {"con\n\ndata: null\n\n`
        + `data: []\n\ndata: ${chunkJson('two')}\n\ndata: [DONE]\n\n`,
      ));

      const texts: string[] = [];
      for await (const chunk of provider.streamChatCompletion(key, messages, 'some-model')) {
        texts.push(chunk.choices[0]?.delta?.content ?? '');
      }

      expect(texts).toEqual(['one ', 'two']);
    });

    it('the last frame is not lost when the body ends without a newline', async () => {
      vi.spyOn(global, 'fetch').mockResolvedValueOnce(sseResponse(`data: ${chunkJson('one ')}\n\ndata: ${chunkJson('two')}`));

      const texts: string[] = [];
      for await (const chunk of provider.streamChatCompletion(key, messages, 'some-model')) {
        texts.push(chunk.choices[0]?.delta?.content ?? '');
      }

      expect(texts).toEqual(['one ', 'two']);
    });

    it('comment lines, blank keep-alives and an empty data line are not frames', async () => {
      vi.spyOn(global, 'fetch').mockResolvedValueOnce(sseResponse(
        `: OPENROUTER PROCESSING\n\ndata:\n\ndata: ${chunkJson('hi')}\n\r\ndata: [DONE]\n\n`,
      ));

      const texts: string[] = [];
      for await (const chunk of provider.streamChatCompletion(key, messages, 'some-model')) {
        texts.push(chunk.choices[0]?.delta?.content ?? '');
      }

      expect(texts).toEqual(['hi']);
    });
  });

  describe('Google AI Studio stream', () => {
    const part = (text: string) => `data: ${JSON.stringify({ candidates: [{ content: { parts: [{ text }] } }] })}\n\n`;
    const textsOf = async (body: string) => {
      vi.spyOn(global, 'fetch').mockResolvedValueOnce(sseResponse(body));
      const texts: string[] = [];
      for await (const chunk of new GoogleProvider().streamChatCompletion('k', messages, 'm')) {
        if (chunk.choices[0]?.delta?.content) texts.push(chunk.choices[0].delta.content as string);
      }
      return texts;
    };

    it('a frame that parses but is not an object (null, an array) is dropped, not thrown', async () => {
      // The old loop handed `null` to the router, which read `.candidates`
      // off it — a TypeError the router could not classify.
      expect(await textsOf(`data: null\n\ndata: []\n\n${part('hi')}`)).toEqual(['hi']);
    });

    it('the last frame is not lost when the body ends without a newline', async () => {
      expect(await textsOf(`${part('one ')}data: ${JSON.stringify({ candidates: [{ content: { parts: [{ text: 'two' }] } }] })}`))
        .toEqual(['one ', 'two']);
    });
  });
});

function completion() {
  return {
    id: 'chatcmpl-1', object: 'chat.completion', created: 1, model: 'm',
    choices: [{ index: 0, message: { role: 'assistant', content: 'hi there' }, finish_reason: 'stop' }],
    usage: { prompt_tokens: 3, completion_tokens: 2, total_tokens: 5 },
  };
}
