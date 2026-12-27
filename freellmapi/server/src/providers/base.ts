import type {
  ChatMessage,
  ChatCompletionResponse,
  ChatCompletionChunk,
  ChatToolDefinition,
  ChatToolChoice,
  Platform,
} from '@freellmapi/shared/types.js';

export interface CompletionOptions {
  model?: string;
  temperature?: number;
  max_tokens?: number;
  top_p?: number;
  tools?: ChatToolDefinition[];
  tool_choice?: ChatToolChoice;
  parallel_tool_calls?: boolean;
}

/**
 * How a provider call failed. `http` means an upstream response was read and
 * `status` is its real status code; the other kinds never got a response.
 */
export type ProviderErrorKind = 'http' | 'timeout' | 'network' | 'protocol';

/**
 * Every failure a provider raises. The router decides failover from `status`
 * and `kind` — never by matching words in `message` (a model id or a provider
 * hint containing "500" or "not found" must not look like a status code).
 */
export class ProviderError extends Error {
  readonly kind: ProviderErrorKind;
  /** Upstream HTTP status when one was received; undefined otherwise. */
  readonly status: number | undefined;
  /** Parsed upstream error body, when the response was JSON. */
  readonly body: unknown;

  constructor(
    message: string,
    opts: { kind: ProviderErrorKind; status?: number; body?: unknown; cause?: unknown },
  ) {
    super(message, opts.cause !== undefined ? { cause: opts.cause } : undefined);
    this.name = 'ProviderError';
    this.kind = opts.kind;
    this.status = opts.status;
    this.body = opts.body;
  }
}

/** The human-readable message inside a provider error body, in any of the shapes providers use. */
function upstreamMessage(body: unknown): string | undefined {
  const error = (body as { error?: unknown } | null)?.error;
  if (typeof error === 'string') return error;
  const direct = (error as { message?: unknown } | null)?.message;
  if (typeof direct === 'string') return direct;
  const first = (body as { errors?: Array<{ message?: unknown }> } | null)?.errors?.[0]?.message;
  return typeof first === 'string' ? first : undefined;
}

/** The failure as a `ProviderError`, or undefined when it is not one. */
export function asProviderError(err: unknown): ProviderError | undefined {
  return err instanceof ProviderError ? err : undefined;
}

export abstract class BaseProvider {
  abstract readonly platform: Platform;
  abstract readonly name: string;

  abstract chatCompletion(
    apiKey: string,
    messages: ChatMessage[],
    modelId: string,
    options?: CompletionOptions,
  ): Promise<ChatCompletionResponse>;

  abstract streamChatCompletion(
    apiKey: string,
    messages: ChatMessage[],
    modelId: string,
    options?: CompletionOptions,
  ): AsyncGenerator<ChatCompletionChunk>;

  abstract validateKey(apiKey: string): Promise<boolean>;

  protected async fetchWithTimeout(
    url: string,
    init: RequestInit,
    timeoutMs = 15000,
  ): Promise<Response> {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), timeoutMs);
    try {
      return await fetch(url, { ...init, signal: controller.signal });
    } catch (err) {
      // fetch() rejecting means no response arrived — say how, as data.
      throw this.transportError(err, timeoutMs);
    } finally {
      clearTimeout(timeout);
    }
  }

  /** The failure for a non-2xx upstream response: real status + parsed body. */
  protected async httpError(res: Response): Promise<ProviderError> {
    const body = await res.json().catch(() => undefined);
    return new ProviderError(`${this.name} API error ${res.status}: ${upstreamMessage(body) ?? res.statusText}`, {
      kind: 'http',
      status: res.status,
      body,
    });
  }

  /** One read of an upstream stream body; a rejected read means the connection died. */
  protected async readChunk(
    reader: ReadableStreamDefaultReader<Uint8Array>,
  ): Promise<Awaited<ReturnType<ReadableStreamDefaultReader<Uint8Array>['read']>>> {
    try {
      return await reader.read();
    } catch (err) {
      throw this.transportError(err);
    }
  }

  private transportError(err: unknown, timeoutMs?: number): ProviderError {
    if (err instanceof Error && err.name === 'AbortError') {
      // The deadline is known only when the request's own timer fired.
      const detail = timeoutMs === undefined ? 'timed out' : `timed out after ${timeoutMs}ms`;
      return new ProviderError(`${this.name} request ${detail}`, { kind: 'timeout', cause: err });
    }
    // undici reports the socket-level reason on `cause.code` (ECONNREFUSED,
    // ECONNRESET, UND_ERR_SOCKET, ...); anything else keeps its own message.
    const code = (err as { cause?: { code?: unknown } } | null)?.cause?.code;
    const detail = typeof code === 'string' ? code : err instanceof Error ? err.message : String(err);
    return new ProviderError(`${this.name} network error (${detail})`, { kind: 'network', cause: err });
  }

  protected makeId(): string {
    return `chatcmpl-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  }
}
