/**
 * Probe every enabled model with a minimal request and record which ones
 * still answer — the "verified" half of the Model catalog.
 *
 * This is the same probe the server runs on a schedule (services/verify.ts);
 * the script simply runs it over the whole catalog, on demand, and prints
 * every result. Each probe is a real request against the provider's quota.
 *
 * Usage: npx tsx src/scripts/test-all-models.ts
 */
import { initDb, getDb } from '../db/index.js';
import { verifyModels, type ProbeOutcome } from '../services/verify.js';

initDb();
const results: ProbeOutcome[] = await verifyModels({ limit: 0, force: true });

// Probes go through the router, so a model that is on cooldown or out of
// quota right now is not probed. Say so instead of leaving it unmentioned.
const probed = new Set(results.map(r => r.modelDbId));
const skipped = (getDb().prepare(`
  SELECT m.id, m.platform, m.model_id FROM models m
   WHERE m.enabled = 1
     AND EXISTS (SELECT 1 FROM api_keys k WHERE k.platform = m.platform AND k.enabled = 1)
   ORDER BY m.platform, m.model_id
`).all() as Array<{ id: number; platform: string; model_id: string }>).filter(m => !probed.has(m.id));

console.log('\n=== Results ===\n');
const pad = (s: string, n: number) => s.length > n ? s.slice(0, n - 1) + '…' : s.padEnd(n);
for (const r of results) {
  const outcome = r.ok ? `${r.latencyMs}ms` : (r.error ?? 'failed').slice(0, 80);
  console.log(`${r.ok ? '✓' : '✗'} ${pad(r.platform, 12)} ${pad(r.modelId, 52)} ${outcome}`);
}
for (const m of skipped) {
  console.log(`- ${pad(m.platform, 12)} ${pad(m.model_id, 52)} not probed: on cooldown or out of quota right now`);
}
const okCount = results.filter(r => r.ok).length;
console.log(`\n${okCount}/${results.length} probed models are verified (${skipped.length} not probed)\n`);

process.exit(0);
