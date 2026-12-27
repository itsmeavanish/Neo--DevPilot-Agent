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
 *   - runs start shortly after boot and then one interval after the previous
 *     run finished.
 * With the defaults that is at most 12 probe requests a day on a long-lived
 * instance. On an ephemeral deployment (fresh DB at every wake-up) it bounds
 * the cost of a wake-up to one batch of the top routing candidates.
 * `MODEL_VERIFY_ENABLED=false` switches the schedule off entirely.
 */
import { getDb } from '../db/index.js';
import { routeRequest } from './router.js';
import { recordRequest } from './ratelimit.js';

const HOUR_MS = 60 * 60 * 1000;
const DEFAULT_INTERVAL_HOURS = 24;
const DEFAULT_TTL_HOURS = 48;
const DEFAULT_BATCH = 12;
const DEFAULT_GAP_MS = 1500;
// Floors for the two hour settings. An interval of a fraction of an hour has
// the Router probing every provider every few seconds for as long as it
// lives; a TTL that small un-verifies every model between two runs.
const MIN_INTERVAL_HOURS = 1;
const MIN_TTL_HOURS = 1;
// The server must be answering requests before probes compete for its event
// loop and for the providers' per-minute limits.
const FIRST_RUN_DELAY_MS = 15_000;

const PROBE_MESSAGES = [{ role: 'user' as const, content: 'hi' }];
const PROBE_OPTIONS = { max_tokens: 5 };
// "hi" plus a few tokens: the smallest request the router's limits let through.
const PROBE_ESTIMATED_TOKENS = 1;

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
}

/** A non-negative number from the environment, or `fallback` when unset or malformed. */
function envNumber(name: string, fallback: number): number {
  const raw = process.env[name];
  const parsed = raw === undefined || raw === '' ? NaN : Number(raw);
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : fallback;
}

const warned = new Set<string>();
function warnOnce(message: string): void {
  if (warned.has(message)) return;
  warned.add(message);
  console.warn(`[Verify] ${message}`);
}

/**
 * An hours setting. Unset, it is the default. Set to something that is not a
 * positive number, it is the default too — and said so, since that is a
 * misconfiguration. Set below `floorHours`, it is raised to the floor, for
 * the same reason. Each correction is warned about once, so it is visible at
 * startup without flooding the log on every read.
 */
function hoursSetting(name: string, fallbackHours: number, floorHours: number): number {
  const raw = process.env[name];
  if (raw === undefined || raw === '') return fallbackHours;
  const hours = Number(raw);
  if (!Number.isFinite(hours) || hours <= 0) {
    warnOnce(`${name}=${raw} is not a positive number of hours; using the default (${fallbackHours}h).`);
    return fallbackHours;
  }
  if (hours < floorHours) {
    warnOnce(`${name}=${raw} is below the ${floorHours}h minimum; using ${floorHours}h.`);
    return floorHours;
  }
  return hours;
}

function probeIntervalMs(): number {
  return hoursSetting('MODEL_VERIFY_INTERVAL_HOURS', DEFAULT_INTERVAL_HOURS, MIN_INTERVAL_HOURS) * HOUR_MS;
}

function batchSize(): number {
  return Math.floor(envNumber('MODEL_VERIFY_BATCH', DEFAULT_BATCH));
}

/** A model counts as verified only while its last passing probe is this recent (ms). */
function verifiedTtlMs(): number {
  return hoursSetting('MODEL_VERIFY_TTL_HOURS', DEFAULT_TTL_HOURS, MIN_TTL_HOURS) * HOUR_MS;
}

/** False only when MODEL_VERIFY_ENABLED says off (0 / false / off / no). */
function verifyEnabled(): boolean {
  const raw = (process.env.MODEL_VERIFY_ENABLED ?? '').trim().toLowerCase();
  return raw !== '0' && raw !== 'false' && raw !== 'off' && raw !== 'no';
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
  const limit = options.limit ?? batchSize();
  const intervalMs = probeIntervalMs();
  const gapMs = options.gapMs ?? DEFAULT_GAP_MS;
  const now = Date.now();

  // Due = probed one interval ago or earlier (inclusive: the last model of a
  // run is probed at the very instant the run ends, and the next run starts
  // exactly one interval after that).
  const due = db.prepare(`
    SELECT m.id, m.platform, m.model_id
      FROM models m
      LEFT JOIN fallback_config fc ON fc.model_db_id = m.id
     WHERE m.enabled = 1
       AND EXISTS (SELECT 1 FROM api_keys k WHERE k.platform = m.platform AND k.enabled = 1)
       AND (:force = 1 OR m.probed_at IS NULL OR m.probed_at <= :cutoff)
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
    route = routeRequest(PROBE_ESTIMATED_TOKENS, undefined, model.id);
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

// One run at a time, each scheduled one interval after the previous run
// FINISHED. A fixed ticker measured from boot would tick a few seconds before
// the first run's models become due (the first run starts 15s after boot), so
// it would find nothing to do every other tick.
let timer: ReturnType<typeof setTimeout> | null = null;
let running = false;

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

function schedule(delayMs: number): void {
  timer = setTimeout(async () => {
    await runScheduled();
    if (running) schedule(probeIntervalMs());
  }, delayMs);
  // Never keep the process alive just for a probe.
  timer.unref();
}

/**
 * Probe models shortly after start, then one interval after each run.
 * Idempotent. Reads every schedule setting here, so any correction of one is
 * reported once, at startup. Does nothing while MODEL_VERIFY_ENABLED is off
 * (the manual probe script still works).
 */
export function startModelVerifier(): void {
  if (running) return;
  if (!verifyEnabled()) {
    console.log('[Verify] model verification is off (MODEL_VERIFY_ENABLED); the manual probe script still works');
    return;
  }
  running = true;
  schedule(FIRST_RUN_DELAY_MS);
  console.log(
    `[Verify] model verification: first run in ${FIRST_RUN_DELAY_MS / 1000}s, then one interval `
    + `(${probeIntervalMs() / HOUR_MS}h) after each run, ${batchSize() || 'all due'} models per run, `
    + `a pass counts for ${verifiedTtlMs() / HOUR_MS}h`,
  );
}

export function stopModelVerifier(): void {
  running = false;
  if (timer) clearTimeout(timer);
  timer = null;
}
