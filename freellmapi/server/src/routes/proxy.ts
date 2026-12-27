import crypto from 'crypto';
import { Router } from 'express';
import type { Request, Response } from 'express';
import { z } from 'zod';
import type { ChatMessage } from '@freellmapi/shared/types.js';
import { routeRequest, recordRateLimitHit, recordSuccess, type RouteResult } from '../services/router.js';
import { recordRequest, recordTokens, setCooldown, getNextCooldownDuration } from '../services/ratelimit.js';
import { isVerified } from '../services/verify.js';
import { getDb, getUnifiedApiKey, getStaticApiKey, getPermanentApiKey } from '../db/index.js';
import { contentToString } from '../lib/content.js';
import { ProviderError, asProviderError } from '../providers/base.js';

export const proxyRouter = Router();

// Virtual "auto" model. Clients like Hermes require a non-empty `model` field
// on every request, but freellmapi's whole point is to pick the model itself.
// Requesting this id means "let the router decide" — identical to omitting
// `model` entirely.
const AUTO_MODEL_ID = 'auto';

function isAutoModel(modelId: string | undefined): boolean {
  return modelId === AUTO_MODEL_ID;
}

// Constant-time string comparison for the unified API key. Plain `===` leaks
// length and per-character timing, which a network attacker could in principle
// use to recover the key one byte at a time.
function timingSafeStringEqual(provided: string, expected: string): boolean {
  const a = Buffer.from(provided);
  const b = Buffer.from(expected);
  // Compare against a same-length buffer regardless of input length so the
  // comparison itself runs in constant time; the explicit length check at the
  // end is what actually decides equality when lengths differ.
  const compareA = a.length === b.length ? a : Buffer.alloc(b.length);
  return crypto.timingSafeEqual(compareA, b) && a.length === b.length;
}

// Sticky sessions: track which model served each "session"
// Key: hash of first user message → model_db_id
// This prevents model switching mid-conversation which causes hallucination
const stickySessionMap = new Map<string, { modelDbId: number; lastUsed: number }>();
const STICKY_TTL_MS = 30 * 60 * 1000; // 30 min session TTL

function getSessionKey(messages: ChatMessage[]): string {
  // Use the first user message as session identifier — clients like Hermes
  // re-send the full conversation each turn, so the first user message is
  // stable across turns. Hash the FULL message (not a 100-char slice) so
  // distinct conversations with identical openings don't collide.
  const firstUser = messages.find(m => m.role === 'user');
  if (!firstUser || typeof firstUser.content !== 'string') return '';
  const hash = crypto.createHash('sha1').update(firstUser.content).digest('hex');
  return `${hash}:${messages.length > 2 ? 'multi' : 'single'}`;
}

function getStickyModel(messages: ChatMessage[]): number | undefined {
  // Only apply sticky for multi-turn (has assistant messages = continuation)
  const hasAssistant = messages.some(m => m.role === 'assistant');
  if (!hasAssistant) return undefined;

  const key = getSessionKey(messages);
  if (!key) return undefined;

  const entry = stickySessionMap.get(key);
  if (!entry) return undefined;

  if (Date.now() - entry.lastUsed > STICKY_TTL_MS) {
    stickySessionMap.delete(key);
    return undefined;
  }
  return entry.modelDbId;
}

function setStickyModel(messages: ChatMessage[], modelDbId: number) {
  const key = getSessionKey(messages);
  if (!key) return;
  stickySessionMap.set(key, { modelDbId, lastUsed: Date.now() });

  // Cleanup old entries
  if (stickySessionMap.size > 500) {
    const now = Date.now();
    for (const [k, v] of stickySessionMap) {
      if (now - v.lastUsed > STICKY_TTL_MS) stickySessionMap.delete(k);
    }
  }
}

// OpenAI-compatible /models endpoint (used by Hermes for metadata).
// `verified` / `verified_at` are the observation half of the catalog: the
// model answered a probe recently (see services/verify.ts).
proxyRouter.get('/models', (_req: Request, res: Response) => {
  const db = getDb();
  const models = db.prepare('SELECT platform, model_id, display_name, context_window, verified_at FROM models WHERE enabled = 1 ORDER BY intelligence_rank').all() as any[];
  res.json({
    object: 'list',
    data: [
      {
        id: AUTO_MODEL_ID,
        object: 'model',
        created: 0,
        owned_by: 'freellmapi',
        name: 'Auto (router picks the best available model)',
        context_window: null,
      },
      ...models.map(m => ({
        id: m.model_id,
        object: 'model',
        created: 0,
        owned_by: m.platform,
        name: m.display_name,
        context_window: m.context_window,
        verified: isVerified(m.verified_at),
        verified_at: m.verified_at ?? null,
      })),
    ],
  });
});

const MAX_RETRIES = 20;

const toolCallSchema = z.object({
  id: z.string().min(1),
  type: z.literal('function'),
  function: z.object({
    name: z.string().min(1),
    arguments: z.string(),
  }),
  thought_signature: z.string().optional(),
});

// OpenAI multimodal envelope. Clients like opencode / continue.dev send
// content as an array of typed blocks even when only text is present. We
// accept the envelope on the wire and flatten to string for providers that
// don't support arrays (Cohere, Cloudflare). Non-text blocks pass z validation
// but get dropped by contentToString — vision/audio still isn't supported.
const contentBlockSchema = z.object({ type: z.string() }).passthrough();
const contentSchema = z.union([z.string(), z.array(contentBlockSchema)]);

function hasNonEmptyContent(content: unknown): boolean {
  if (typeof content === 'string') return content.length > 0;
  if (Array.isArray(content)) return content.length > 0;
  return false;
}

const systemMessageSchema = z.object({
  role: z.literal('system'),
  content: contentSchema,
  name: z.string().optional(),
});

const userMessageSchema = z.object({
  role: z.literal('user'),
  content: contentSchema,
  name: z.string().optional(),
});

const assistantMessageSchema = z.object({
  role: z.literal('assistant'),
  content: z.union([contentSchema, z.null()]).optional(),
  name: z.string().optional(),
  tool_calls: z.array(toolCallSchema).optional(),
}).refine((msg) => {
  const hasContent = hasNonEmptyContent(msg.content);
  const hasToolCalls = (msg.tool_calls?.length ?? 0) > 0;
  return hasContent || hasToolCalls;
}, {
  message: 'assistant messages must include non-empty content or tool_calls',
});

const toolMessageSchema = z.object({
  role: z.literal('tool'),
  content: contentSchema,
  tool_call_id: z.string().min(1),
  name: z.string().optional(),
});

const toolDefinitionSchema = z.object({
  type: z.literal('function'),
  function: z.object({
    name: z.string().min(1),
    description: z.string().optional(),
    parameters: z.record(z.string(), z.unknown()).optional(),
    strict: z.boolean().optional(),
  }),
});

const toolChoiceSchema = z.union([
  z.enum(['none', 'auto', 'required']),
  z.object({
    type: z.literal('function'),
    function: z.object({
      name: z.string().min(1),
    }),
  }),
]);

const chatCompletionSchema = z.object({
  messages: z.array(z.union([
    systemMessageSchema,
    userMessageSchema,
    assistantMessageSchema,
    toolMessageSchema,
  ])).min(1),
  model: z.string().optional(),
  temperature: z.number().min(0).max(2).optional(),
  max_tokens: z.number().int().positive().optional(),
  top_p: z.number().min(0).max(1).optional(),
  stream: z.boolean().optional(),
  tools: z.array(toolDefinitionSchema).optional(),
  tool_choice: toolChoiceSchema.optional(),
  parallel_tool_calls: z.boolean().optional(),
});

// Upstream statuses that are a dead end for THIS model+key but say nothing
// about the request itself, so another model in the chain may serve it:
//   401/403 — the provider API key expired or was revoked. Critical for
//             multi-provider setups where one key dies but others work.
//   402    — free-tier provider demanding billing (e.g. SambaNova "a payment
//             method is required").
//   404    — model deprecated/removed upstream (e.g. OpenRouter's "no
//             endpoints found"). setCooldown + the health checker then avoid
//             this model on subsequent requests.
//   408    — the provider timed out on this request.
//   413    — this model's payload limit is too small for the request, but
//             another provider may have a larger limit.
//   429    — rate limit / quota exhausted for this model+key right now.
// Every 5xx rotates as well (see isRetryableError).
const ROTATE_STATUSES = new Set([401, 402, 403, 404, 408, 413, 429]);

// Request parameters that only exist to carry tool calling.
const TOOL_PARAMS = new Set(['tools', 'tool_choice', 'parallel_tool_calls', 'functions', 'function_call']);
// A 400 cannot be told apart by status alone. A tools rejection is read off
// the structured `error.param` where providers set it, and otherwise off a
// message that names a tool parameter AND says the provider won't take it —
// in any of the ways providers say so (OpenAI, Google, Cohere, Anthropic,
// Cloudflare and Mistral phrasings are all in the tests).
const TOOL_PARAM_WORDS = /\b(tools?|tool_choice|tool[ _-]?(?:use|calls?|calling)|parallel_tool_calls|functions|function(?:[ _-]?calling|_call(?:ing)?|[ _]?declarations?))\b/i;
const REJECTION_WORDS = /not supported|unsupported|not enabled|disabled|does not support|doesn't support|do not support|not available|only (?:supported|available)|cannot be used|can't be used|not allowed|not permitted|not compatible|incompatible|unknown|unrecognized|unexpected|invalid|use the appropriate model/i;

// A 400 that says the request does not fit THIS model — its context window
// or its output cap is too small. Whether it fits is a property of the model,
// so another one in the chain may take it: it rotates the way a 413 does.
// Read off the structured error code where providers set one, else off a
// short list of phrasings; every other 400 still fails fast.
const TOO_LARGE_CODES = new Set(['context_length_exceeded', 'request_too_large']);
const CONTEXT_WORDS = /context[_ ]?(?:length|window|size|limit)|token count[^.;]{0,40}exceeds|(?:prompt|input|request|messages?)[^.;]{0,30}\btoo long\b|too many tokens/i;
const OUTPUT_CAP_PARAM = /max(?:imum)?[_ ]?(?:completion_|output_)?tokens/i;
const OUTPUT_CAP_LIMIT = /too (?:large|high|big)|exceed|at most|less than or equal|<=|no more than|out of range|between|(?:greater|larger|above) than (?:the )?(?:maximum|max|limit)|above (?:the )?(?:maximum|limit)/i;

/**
 * Why the upstream refused the REQUEST itself, as opposed to failing on its
 * own side. One value per failure; undefined when it was not about the request.
 */
type Refusal = 'tools_unsupported' | 'too_large' | 'tools_unknown';

/** One failed attempt, classified once. */
interface Attempt {
  failure: ProviderError;
  refusal?: Refusal;
  /** The next model in the chain should be tried for it. */
  rotates: boolean;
}

/** Raised by the Router itself: an upstream answered 200 and then sent no chunk at all. */
class EmptyStreamError extends ProviderError {}

/** `error.param` / `error.code` / `error.type` of an upstream error body, where providers set them. */
function errorField(err: ProviderError, field: 'param' | 'code' | 'type'): string | undefined {
  const value = (err.body as { error?: Record<string, unknown> } | undefined)?.error?.[field];
  return typeof value === 'string' ? value : undefined;
}

function isRequestRefusal(err: ProviderError): boolean {
  return err.status === 400 || err.status === 422;
}

/** The request carried tools and this 400 is about them (whatever it says). */
function isAboutTools(err: ProviderError, toolsSent: boolean): boolean {
  if (!toolsSent || !isRequestRefusal(err)) return false;
  return TOOL_PARAMS.has(errorField(err, 'param') ?? '') || TOOL_PARAM_WORDS.test(err.message);
}

/** True when a 400/422 happened because the model does not take the `tools` the request carried. */
function isToolsRejected(err: ProviderError, toolsSent: boolean): boolean {
  if (!isAboutTools(err, toolsSent)) return false;
  return TOOL_PARAMS.has(errorField(err, 'param') ?? '') || REJECTION_WORDS.test(err.message);
}

/** True when a 400/422 happened because the request is too big for this model. */
function isTooLarge(err: ProviderError): boolean {
  if (!isRequestRefusal(err)) return false;
  if (TOO_LARGE_CODES.has(errorField(err, 'code') ?? '') || TOO_LARGE_CODES.has(errorField(err, 'type') ?? '')) return true;
  return CONTEXT_WORDS.test(err.message) || (OUTPUT_CAP_PARAM.test(err.message) && OUTPUT_CAP_LIMIT.test(err.message));
}

/**
 * What a failed attempt was — or undefined when it was not a provider failure
 * the Router can reason about. This is the only place a failure's shape is
 * read: failover, the error body and exhaustion all branch on the result.
 */
function classifyFailure(err: unknown, context?: { tools?: unknown[] }): Attempt | undefined {
  const failure = asProviderError(err);
  if (!failure) return undefined;
  const toolsSent = (context?.tools?.length ?? 0) > 0;
  const refusal: Refusal | undefined = isToolsRejected(failure, toolsSent)
    ? 'tools_unsupported'
    : isTooLarge(failure)
      ? 'too_large'
      : isAboutTools(failure, toolsSent)
        ? 'tools_unknown'
        : undefined;
  // Timeout / network / protocol failures never produced a response to judge
  // the request by — the next provider may simply answer.
  const rotates = refusal !== 'tools_unknown'
    && (refusal !== undefined
      || failure.status === undefined
      || failure.status >= 500
      || ROTATE_STATUSES.has(failure.status));
  return { failure, refusal, rotates };
}

/**
 * Whether the next model in the chain should be tried for this failure.
 * Decided from the upstream status code (or the transport kind when no
 * response arrived) — an error that carries neither is not retried.
 */
export function isRetryableError(err: unknown, context?: { tools?: unknown[] }): boolean {
  return classifyFailure(err, context)?.rotates ?? false;
}

/** `upstream_status` for an error body: present only when a response was received. */
function upstreamStatus(failure: ProviderError | undefined): { upstream_status?: number } {
  return failure?.status !== undefined ? { upstream_status: failure.status } : {};
}

// Public endpoint: returns the permanent API key for device authentication.
// Devices call this once to get their key and store it forever.
proxyRouter.get('/device-key', (_req: Request, res: Response) => {
  res.json({ apiKey: getPermanentApiKey(), permanent: true });
});

proxyRouter.post('/chat/completions', async (req: Request, res: Response) => {
  const start = Date.now();

  // Authenticate with the unified API key or static key for every proxy request.
  const token = req.headers.authorization?.replace(/^Bearer\s+/i, '');
  const staticKey = getStaticApiKey();
  const validStatic = staticKey ? timingSafeStringEqual(token || '', staticKey) : false;
  const validUnified = token ? timingSafeStringEqual(token, getUnifiedApiKey()) : false;
  if (!token || (!validStatic && !validUnified)) {
    res.status(401).json({
      error: { message: 'Invalid API key', type: 'authentication_error' },
    });
    return;
  }

  // Validate request
  const parsed = chatCompletionSchema.safeParse(req.body);
  if (!parsed.success) {
    res.status(400).json({
      error: {
        message: `Invalid request: ${parsed.error.errors.map(e => e.message).join(', ')}`,
        type: 'invalid_request_error',
      },
    });
    return;
  }

  const { model: requestedModel, temperature, max_tokens, top_p, stream, tools, tool_choice, parallel_tool_calls } = parsed.data;
  const messages: ChatMessage[] = parsed.data.messages.map((m): ChatMessage => {
    if (m.role === 'assistant') {
      return {
        role: 'assistant',
        content: m.content ?? null,
        ...(m.name ? { name: m.name } : {}),
        ...(m.tool_calls ? { tool_calls: m.tool_calls.map(tc => ({
          id: tc.id,
          type: tc.type,
          function: tc.function,
          thought_signature: tc.thought_signature,
        })) } : {}),
      };
    }

    if (m.role === 'tool') {
      return {
        role: 'tool',
        content: m.content,
        tool_call_id: m.tool_call_id,
        ...(m.name ? { name: m.name } : {}),
      };
    }

    return {
      role: m.role,
      content: m.content,
      ...(m.name ? { name: m.name } : {}),
    };
  });

  // Token estimation is intentionally a heuristic (~4 chars per token). Used
  // for routing decisions (skip a model whose budget is too small) and for
  // streaming bookkeeping where the provider doesn't echo a final usage count.
  // Non-streaming requests reconcile against the provider's real `usage` block
  // (see line ~340). Streaming will drift from real consumption — accepted
  // tradeoff because per-request usage isn't always returned mid-stream.
  const estimatedInputTokens = messages.reduce((sum, m) => {
    const text = contentToString(m.content);
    return sum + Math.ceil(text.length / 4);
  }, 0);
  const estimatedTotal = estimatedInputTokens + (max_tokens ?? 1000);

  // Explicit `model` field pins routing. If the catalog has no enabled row
  // matching the requested id, return 400 — silently auto-routing to a
  // different model would be surprising to OpenAI-compatible clients.
  // Sticky-session is the fallback when no `model` field was sent at all.
  let preferredModel: number | undefined;
  if (isAutoModel(requestedModel)) {
    // Explicit "auto" → behave exactly like an omitted model field.
    preferredModel = getStickyModel(messages);
  } else if (requestedModel) {
    const db = getDb();
    const enabled = db.prepare('SELECT id FROM models WHERE model_id = ? AND enabled = 1').get(requestedModel) as { id: number } | undefined;
    if (enabled) {
      preferredModel = enabled.id;
    } else {
      const disabled = db.prepare('SELECT id FROM models WHERE model_id = ?').get(requestedModel) as { id: number } | undefined;
      const reason = disabled ? 'is disabled' : 'is not in the catalog';
      res.status(400).json({
        error: {
          message: `Model '${requestedModel}' ${reason}. Use 'auto' (or omit the 'model' field) to auto-route, or call /v1/models for the available list.`,
          type: 'invalid_request_error',
          code: 'model_not_found',
        },
      });
      return;
    }
  } else {
    preferredModel = getStickyModel(messages);
  }

  // Failover loop: on a retryable failure, skip that model+key and try the
  // next one. Nothing has been sent to the client yet (stream headers are set
  // at the first chunk), so the next model can still take over.
  const skipKeys = new Set<string>();
  const failures: Attempt[] = [];

  for (let attempt = 0; attempt < MAX_RETRIES; attempt++) {
    let route: RouteResult;
    try {
      route = routeRequest(estimatedTotal, skipKeys.size > 0 ? skipKeys : undefined, preferredModel);
    } catch (err: any) {
      // No more models available
      if (failures.length > 0) {
        sendExhausted(res, failures);
      } else {
        res.status(err.status ?? 503).json({
          error: { message: err.message, type: 'routing_error' },
        });
      }
      return;
    }

    recordRequest(route.platform, route.modelId, route.keyId);

    try {
      if (stream) {
        let totalOutputTokens = 0;
        // Set at the first chunk: until then nothing has been sent, so a
        // failure can still hand the request to the next model.
        let streamStarted = false;
        try {
          const gen = route.provider.streamChatCompletion(
            route.apiKey, messages, route.modelId,
            { temperature, max_tokens, top_p, tools, tool_choice, parallel_tool_calls },
          );

          for await (const chunk of gen) {
            const frameError = upstreamFrameError(chunk);
            if (frameError) throw frameError;
            if (!streamStarted) {
              res.setHeader('Content-Type', 'text/event-stream');
              res.setHeader('Cache-Control', 'no-cache');
              res.setHeader('Connection', 'keep-alive');
              res.setHeader('X-Routed-Via', `${route.platform}/${route.modelId}`);
              if (attempt > 0) res.setHeader('X-Fallback-Attempts', String(attempt));
              streamStarted = true;
            }
            const text = chunk.choices[0]?.delta?.content ?? '';
            totalOutputTokens += Math.ceil(text.length / 4);
            res.write(`data: ${JSON.stringify(chunk)}\n\n`);
          }

          if (!streamStarted) {
            // A 200 that carried no chunk at all is not an answer. Counting it
            // as success handed the client an empty completion and made this
            // the conversation's sticky model — so it is a failure instead.
            throw new EmptyStreamError(`${route.displayName} returned an empty stream for ${route.modelId}`, { kind: 'protocol' });
          }
          res.write('data: [DONE]\n\n');
          res.end();

          recordTokens(route.platform, route.modelId, route.keyId, estimatedInputTokens + totalOutputTokens);
          recordSuccess(route.modelDbId);
          setStickyModel(messages, route.modelDbId);
          logRequest(route.platform, route.modelId, route.keyId, 'success', estimatedInputTokens, totalOutputTokens, Date.now() - start, null);
          return;
        } catch (streamErr: any) {
          if (streamStarted) {
            // Partial-stream failure: tokens already left this model, so the
            // next one cannot take over. End with ONE explicit terminal error
            // frame — and no `[DONE]` after it, which clients read as
            // "complete". The full upstream message goes to the log only.
            console.error(`[Proxy] Mid-stream error from ${route.displayName}:`, streamErr.message);
            const payload = {
              error: {
                message: `Provider error (${route.displayName}): stream interrupted`,
                type: 'stream_error',
                ...upstreamStatus(asProviderError(streamErr)),
              },
            };
            try { res.write(`data: ${JSON.stringify(payload)}\n\n`); } catch { /* socket gone */ }
            try { res.end(); } catch { /* socket gone */ }
            logRequest(route.platform, route.modelId, route.keyId, 'error', estimatedInputTokens, totalOutputTokens, Date.now() - start, streamErr.message);
            return;
          }
          // Nothing was sent yet — bubble to the failover / fail-fast handler.
          throw streamErr;
        }
      } else {
        const result = await route.provider.chatCompletion(
          route.apiKey, messages, route.modelId,
          { temperature, max_tokens, top_p, tools, tool_choice, parallel_tool_calls },
        );

        const totalTokens = result.usage?.total_tokens ?? 0;
        recordTokens(route.platform, route.modelId, route.keyId, totalTokens);
        recordSuccess(route.modelDbId);
        setStickyModel(messages, route.modelDbId);

        res.setHeader('X-Routed-Via', `${route.platform}/${route.modelId}`);
        if (attempt > 0) res.setHeader('X-Fallback-Attempts', String(attempt));
        res.json(result);

        logRequest(
          route.platform, route.modelId, route.keyId, 'success',
          result.usage?.prompt_tokens ?? 0,
          result.usage?.completion_tokens ?? 0,
          Date.now() - start, null,
        );
        return;
      }
    } catch (err: any) {
      const latency = Date.now() - start;
      logRequest(route.platform, route.modelId, route.keyId, 'error', estimatedInputTokens, 0, latency, err.message);

      const failed = classifyFailure(err, { tools });
      if (failed?.rotates) {
        // Put this model+key on cooldown and try the next one
        const skipId = `${route.platform}:${route.modelId}:${route.keyId}`;
        skipKeys.add(skipId);
        setCooldown(
          route.platform,
          route.modelId,
          route.keyId,
          getNextCooldownDuration(route.platform, route.modelId, route.keyId),
        );
        recordRateLimitHit(route.modelDbId);
        failures.push(failed);
        console.log(`[Proxy] ${err.message.slice(0, 60)} from ${route.displayName}, falling back (attempt ${attempt + 1}/${MAX_RETRIES})`);
        continue;
      }

      // Not retryable (a 400 that is not about the model, or an error that
      // carries no upstream status): fail fast. The upstream status travels
      // next to the message so a client can branch on the code, not the text.
      const toolsUnknown = failed?.refusal === 'tools_unknown';
      if (toolsUnknown) {
        // The 400 is about the tools but says nothing the Router recognises
        // as "this model cannot take tools". Rotating would sideline every
        // model over a request none of them would accept (a tool schema they
        // all reject, say) — so say what was seen instead; if it turns out to
        // be a rejection, its phrasing belongs in REJECTION_WORDS.
        console.warn(`[Proxy] tools_check_unknown from ${route.displayName}: ${err.message}`);
      }
      res.status(502).json({
        error: {
          message: `Provider error (${route.displayName}): ${err.message}`,
          type: 'provider_error',
          ...(toolsUnknown ? { code: 'tools_check_unknown' } : {}),
          ...upstreamStatus(failed?.failure),
        },
      });
      return;
    }
  }

  sendExhausted(res, failures);
});

/** What a client is told once every model that could be tried has failed. */
interface Exhausted {
  status: number;
  type: string;
  code: string;
  /** What happened, for the message. */
  summary: string;
}

/**
 * Every model that could be tried failed. The answer describes the LAST
 * failure — that is where the chain ended, and an earlier one may have been
 * something else — with two exceptions: "no model supports tools" / "no
 * model fits this request" are conclusions about the request itself and take
 * every model's agreement.
 */
function exhaustedOutcome(failures: Attempt[]): Exhausted {
  const last = failures[failures.length - 1]!.failure;
  if (failures.every(f => f.refusal === 'tools_unsupported')) {
    return { status: 400, type: 'invalid_request_error', code: 'tools_unsupported', summary: `No enabled model supports tool calling (${failures.length} tried)` };
  }
  if (failures.every(f => f.refusal === 'too_large')) {
    return { status: 413, type: 'request_too_large', code: 'context_length_exceeded', summary: `No enabled model can fit this request (${failures.length} tried)` };
  }
  const head = `No model could serve this request (${failures.length} tried); the last one`;
  if (last instanceof EmptyStreamError) return { status: 502, type: 'empty_stream', code: 'empty_stream', summary: `${head} returned an empty stream` };
  if (last.kind === 'protocol') return { status: 502, type: 'upstream_error', code: 'malformed_response', summary: `${head} answered with a body that could not be read` };
  if (last.kind === 'network') return { status: 503, type: 'upstream_unreachable', code: 'upstream_unreachable', summary: `${head} could not be reached` };
  if (last.kind === 'timeout' || last.status === 408) return { status: 504, type: 'upstream_timeout', code: 'upstream_timeout', summary: `${head} timed out` };
  switch (last.status) {
    case 401:
    case 403: return { status: 502, type: 'upstream_auth_error', code: 'upstream_auth_error', summary: `${head} rejected its API key` };
    case 402: return { status: 502, type: 'upstream_payment_required', code: 'upstream_payment_required', summary: `${head} asked for payment` };
    case 404: return { status: 404, type: 'model_not_found', code: 'model_not_found', summary: `${head} is gone upstream` };
    case 413: return { status: 413, type: 'request_too_large', code: 'request_too_large', summary: `${head} refused the request size` };
    case 429: return { status: 429, type: 'rate_limit_error', code: 'rate_limit_exceeded', summary: `${head} is rate-limited` };
  }
  if (last.status !== undefined && last.status >= 500) {
    return { status: 502, type: 'upstream_error', code: 'upstream_error', summary: `${head} failed with a server error` };
  }
  return { status: 502, type: 'provider_error', code: 'provider_error', summary: `${head} refused the request` };
}

/**
 * Tell the client what actually happened when the chain ran out of models:
 * the status and type follow the failure, and `upstream_status` is always
 * there (null when no upstream response was ever received).
 */
function sendExhausted(res: Response, failures: Attempt[]): void {
  const last = failures[failures.length - 1]!.failure;
  const outcome = exhaustedOutcome(failures);
  res.status(outcome.status).json({
    error: {
      message: `${outcome.summary}. Last error: ${last.message}`,
      type: outcome.type,
      code: outcome.code,
      upstream_status: last.status ?? null,
    },
  });
}

/**
 * Some providers answer 200 and then report the failure as a `data:` frame
 * holding an error object instead of a chunk. That is a failure like any
 * other, classified by the status code it carries when there is one.
 */
function upstreamFrameError(chunk: unknown): ProviderError | undefined {
  const error = (chunk as { error?: { message?: unknown; code?: unknown } } | null)?.error;
  if (!error || typeof error !== 'object') return undefined;
  const message = typeof error.message === 'string' ? error.message : 'upstream reported an error in the stream';
  const status = typeof error.code === 'number' && error.code >= 400 && error.code < 600 ? error.code : undefined;
  return new ProviderError(message, {
    kind: status === undefined ? 'protocol' : 'http',
    status,
    body: chunk,
  });
}

function logRequest(
  platform: string,
  modelId: string,
  keyId: number,
  status: string,
  inputTokens: number,
  outputTokens: number,
  latencyMs: number,
  error: string | null,
) {
  try {
    const db = getDb();
    db.prepare(`
      INSERT INTO requests (platform, model_id, key_id, status, input_tokens, output_tokens, latency_ms, error)
      VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    `).run(platform, modelId, keyId, status, inputTokens, outputTokens, latencyMs, error);
  } catch (e) {
    console.error('Failed to log request:', e);
  }
}
