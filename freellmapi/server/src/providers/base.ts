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
 * How a provider call failed. `http` means an upstream error response was read
 * and `status` is its real status code; `protocol` means a success response
 * arrived but was not a usable answer (no body, not JSON, a broken stream
 * frame); `timeout` and `network` never got a response.
 */
export type ProviderErrorKind = 'http' | 'timeout' | 'network' | 'protocol';

/**
 * Every failure a provider raises — there is no other kind of throw on these
 * paths. The router decides failover from `status` and `kind`, never by
 * matching words in `message` (a model id or a provider hint containing "500"
 * or "not found" must not look like a status code).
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

/** A JSON object, or undefined for anything else (malformed JSON included). */
function parseJsonObject(text: string): Record<string, unknown> | undefined {
  try {
    const parsed = JSON.parse(text) as unknown;
    return parsed !== null && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : undefined;
  } catch {
    return undefined;
  }
}

/** The failure as a `ProviderError`, or undefined when it is not one. */
export function asProviderError(err: unknown): ProviderError | undefined {
  return err instanceof ProviderError ? err : undefined;
}

/** One frame of an SSE response body: the `[DONE]` marker, or a JSON object. */
export type SseFrame<T> = { done: true } | { done: false; json: T };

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

  /**
   * The JSON object a 2xx response carries. A success status is not an answer
   * by itself — an upstream that answers 200 with no body, an HTML page or
   * some other JSON has not answered — so that is a protocol ProviderError
   * like every other failure, and the Router can rotate past it.
   */
  protected async readJson<T extends object = Record<string, unknown>>(res: Response): Promise<T> {
    let parsed: unknown;
    try {
      parsed = await res.json();
    } catch (err) {
      // JSON.parse reports a body it cannot read as a SyntaxError (its message
      // quotes the start of what arrived); anything else means the body itself
      // could not be read — the connection died.
      if (err instanceof SyntaxError) throw this.protocolError(`${res.status} with a body that is not JSON (${err.message})`);
      throw this.transportError(err);
    }
    if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
      throw this.protocolError(`${res.status} with a JSON body that is not an object: ${JSON.stringify(parsed)}`, parsed);
    }
    return parsed as T;
  }

  /** The reader of a response body; a response without one is a protocol failure. */
  protected bodyReader(res: Response): ReadableStreamDefaultReader<Uint8Array> {
    if (!res.body) throw this.protocolError(`${res.status} with no body`);
    return res.body.getReader();
  }

  /**
   * Reads an SSE response body frame by frame.
   *
   * Only a `data:` line holding a JSON object is a frame. Comments, blank
   * keep-alives and empty `data:` lines carry nothing, and a frame that is
   * not a JSON object — unreadable JSON, `null`, an array — is dropped
   * rather than thrown: one bad chunk must not take the rest of the answer
   * down with it (providers/google.test.ts pins that). Nothing on this path
   * raises anything but a ProviderError. The last line counts even when the
   * body ends without a newline.
   */
  protected async *readSse<T extends object>(res: Response): AsyncGenerator<SseFrame<T>> {
    const reader = this.bodyReader(res);
    const decoder = new TextDecoder();
    let buffer = '';
    while (true) {
      const { done, value } = await this.readChunk(reader);
      if (done) {
        // The body has ended: what is left is the last line, newline or not.
        buffer += decoder.decode(); // finish any character split across chunks
        const last = buffer ? this.frameOf<T>(buffer) : undefined;
        if (last) yield last;
        return;
      }
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop() ?? '';
      for (const line of lines) {
        const frame = this.frameOf<T>(line);
        if (frame) yield frame;
      }
    }
  }

  /** The frame one line of an SSE body carries, or undefined when it carries none. */
  private frameOf<T extends object>(line: string): SseFrame<T> | undefined {
    const trimmed = line.trim();
    if (!trimmed.startsWith('data:')) return undefined;
    const data = trimmed.slice(5).trim();
    if (data === '') return undefined;
    if (data === '[DONE]') return { done: true };
    const json = parseJsonObject(data);
    return json ? { done: false, json: json as T } : undefined;
  }

  /** One read of an upstream stream body; a rejected read means the connection died. */
  private async readChunk(
    reader: ReadableStreamDefaultReader<Uint8Array>,
  ): Promise<Awaited<ReturnType<ReadableStreamDefaultReader<Uint8Array>['read']>>> {
    try {
      return await reader.read();
    } catch (err) {
      throw this.transportError(err);
    }
  }

  /** A response arrived but is not a usable answer. */
  private protocolError(what: string, body?: unknown): ProviderError {
    return new ProviderError(`${this.name} returned ${what}`, { kind: 'protocol', body });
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
