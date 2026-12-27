/**
 * Model verification — the "verified" half of the Model catalog.
 *
 * `enabled` is an operator decision (catalog migrations). `verified` is an
 * observation: the model answered a probe recently. Free-tier models come and
 * go weekly, so a model only counts as verified while its last PASSING probe
 * is inside the recency window; a failed probe clears it at once.
 *
 * Every probe is a real request against the provider's quota, so the schedule
 * is bounded and configurable (see `.env.example`, `MODEL_VERIFY_*`):
 *   - a model is due `MODEL_VERIFY_INTERVAL_HOURS` after its last probe;
 *   - a run probes at most `MODEL_VERIFY_BATCH` due models (0 = all of them),
 *     never-probed first, then least recently probed, in routing order;
 *   - runs start shortly after boot and then on the interval.
 * On an ephemeral deployment (fresh DB at every wake-up) that bounds the cost
 * of a wake-up to one batch of the top routing candidates.
 */
import { getDb } from '../db/index.js';
import { routeRequest } from './router.js';
import { recordRequest } from './ratelimit.js';

const HOUR_MS = 60 * 60 * 1000;
const DEFAULT_INTERVAL_HOURS = 24;
const DEFAULT_TTL_HOURS = 48;
const DEFAULT_BATCH = 12;
const DEFAULT_GAP_MS = 1500;
// The server must be answering requests before probes compete for its event
// loop and for the providers' per-minute limits.
const FIRST_RUN_DELAY_MS = 15_000;

const PROBE_MESSAGES = [{ role: 'user' as const, content: 'hi' }];
const PROBE_OPTIONS = { max_tokens: 5 };

export interface ProbeOutcome {
  modelDbId: number;
  platform: string;
  modelId: string;
  ok: boolean;
  latencyMs: number;
  error?: string;
}

export interface VerifyOptions {
  /** Most models to probe in this run (default MODEL_VERIFY_BATCH; 0 = every due model). */
  limit?: number;
  /** Probe models even when their last probe is inside the interval (the manual script). */
  force?: boolean;
  /** Pause between probes, to stay under per-minute limits. */
  gapMs?: number;
  /** Recency window for `isVerified` (default MODEL_VERIFY_TTL_HOURS). */
  ttlHours?: number;
}

function envHours(name: string, fallback: number): number {
  const raw = process.env[name];
  const parsed = raw === undefined || raw === '' ? NaN : Number(raw);
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : fallback;
}

function envBatch(): number {
  const raw = process.env.MODEL_VERIFY_BATCH;
  const parsed = raw === undefined || raw === '' ? NaN : Number(raw);
  return Number.isInteger(parsed) && parsed >= 0 ? parsed : DEFAULT_BATCH;
}

/** A model counts as verified only while its last passing probe is this recent (ms). */
export function verifiedTtlMs(): number {
  return envHours('MODEL_VERIFY_TTL_HOURS', DEFAULT_TTL_HOURS) * HOUR_MS;
}

/** True when `verifiedAt` (ISO) is set and inside the recency window. */
export function isVerified(verifiedAt: string | null | undefined, now: number = Date.now()): boolean {
  if (!verifiedAt) return false;
  const at = Date.parse(verifiedAt);
  return Number.isFinite(at) && now - at < verifiedTtlMs();
}

interface DueModel {
  id: number;
  platform: string;
  model_id: string;
}

/**
 * Probe due models and record each outcome on the model.
 *
 * A model is probed through the Router's own routing (so a model that is on
 * cooldown or out of quota right now is simply left for the next run rather
 * than recorded as broken).
 */
export async function verifyModels(options: VerifyOptions = {}): Promise<ProbeOutcome[]> {
  const db = getDb();
  const limit = options.limit ?? envBatch();
  const intervalMs = envHours('MODEL_VERIFY_INTERVAL_HOURS', DEFAULT_INTERVAL_HOURS) * HOUR_MS;
  const gapMs = options.gapMs ?? DEFAULT_GAP_MS;
  const now = Date.now();

  const due = db.prepare(`
    SELECT m.id, m.platform, m.model_id
      FROM models m
      LEFT JOIN fallback_config fc ON fc.model_db_id = m.id
     WHERE m.enabled = 1
       AND EXISTS (SELECT 1 FROM api_keys k WHERE k.platform = m.platform AND k.enabled = 1)
       AND (:force = 1 OR m.probed_at IS NULL OR m.probed_at < :cutoff)
     ORDER BY (m.probed_at IS NULL) DESC, m.probed_at ASC, COALESCE(fc.priority, m.intelligence_rank) ASC, m.id ASC
  `).all({ force: options.force ? 1 : 0, cutoff: new Date(now - intervalMs).toISOString() }) as DueModel[];

  // The batch bounds probes actually made: a due model that cannot be routed
  // right now must not spend the slot of one that can.
  const outcomes: ProbeOutcome[] = [];
  for (const model of due) {
    if (limit > 0 && outcomes.length >= limit) break;
    if (outcomes.length > 0 && gapMs > 0) await sleep(gapMs);
    const outcome = await probe(model);
    if (outcome) outcomes.push(outcome);
  }
  return outcomes;
}

/** One probe; undefined when the model cannot be routed right now. */
async function probe(model: DueModel): Promise<ProbeOutcome | undefined> {
  let route: ReturnType<typeof routeRequest>;
  try {
    route = routeRequest(1, undefined, model.id);
  } catch {
    return undefined; // nothing routable at all right now
  }
  if (route.modelDbId !== model.id) return undefined; // this model is on cooldown / out of quota

  // A probe is a real request as far as the provider is concerned — count it
  // against the Router's own rate-limit windows too.
  recordRequest(route.platform, route.modelId, route.keyId);

  const started = Date.now();
  const outcome: ProbeOutcome = { modelDbId: model.id, platform: model.platform, modelId: model.model_id, ok: true, latencyMs: 0 };
  try {
    await route.provider.chatCompletion(route.apiKey, PROBE_MESSAGES, route.modelId, PROBE_OPTIONS);
  } catch (err) {
    outcome.ok = false;
    outcome.error = err instanceof Error ? err.message : String(err);
  }
  outcome.latencyMs = Date.now() - started;

  const stamp = new Date().toISOString();
  const db = getDb();
  if (outcome.ok) {
    db.prepare('UPDATE models SET verified_at = ?, probed_at = ? WHERE id = ?').run(stamp, stamp, model.id);
  } else {
    // It just failed: stop showing it as verified instead of waiting for the
    // last pass to go stale.
    db.prepare('UPDATE models SET verified_at = NULL, probed_at = ? WHERE id = ?').run(stamp, model.id);
  }
  return outcome;
}

function sleep(ms: number): Promise<void> {
  return new Promise(resolve => setTimeout(resolve, ms));
}

// ── Schedule ───────────────────────────────────────────────────────────────

let interval: ReturnType<typeof setInterval> | null = null;
let firstRun: ReturnType<typeof setTimeout> | null = null;

async function runScheduled(): Promise<void> {
  try {
    const outcomes = await verifyModels();
    if (outcomes.length > 0) {
      const ok = outcomes.filter(o => o.ok).length;
      console.log(`[Verify] probed ${outcomes.length} models: ${ok} verified, ${outcomes.length - ok} failed`);
      for (const failure of outcomes.filter(o => !o.ok)) {
        console.log(`[Verify]   x ${failure.platform}/${failure.modelId}: ${failure.error}`);
      }
    }
  } catch (err) {
    console.error('[Verify] run failed:', err);
  }
}

/** Probe models shortly after start and then on the interval. Idempotent. */
export function startModelVerifier(): void {
  if (interval) return;
  const intervalMs = envHours('MODEL_VERIFY_INTERVAL_HOURS', DEFAULT_INTERVAL_HOURS) * HOUR_MS;
  firstRun = setTimeout(() => { void runScheduled(); }, FIRST_RUN_DELAY_MS);
  interval = setInterval(() => { void runScheduled(); }, intervalMs);
  // Never keep the process alive just for a probe.
  firstRun.unref();
  interval.unref();
  console.log(
    `[Verify] model verification: first run in ${FIRST_RUN_DELAY_MS / 1000}s, then every ${intervalMs / HOUR_MS}h, `
    + `${envBatch() || 'all due'} models per run`,
  );
}

export function stopModelVerifier(): void {
  if (firstRun) clearTimeout(firstRun);
  if (interval) clearInterval(interval);
  firstRun = null;
  interval = null;
}
