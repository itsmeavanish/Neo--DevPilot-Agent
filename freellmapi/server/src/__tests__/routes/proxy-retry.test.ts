import { describe, it, expect } from 'vitest';
import { isRetryableError } from '../../routes/proxy.js';
import { ProviderError } from '../../providers/base.js';

const http = (status: number, message = `Groq API error ${status}: upstream said no`) =>
  new ProviderError(message, { kind: 'http', status });

const tools = [{ type: 'function' as const, function: { name: 'get_weather' } }];

describe('isRetryableError (failover decided by the upstream status code)', () => {
  describe('rotates to the next model before the first token', () => {
    it.each([429, 408, 500, 502, 503, 504])('HTTP %i', (status) => {
      expect(isRetryableError(http(status))).toBe(true);
    });

    it('an upstream timeout', () => {
      expect(isRetryableError(new ProviderError('Groq request timed out', { kind: 'timeout' }))).toBe(true);
    });

    it('a transport failure', () => {
      expect(isRetryableError(new ProviderError('fetch failed (ECONNRESET)', { kind: 'network' }))).toBe(true);
    });

    it('an empty upstream stream', () => {
      expect(isRetryableError(
        new ProviderError('Groq returned an empty stream for llama-3.3-70b-versatile', { kind: 'protocol' }),
      )).toBe(true);
    });
  });

  describe('dead ends for THIS model+key still rotate (another provider may work)', () => {
    it.each([401, 402, 403, 404, 413])('HTTP %i', (status) => {
      expect(isRetryableError(http(status))).toBe(true);
    });
  });

  describe('fails fast', () => {
    it('a 400 that is not about the model (a client mistake) is returned after ONE attempt', () => {
      expect(isRetryableError(http(400, 'Groq API error 400: invalid temperature'))).toBe(false);
    });

    it.each([405, 422])('HTTP %i', (status) => {
      expect(isRetryableError(http(status))).toBe(false);
    });

    it('is never guessed from the message text', () => {
      // The old substring matcher rotated on any message containing "500",
      // "not found" or "unavailable" — a model id or a provider hint could
      // trigger it. Without an upstream status there is nothing to go on.
      expect(isRetryableError(new Error('Model llama-3.1-500b not found, service unavailable'))).toBe(false);
      expect(isRetryableError(new Error('429'))).toBe(false);
      expect(isRetryableError(new Error('All models exhausted. Add more API keys or wait for rate limits to reset.'))).toBe(false);
    });

    it('non-error values', () => {
      expect(isRetryableError(undefined)).toBe(false);
      expect(isRetryableError('429')).toBe(false);
    });
  });

  describe('a 400 that is really about THIS model\'s size', () => {
    // Real phrasings: the request does not fit this model's context window or
    // output cap. Whether it fits is a property of the model, so another one
    // in the chain may take it — it rotates the way a 413 does.
    it.each([
      ['OpenAI', "This model's maximum context length is 128000 tokens. However, you requested 150000 tokens"],
      ['OpenRouter', 'Input length of 239073 exceeds context length of 131072'],
      ['Anthropic', 'prompt is too long: 257146 tokens > 200000 maximum'],
      ['Anthropic', 'input length and `max_tokens` exceed context limit: 16000 + 40000 > 200000'],
      ['Google', 'The input token count (123456) exceeds the maximum number of tokens allowed (32768).'],
      ['Mistral', 'Too many tokens in the request'],
      ['Groq', 'max_tokens must be <= 8192'],
      ['Cerebras', 'Invalid max_completion_tokens: must be at most 8192'],
      ['SambaNova', 'max_tokens must be between 1 and 8192'],
    ])('%s: "%s" rotates', (_provider, message) => {
      expect(isRetryableError(http(400, `X API error 400: ${message}`))).toBe(true);
    });

    it.each(['context_length_exceeded', 'request_too_large'])('a 400 whose code is %s rotates', (code) => {
      expect(isRetryableError(
        new ProviderError('OpenAI API error 400: could not run the request', { kind: 'http', status: 400, body: { error: { message: 'could not run the request', code } } }),
      )).toBe(true);
    });

    it('a 400 about max_tokens being too SMALL is a client mistake, not a size limit of the model', () => {
      expect(isRetryableError(http(400, "OpenAI API error 400: Invalid 'max_tokens': integer below minimum value. Expected a value >= 1"))).toBe(false);
    });
  });

  describe('tools rejected', () => {
    // Real 400s providers send when a model cannot take tools.
    it.each([
      'Groq API error 400: Tool calling is not supported for model \'llama-3.1-8b-instant\'. Please use a model that supports tool calling.',
      'OpenRouter API error 400: Endpoint qwen/qwen3-coder:free does not support tools.',
      'Cohere API error 400: invalid request: tools is not supported for this model',
      'Google API error 400: * GenerateContentRequest.tools: function declarations are not enabled for models/gemini-2.5-flash-lite',
      'Google API error 400: Please use the appropriate model for tool use and refer to the function calling documentation.',
      'GitHub Models API error 400: Unsupported parameter: \'tools\' is not supported with this model.',
      // …and the other ways of saying it.
      'OpenAI API error 400: Invalid parameter: functions with \'get_weather\' is not supported for this model.',
      'OpenAI API error 400: Invalid parameter: functions with \'tool_choice\' = \'required\' are not supported for this model.',
      'Anthropic API error 400: This model does not support tool use.',
      'Anthropic API error 400: tool_use blocks are not supported by this model. Please use a model with tool use enabled.',
      'Cloudflare API error 400: Function calling is not enabled for this model.',
      'Cloudflare API error 400: Tools are not supported for this model.',
      'Mistral API error 400: Function calling is not available for this model.',
      'Mistral API error 400: Tool calls cannot be used with this model; use a model that supports function calling.',
      'X API error 400: tool_choice is disabled for this model',
      'X API error 400: Tool use is only supported on newer models.',
    ])('rotates: %s', (message) => {
      expect(isRetryableError(http(400, message), { tools })).toBe(true);
    });

    it('a 400 naming the tools parameter rotates', () => {
      expect(isRetryableError(
        new ProviderError('OpenAI API error 400: unsupported parameter', {
          kind: 'http', status: 400, body: { error: { message: 'unsupported parameter', param: 'tools' } },
        }),
        { tools },
      )).toBe(true);
    });

    it('any other 400 fails fast even when tools were sent', () => {
      expect(isRetryableError(http(400, 'Groq API error 400: invalid temperature'), { tools })).toBe(false);
    });

    it('is never inferred when the request carried no tools', () => {
      expect(isRetryableError(http(400, 'Groq API error 400: tool calling is not supported for this model'))).toBe(false);
    });
  });
});
