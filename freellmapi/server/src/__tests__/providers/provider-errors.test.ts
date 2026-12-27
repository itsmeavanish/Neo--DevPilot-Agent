import { describe, it, expect, vi, afterEach } from 'vitest';
import { OpenAICompatProvider } from '../../providers/openai-compat.js';
import { GoogleProvider } from '../../providers/google.js';
import { CohereProvider } from '../../providers/cohere.js';
import { CloudflareProvider } from '../../providers/cloudflare.js';
import { ProviderError } from '../../providers/base.js';

const messages = [{ role: 'user' as const, content: 'hi' }];

// One provider per wire format. Each must report the SAME facts — upstream
// status, parsed body — so the router can decide failover without reading
// the message back out of a string.
const cases: Array<[string, { chatCompletion: (...a: any[]) => Promise<any>; name: string; key: string }]> = [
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
});
