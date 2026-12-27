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
// A 400 cannot be told apart by status alone, so a tools rejection is read
// off the structured `error.param` where providers set it, and otherwise off
// a message that names a tool parameter AND says the provider won't take it.
const TOOL_PARAM_WORDS = /\b(tools?|tool_choice|parallel_tool_calls|function_call(?:ing)?|function[ _]declarations?)\b/i;
const REJECTION_WORDS = /not supported|unsupported|not enabled|does not support|doesn't support|not available|unknown|unrecognized|unexpected|not allowed|not permitted|invalid/i;

/** True when a 400/422 happened because the model does not take the `tools` the request carried. */
export function isToolsRejected(err: ProviderError, toolsSent: boolean): boolean {
  if (!toolsSent || (err.status !== 400 && err.status !== 422)) return false;
  const param = (err.body as { error?: { param?: unknown } } | undefined)?.error?.param;
  if (typeof param === 'string' && TOOL_PARAMS.has(param)) return true;
  return TOOL_PARAM_WORDS.test(err.message) && REJECTION_WORDS.test(err.message);
}

/**
 * Whether the next model in the chain should be tried for this failure.
 * Decided from the upstream status code (or the transport kind when no
 * response arrived) — an error that carries neither is not retried.
 */
export function isRetryableError(err: unknown, context?: { tools?: unknown[] }): boolean {
  const failure = asProviderError(err);
  if (!failure) return false;
  // Timeout / network / protocol failures never produced a response to
  // judge the request by — the next provider may simply answer.
  if (failure.status === undefined) return true;
  if (failure.status >= 500 || ROTATE_STATUSES.has(failure.status)) return true;
  return isToolsRejected(failure, (context?.tools?.length ?? 0) > 0);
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
  const failures: ProviderError[] = [];

  for (let attempt = 0; attempt < MAX_RETRIES; attempt++) {
    let route: RouteResult;
    try {
      route = routeRequest(estimatedTotal, skipKeys.size > 0 ? skipKeys : undefined, preferredModel);
    } catch (err: any) {
      // No more models available
      if (failures.length > 0) {
        sendExhausted(res, failures, `All models rate-limited. Last error: ${failures[failures.length - 1]!.message}`);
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
        let streamStarted = false;
        try {
          const gen = route.provider.streamChatCompletion(
            route.apiKey, messages, route.modelId,
            { temperature, max_tokens, top_p, tools, tool_choice, parallel_tool_calls },
          );

          let chunks = 0;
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
            chunks++;
            const text = chunk.choices[0]?.delta?.content ?? '';
            totalOutputTokens += Math.ceil(text.length / 4);
            res.write(`data: ${JSON.stringify(chunk)}\n\n`);
          }

          if (chunks === 0) {
            // A 200 that carried no chunk at all is not an answer. Counting it
            // as success handed the client an empty completion and made this
            // the conversation's sticky model — so it is a failure instead.
            throw new ProviderError(`${route.displayName} returned an empty stream for ${route.modelId}`, { kind: 'protocol' });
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
            const failure = asProviderError(streamErr);
            const payload = {
              error: {
                message: `Provider error (${route.displayName}): stream interrupted`,
                type: 'stream_error',
                ...(failure?.status !== undefined ? { upstream_status: failure.status } : {}),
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

      if (isRetryableError(err, { tools })) {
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
        failures.push(asProviderError(err)!); // isRetryableError accepted it, so it is one
        console.log(`[Proxy] ${err.message.slice(0, 60)} from ${route.displayName}, falling back (attempt ${attempt + 1}/${MAX_RETRIES})`);
        continue;
      }

      // Not retryable (a 400 that is not a tools rejection, or an error that
      // carries no upstream status): fail fast. The upstream status travels
      // next to the message so a client can branch on the code, not the text.
      const failure = asProviderError(err);
      res.status(502).json({
        error: {
          message: `Provider error (${route.displayName}): ${err.message}`,
          type: 'provider_error',
          ...(failure?.status !== undefined ? { upstream_status: failure.status } : {}),
        },
      });
      return;
    }
  }

  const last = failures[failures.length - 1];
  sendExhausted(res, failures, `All models rate-limited after ${MAX_RETRIES} attempts. Last: ${last?.message}`);
});

/**
 * Every model that could be tried refused this request's tools: that is a
 * property of the request, not a rate limit, so the client gets a code it can
 * act on (retry without tools) instead of a misleading 429.
 */
function sendExhausted(res: Response, failures: ProviderError[], rateLimitMessage: string): void {
  if (failures.length > 0 && failures.every(f => isToolsRejected(f, true))) {
    const last = failures[failures.length - 1]!;
    res.status(400).json({
      error: {
        message: `No enabled model supports tool calling (tried ${failures.length}). Last error: ${last.message}`,
        type: 'invalid_request_error',
        code: 'tools_unsupported',
        upstream_status: last.status ?? 400,
      },
    });
    return;
  }
  res.status(429).json({ error: { message: rateLimitMessage, type: 'rate_limit_error' } });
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
