# AGENTS.md — Project Memory & Reference

> Living document. Updated each session to record what was done, decisions made,
> and hard-won knowledge about this codebase. Read this first when resuming work.

---

## 1. Project Overview

**Repo:** `Neo--DevPilot-Agent` (a.k.a. JARVIS)
An autonomous developer-assistant agent. Natural-language intents are turned into
execution plans (steps = tool calls) that run locally or on a paired remote laptop.

### Key architecture
- `src/jarvis/agent/planner.py` — Turns an intent string into a `Plan`.
  Two paths: (a) LLM-based planning, (b) `_parse_simple_intent()` rule-based fallback
  used when no LLM client is configured.
- `src/jarvis/agent/react_loop.py` — ReAct loop that executes tools; also holds the
  compact tool-description list injected into the LLM system prompt.
- `src/jarvis/agent/models/plan.py` — `Plan` / `PlanStep` dataclasses. `Plan.add_step()`
  signature: `(tool_name, params, description, risk_level, on_error)`.
- `src/jarvis/tools/builtin/vscode.py` — `vscode` tool. Actions: `open`, `open_file`,
  `open_folder`, `diff`, `goto`. Honors `new_window` (adds `--new-window`) and `editor`
  (`code` | `cursor`). Resolves the editor via `where`/`which`, then falls back to known
  Windows install paths.
- `src/jarvis/ide/adapters/vscode.py` — richer IDE adapter (diagnostics, edits, etc.).
- Tools are registered via `@tool_registry.register` and discovered automatically.

### Runtime environment notes (this machine)
- OS: Windows. Shell for bash tool: `pwsh`.
- VS Code CLI `code.cmd` is at:
  `C:\Users\7CIN\AppData\Local\Programs\Microsoft VS Code\bin\code.cmd` (NOT in the
  classic `Program Files` paths). `Get-Command code` resolves it; raw `where code`
  can appear silent in some shells, so don't rely on empty `where` output alone.
- Python source lives under `src/`; add to path with `sys.path.insert(0, 'src')` for
  quick scripts. A standalone script does NOT get the test suite's HOME redirect — see
  Session 7 before running one that imports `jarvis`.

### Useful commands
- Run the suite: `python -m pytest tests/ -q` (see Session 7 for the current count; CI runs
  it on Linux with Python 3.12 + 3.14 and Node 24 from the hashed lockfiles).
- Tests live under `tests/` only (`test_*.py`). The old root sanity scripts became real
  tests (`tests/test_planner_open_intent.py`, `tests/test_jules_dispatch.py`); the live
  paired smoke test is `scripts/smoke_phase0.py`.

---

## 2. Session Log

### Session 1 — Fix "Open Folder <path>" not opening VS Code / no new window

**User report:** Typing `Open Folder C:\Users\7CIN\Desktop\LangChainAgent` neither
opened a new VS Code window nor opened the folder at all.

**Root cause** (in `src/jarvis/agent/planner.py`, `_parse_simple_intent`):
1. The path was extracted from the **lowercased** intent → corrupted drive-letter/path case.
2. The word **"folder"** was never stripped → it became part of the path
   (`folder c:\users\7cin\desktop\langchainagent`), which `Path(...).resolve()` treated
   as a relative path under the CWD, so `exists()` was `False` and the tool returned
   "Folder not found" → VS Code never launched.
3. `new_window` was never set, so even on success it wouldn't open a new window.

**Fix:**
- Added `Planner._parse_open_intent(intent)` — strips leading `open`/`code` and an
  optional `folder|dir|directory|project|workspace|file` keyword (case-insensitive),
  while preserving the **original case and spaces** of the path. Returns `(action, path)`.
- `_parse_simple_intent` now uses it: sets `action` correctly (`open_file` only when the
  keyword is `file`), and passes `new_window=True` for folder opens. Remote (paired)
  path now emits `code --new-window "<path>"`.

**Files changed:**
- `src/jarvis/agent/planner.py` — new `_parse_open_intent()` + rewritten open/code branch.
- `repro_bug.py` — populated with case checks (kept as a regression sanity script).
  *(Historical: converted into `tests/test_planner_open_intent.py` in Session 7; the root
  script no longer exists. Same for `test_jules_fix.py` → `tests/test_jules_dispatch.py`.)*

**Verification:** `python repro_bug.py` — all forms parse correctly:
`Open Folder <p>`, `open folder <p>`, `Open <p>`, `code <p with spaces>`,
`open file <p>`, quoted path, and bare `code`. Confirmed target folder exists and
`code.cmd` resolves.

**Followups / open items:**
- The LLM-based planner path relies on the model producing correct params; only the
  rule-based fallback was broken and is now fixed. If LLM planning still misbehaves,
  add a system-prompt note to strip the "folder" keyword.
- Consider defaulting the `vscode` tool's `new_window` to `True` for `open_folder`
  directly (currently opt-in from the planner).

---

### Session 2 — Fix FreeLLM / Claude Code / Jules providers

**User report:** FreeLLM Provider, Claude Code, and Jules all "not working."

#### Architecture discovered (important context)
- **Backend (phone-facing):** deployed on Render at `https://neo-api-oths.onrender.com`
  (default in `Frontend/lib/config.ts` `DEFAULT_BACKEND_URL`, and `agent-installer/jarvis_agent.py`
  `SERVER_URL`). Health: `GET /health`. Connected agents: **`GET /api/v1/ws/agents`**
  (NOT `/devices` — that's a different list). Per-agent: `/api/v1/ws/agents/{device_id}`.
- **Laptop agent:** `agent-installer/jarvis_agent.py` connects via WSS to
  `/api/v1/ws/agents/{PAIRING_CODE}` where `PAIRING_CODE` is stored in
  `~/.jarvis/pairing_code`. The pairing code IS the device_id (normalized UPPER).
  Commands run on the laptop via `asyncio.create_subprocess_shell(shell=True)` → **cmd.exe** on Windows.
- **FreeLLM server:** `freellmapi/` (OpenAI-compatible router). Production instance on Render:
  `https://neo-devpilot-agent.onrender.com/v1` (note: *different* Render service from the backend).
- Settings load order: `config.py` defaults → `.env` → **`~/.jarvis/llm_runtime.json` overrides last**
  (see `get_settings()` runtime-merge block). The runtime JSON wins, which is easy to miss.

#### FreeLLM — FIXED
**Root cause:** `~/.jarvis/llm_runtime.json` overrode `.env` and pointed FreeLLM at a **dead LAN IP**
`http://10.81.55.139:3001/v1` (host unreachable; ping/HTTP both timeout). The Render FreeLLM server
(the `.env`/default target) is healthy (200, 99 models).
**Fix:** repointed `~/.jarvis/llm_runtime.json` to
`https://neo-devpilot-agent.onrender.com/v1` with key `freellmapi-a6c2...0a0307f79a537`.
**Verify (through real code path):** `FreeLLMClient().is_available()` → True; `list_models()` → 99;
`chat([{user:"Reply with exactly: PONG"}])` → `"PONG"`.
**Gotcha:** thinking models (e.g. `gemini-2.5-flash`) burn tokens on reasoning — `max_tokens` must be
generous (~1000+) or `content` comes back `null` with `finish_reason:"length"`.

#### Claude Code — FIXED
**Root cause:** NOT a connection issue — the laptop **was** connected & online on Render
(device `E69B43` / `LAPTOP-OIAHVDGF`). `claude` CLI (v2.1.195) was installed and `claude.cmd`
resolves in cmd.exe. The real problem: `claude -p` (non-interactive) emitted
*"Ignoring permissions.allow entries ... this workspace has not been trusted"* → Claude ran in
no-tools mode and silently produced nothing useful.
**Fix:**
- Set `projects["C:/Users/7CIN/Desktop/Neo--DevPilot-Agent"].hasTrustDialogAccepted = true` in
  `~/.claude.json` (backup at `~/.claude.json.bak`). Path key uses **forward slashes**.
- Hardened `external_agents.py` `claude_code_stream` so the "not been trusted" pre-stream warning
  (a non-JSON line that was previously silently skipped) now surfaces a clear SSE error with the
  exact remediation. This protects any *other* workspace opened from the phone.
**Verify:** re-ran the exact generated `.ps1` → `terminal_reason:"completed"`,
`permission_denials:[]`, trust warning gone (~12s).
**For other workspaces:** either run `claude` interactively once in that folder, or set the
`hasTrustDialogAccepted` flag in `~/.claude.json`.

#### Jules — FIXED (resilience)
**Root cause:** `gh issue create --assignee "jules"` fails unless GitHub user `jules` is a
collaborator on the repo (GitHub restricts assignment to collaborators). `jules` is a real user
account, not a bot — so assignment almost always fails and the whole dispatch failed.
**Fix (`src/jarvis/api/v1/mobile/external_agents.py`):**
- Added `_build_jules_issue_cmd(repo, title_b64, body_b64, assignee, is_windows)` — OS-specific
  command builder, assignee omitted when None.
- Added `_is_assignee_error(stderr)` detector.
- `run_jules_agent` now tries `--assignee` first; on an assignee/collaborator error it **retries as
  a plain issue** (no assignee) and reports how to fully wire up Jules (install the GitHub App or
  invite the user as collaborator).
- `JulesRequest` gained an optional `assignee` field (default `"jules"`, set `""` to skip).
**Verify:** `python test_jules_fix.py` — WIN/UNIX cmds build correctly w/ and w/o assignee;
assignee-error detection True/False as expected.

**Files changed this session:**
- `~/.jarvis/llm_runtime.json` — FreeLLM URL/key → Render.
- `~/.claude.json` — workspace trust flag (machine-local, backup kept).
- `src/jarvis/api/v1/mobile/external_agents.py` — Jules resilient assignee + Claude trust-warning detection.
- `test_jules_fix.py` — new regression script for the Jules command builder.

**Followups / open items:**
- Jules assignee: decide canonical model (GitHub App + label vs. `--assignee @me`). Current code is
  safe either way (falls back to a plain issue).
- Consider surfacing a per-agent health badge in the app using `GET /api/v1/ws/agents`.
- `config.py` `get_settings()` silently applies `~/.jarvis/llm_runtime.json` overrides — worth a
  debug log line so dead-override problems are obvious next time. **(DONE in Session 3.)**

---

### Session 3 — Foundational refactor: "parse, don't validate" (all agent + security paths)

**Mandate:** fix the architectural gaps identified in a full code review, keeping the phone app
AND the already-running laptop agent 100% compatible (no app update, no laptop access).

**Principles applied (Matt Pocock):** parse once at the boundary into tagged unions; make illegal
states unrepresentable; single source of truth; errors as values; total functions over untrusted input.

#### New modules
- `src/jarvis/agent/types.py` — `AgentMessage = ToolCall | FinalAnswer | Malformed` tagged union.
  `parse_agent_text()` (whole-JSON → fenced → first balanced object via `raw_decode` scanner;
  prose → FinalAnswer, JSON-ish garbage → Malformed with a model-actionable reason).
  `parse_api_tool_calls()` for native OpenAI-style tool_calls. `StepKind` Literal.
  **This replaces every regex-response parser.**
- `src/jarvis/security/command_policy.py` — parse-based command policy. `assess_agent_command()`:
  screen metacharacters (`& | ; < > ( )` + `% ! ^` win / `$` backtick posix; quotes consumed by
  shlex), parse to argv (posix=False + quote-strip on Windows so backslash paths survive),
  allowlist argv[0] (interpreters powershell/bash/cmd/wmic NEVER), extract leading
  `cd <dir> &&|; cmd` into structured cwd (cwd screened too — `cd a&b` was an injection),
  `canonicalize_for_shell()` is the ONLY string ever sent to the remote shell.
  `assess_human_command()`: humans keep shell semantics, catastrophic typo-guard only
  (app sends `pwd || cd` — must stay legal).
- `src/jarvis/agent/invoker.py` — `ToolInvoker.invoke()` = the single gate: schema validation →
  pairing/capability authorization → CRITICAL-risk refusal → timeout → audit → ToolResult value.
  No exception crosses it. ReAct loop, plan Executor, and Pipeline ALL route through it now.
- `src/jarvis/tools/builtin/paired_system_info.py` — shell-free telemetry tool
  (`telemetry_request` channel), replaces the planner's old `powershell | Select` generation.

#### Rewritten
- `tools/builtin/shell.py` — no `shell=True` anywhere. argv exec, `shutil.which` resolution
  (finds npm.cmd/code.cmd), augmented-PATH retry, audit log.
- `tools/builtin/paired_shell.py` — platform-aware policy (agent.platform), canonical string sent
  to laptop, real capability checks on the parsed decision, `bool(raw.get("success"))` (no
  default-True).
- `agent/react_loop.py` — typed parser, native tool-calling first (`chat_with_tools`) with text
  fallback, Malformed fed BACK to model as corrective observation (2-streak limit → best-effort
  answer), tool list generated from registry schemas (deleted the drifted hardcoded
  TOOL_DESCRIPTIONS), observations via ToolResult.to_dict (SSE shape unchanged).
- `agent/executor.py` — delegates to invoker (no more parallel validation path).
- `agent/planner.py` — shared `first_json_object()` scanner (greedy regex gone), unknown-tool steps
  dropped with a reasoning note.
- `api/middleware/auth.py` — `secrets.compare_digest`, `JARVIS_REQUIRE_API_KEY` fail-closed mode,
  OPTIONS preflight pass, one-time loud open-auth warning.
- `tools/base.py` — `ToolResult` is now a sum type internally (`error is None` ⇔ success; `status`
  derived; `.outcome` union view; `ToolSuccess`/`ToolFailure` exported). Classmethod constructors
  unchanged, so the 13 tool files needed no edits.
- `llm/client.py` + `providers/freellm.py` — `LLMResponse`/`ToolCallPayload`, `chat_with_tools()`
  on the ABC (text-mode default) and native in FreeLLM with one-shot degrade-to-text when a
  rotated model rejects `tools`.
- `agent-installer/jarvis_agent.py` — execute(cwd=…), rejects control chars (defense in depth).

#### Fixed along the way (pre-existing bugs found BY the new tests)
- **`observability/metrics.py` deadlock**: `Histogram.to_dict()` nested a non-reentrant
  `threading.Lock` through `super().to_dict()` → `/api/v1/observability/metrics` hung forever,
  for everyone, since it was written. Fixed with `RLock`.
- `tests/conftest.py` never put `src/` on `sys.path` — the old suite failed with ModuleNotFoundError
  unless the package was installed. Fixed; per-file path inserts removed.
- Naive-UTC clocks that serialize outward → `datetime.now(timezone.utc)` (plan/result/loop/
  agent_registry/logging/system/pairing/metrics + agent installer). Internal naive clocks
  (workflows/self_heal/devices, compared only to each other) left as-is deliberately.

#### Compat guarantees kept (verified)
- SSE events and payload keys identical; WSS messages to laptop identical (server canonicalizes).
- App's optional `X-API-Key` header unchanged; auth still open when unconfigured (so today's
  phone keeps working) but now warnable + lockable via env.

#### Verification
- `tests/test_agent_protocol.py`, `tests/test_command_policy.py`, `tests/test_tool_invoker.py`
  — 62 new boundary tests, all green (incl. injection-via-cwd, quote-breakout, allowlist bypass,
  chained-command rejection).
- Full suite: **133 passed**, 34 failed — all 34 pre-existing test-vs-code API drift
  (`ShellExecuteTool`, `GitStatusTool`, `ToolParameter`, `Tracer(service_name=)`, wrong route URL,
  env-dependent 503). At HEAD the same files were 20 failed + 14 errors (couldn't import at all).
- Boot smoke: `/health`, `/api/v1/observability/metrics` (deadlock gone), 18 tools registered.
- LIVE round-trip via real FreeLLM: intent → tool_call → invoker → `python.EXE --version`
  (which()-resolved, no shell) → observation → final answer.
- `python repro_bug.py` and `python test_jules_fix.py` still pass.

**Followups / open items:**
- Delete or repair the 34 drifted tests (they import symbols that never existed).
- `loop.py` AgentLoop: still the OODA path (approval now fail-closed); consider merging into the
  ReAct kernel or deleting — one architecture should remain.
- HMAC strict mode (`hmac_strict` setting exists, off) — turn on once all agents sign.
  **(DONE — #24: on by default; both sides now sign and verify every frame after `registered`.)**
- Interactive approval events over SSE need an app-side UI (protocol addition) — future.
- Optional hardening for the Render deploy: set `JARVIS_API_KEY` env + enter it in the app
  settings, and set `JARVIS_REQUIRE_API_KEY=true`.

---

### Session 4 — Recruiter-facing project summary

**Task:** travel the whole codebase and write a full showcase summary of the project for
presenting to recruiting companies (proof of 2+ months of production-level work).

**Done:**
- Swept the entire repo (git history + `src/jarvis`, `Frontend/`, `freellmapi/`,
  `agent-installer/`, tests, deploy configs).
- **Created `PROJECT_SUMMARY.md`** (repo root) — the deliverable. Recruiter-facing doc:
  architecture diagram, component-by-component breakdown (agent kernel, 18 tools, security
  stack, pairing, external agents, LLM layer, mobile app, platform services, CI/CD, tests),
  8 "war stories" (injection-via-cwd, metrics deadlock, Open Folder bug, config override,
  Claude trust, Jules assignee, Render ephemeral FS, Windows/POSIX), phase timeline, stats
  table, skills-demonstrated section, run instructions, honest attribution footnote
  (freellmapi vendored MIT, 4 Jules-authored PRs disclosed).
- Re-ran `pytest tests/` for current numbers: **134 passed / 33 failed** (all 33 are the
  documented pre-refactor API drift; Session 3 recorded 133/34).

**Key verified stats (use these when talking to recruiters):**
- Timeline: 2026-03-25 → 2026-07-09 (~3.5 months), 42 commits, 38 authored by Avanish.
- Authored diff: +111,230 / −38,847 lines.
- Codebase: ~50.6k LOC (Python ~32.8k, TS ~17.7k); backend ~170 endpoints; 18 tools;
  16 LLM providers / 151 models; 9 mobile screens (~8.1k LOC); 10 test suites.

---

### Session 5 — Fix "path does not exist" in IDE chat (paired FS resolver probed the wrong filesystem)

**User report:** IDE screen → opened `Desktop\Model Usage Track` (listing works) → starting chat
answers "the path does not exist, verify path and try again" although the path is correct.

**Root cause (`src/jarvis/tools/builtin/paired_path.py`):** `resolve_paired_path` ran ON THE RENDER
SERVER but validated the path against the SERVER's filesystem: `root.is_dir()` /
`Path.resolve()` on the laptop's Windows path inside the Linux container → always False →
every `paired_read_file` / `paired_list_directory` / `paired_write_file` call returned
"Workspace root is not a directory: C:\Users\...\Model Usage Track" → the model, seeing every
tool fail, told the user the (correct) path didn't exist. The IDE file explorer was unaffected
because `/ws/agents/{id}/fs/*` endpoints pass paths straight to the laptop agent.

**Fix — make the resolver purely lexical:** ntpath/posixpath grammars chosen by the path's shape
(drive letter / UNC vs leading slash), no filesystem probes at all, `~` passes through (the
LAPTOP expands its own home), workspace containment enforced after lexical `..`-collapsing
(case-insensitive for Windows paths), blocked system prefixes unchanged, prefix-collision guard
(`Model Usage Track Secrets` is NOT inside `Model Usage Track`). Existence is the laptop
agent's authority. Deployable server-side only — no laptop update.

**Verify:** `tests/test_paired_path.py` — 16 tests incl. the exact reported path, `..` escapes,
cross-grammar absolutes, case differences, forward-slash roots; green on any host OS by
construction. 78 boundary tests green total; boot smoke OK.

**Rule recorded:** server-side code must NEVER probe the local filesystem to validate a
paired-laptop path — the two filesystems are different worlds. Lexical checks only.

**Second root cause (caught live on prod):** even with the resolver fixed, the model chose the
LOCAL `list_directory` for a laptop path → server-side `/app/C:\Users\...` → "Path not found"
twice → the exact reported "path does not exist, verify path and try again" answer.
Fix (make the wrong thing impossible):
- `invoker.PAIRED_SESSION_LOCAL_TOOLS`: in paired sessions the ReAct loop HIDES local fs/shell
  tools from the model, and the invoker DENIES them with a pointer to the paired equivalent.
- `parse_api_tool_calls`: a native function call named `final_answer` now maps to FinalAnswer
  (models expressing completion as a fake function call burned a step on "Tool not found").
- FreeLLM router: 402/"payment required"/"billing" errors are retryable → rotate past dead
  free-tier providers (SambaNova 402 was killing turns); react_loop retries one LLM turn on
  provider failure.
- 84 boundary tests green incl. paired-session gating; verified live on prod with the exact
  user flow (no tool hint).

---

### Session 6 — Production-readiness Phase 0: close the security holes (RCE, open WS, pairing hijack, committed key)

**Mandate:** full production-readiness program. Three deep audits (backend / laptop-agent+LLM /
mobile app) produced the gap list; this session executed **Phase 0 — stop the bleeding**.

**Audit verdict:** the product promise (control laptop from phone) was blocked by (1) outright
server-side RCE, (2) auth that doesn't cover WebSockets, (3) a 6-hex pairing code being the ONLY
credential to steal a laptop session, (4) a real FreeLLM key committed as a source default,
(5) ephemeral-everything on Render, (6) agent fragility (3-strike reconnect, dead install.bat),
(7) 10s phone timeouts vs 120s commands, fake IDE streaming. Phases 1–3 follow.

**Phase 0 changes:**
- **Deleted server-local execution surface** — `mobile/fs.py` + `mobile/ide.py` deleted,
  `/system/run` + `/system/info` + `/git/run` removed (git.py kept token-store/laptop-gh paths
  only). Verified the phone app NEVER called these (runSystemCommand/runGitCommand/openVSCode
  already route through the paired `/api/v1/ws/agents/{code}/execute`), so removal is invisible
  to the shipped app. 140 routes remain.
- **Committed FreeLLM key out of `config.py`** (default now empty); key moved to `render.yaml`
  with a TODO(rotate) note (it's already in git history — rotation on the FreeLLM dashboard is
  the remaining action; render env var keeps prod working meanwhile).
- **WebSocket auth:** `websocket_rejection_reason()` in auth.py (header OR `?api_key=` query) —
  applied at the top of BOTH the agent WS and the phone WS. HTTP middleware can't see WS.
- **Device tokens (the big one):** new `devices/device_credentials.py` — SHA-256-hashed token
  store at `data/device_credentials.json`. First registration of an unknown device enrolls it
  and issues a 256-bit token ONCE in the `registered` reply; every later registration of a known
  device MUST present it or the connection is closed 1008 `device-token-mismatch` (+ audited).
  Stealing/observing the pairing code no longer hijacks an enrolled laptop. Eviction/re-pair:
  `DELETE /api/v1/ws/agents/{id}/credentials` (API-key guarded).
- **Phone↔device binding:** pairing sessions are bound to the device whose code they verified —
  `/pairing/devices` lists and `execute` (HTTP + phone-WS) act on THAT laptop only (was: any
  phone controlled every connected laptop). Cross-device attempts → 403 + audit.
- **CORS/docs lockdown:** `JARVIS_CORS_ORIGINS` env; with an API key configured → no browser
  origins, `/docs` `/redoc` `/openapi.json` all disabled. Open-dev mode unchanged.
- **Fernet fallback removed** (`universal_controller.py`): no `default-jarvis-key` — missing
  JARVIS_API_KEY raises; decrypt failure returns None, never the ciphertext as a "password".
- **Agent side (`agent-installer/jarvis_agent.py`):** stores/loads `~/.jarvis/device_token`,
  presents it on register, honors `registration_denied` (60s cooldown, clear remediation text),
  API-key support via `JARVIS_API_KEY` env or `~/.jarvis/api_key` (query param), stale hardcoded
  troubleshooting text removed.

**Verify:** `tests/test_pairing_security.py` — 19 new boundary tests (enroll/verify/reissue-refusal,
bare-code hijack denial, missing/wrong/correct WS keys, cross-device 403, RCE-route 404s,
docs/CORS lockdown, Fernet behavior). Suite: **175 passed / 33 failed** (same documented drift,
zero regressions). Live smoke `smoke_phase0.py`: boots real uvicorn, full WS handshake
(enroll → token → verified reconnect → hijack denied → phone→server→agent→phone execute 200)
+ RCE routes 404 + eviction endpoint. `repro_bug.py`, `test_jules_fix.py` still pass.
**Testing gotcha recorded:** monkeypatching class attrs on pydantic-BaseSettings does nothing —
drive settings via env vars + `get_settings.cache_clear()`.

**ROLLout warning (important):** after this deploys, an OLD running agent enrolls fine on its
first connect but will be DENIED on its second (it never stores the token). Restart the laptop
agent with the updated `agent-installer/jarvis_agent.py` right after deploying. Enabling
`JARVIS_API_KEY`/`JARVIS_REQUIRE_API_KEY` on Render waits until the app's Settings API-key field
ships (Phase 2) — until then prod runs open-auth (RCE routes are gone, which was the actual fire).

**Next phases:** P1 persistence + agent resilience + LLM reliability; P2 phone UX (timeouts,
real IDE streaming, API-key UI, approvals); P3 delete dead subsystems (loop.py, devices/registry,
self_heal, workflows, Kafka), repair the 33 drifted tests, CI gate, prod verification script.

---

### Session 6 (cont.) — Phase 1: core reliability (agent reconnect-forever, exec engine, heartbeats, installer, LLM fixes)

**Agent (`agent-installer/jarvis_agent.py`):**
- **Reconnect-forever**: replaces the 3-strike give-up. Exponential backoff (5s → 60s cap,
  1.7×, +jitter), reset on success; registration-denied cools down 300s. Connect timeout
  raised 10s→75s (Render cold start). The laptop now survives server sleeps, redeploys,
  sleep/resume, and DNS lag without a human touching it.
- **Exec engine**: `proc.kill()` on timeout via taskkill /T (process tree — orphaned dev
  servers were the old behavior); output decode cascade utf-8 → cp1252 → cp437 (cmd.exe
  mojibake fixed); message handlers run as concurrent tasks with a send-lock (a 120s command
  no longer blocks status/FS/telemetry); **`execute_stream` implemented** (the shipped agent
  silently dropped it — Claude Code streaming hung 300s then died). Deadline caps EVERY
  readline: silent processes can't stream unbounded (found by the timeout test — `> nul`
  redirect produced no lines so the old per-line check never fired).
- `PROTOCOL_VERSION = 2` in register; device-token/API-key support from Phase 0.

**Server:**
- `agent_registry.ping_agent/ping_all/sweep_stale_agents` + lifespan heartbeat loop (30s):
  application-level pings refresh heartbeats; agents silent >120s are marked offline →
  requests against them fail FAST with `_offline` instead of burning 120s waits.
- Chat DB moved `~/.jarvis/chat.db` → `data_dir/chat.db` (mountable persistent disk).
- `render.yaml`: documented starter-plan + 1GB disk upgrade path (JARVIS_DATA_DIR=/data),
  commented ready. Free tier keeps working as today.

**LLM (`providers/freellm.py`):**
- `chat_stream` now checks HTTP status — 401/402/429/5xx raise instead of yielding an empty
  completion that looked like success.
- `_api_messages` forwards assistant `tool_calls` + `tool`-role messages verbatim — the old
  role/content flattening made multi-turn tool loops invisible to the model (it re-asked
  instead of acting on results).
- Router fallback chain deliberately NOT duplicated client-side: FreeLLM `auto` + its 402
  rotation + react_loop's one-turn retry already cover it; a client model list would add
  latency without resilience.

**Installer (`install.bat` rewritten):** dead tunnel URL → real Render URL (optional CLI arg
override); per-install venv (no global pip); device name defaults to %COMPUTERNAME% (no
hardcoded personal name); run script restarts the agent if it ever exits; hidden autostart
via Scheduled Task (logon, wscript launcher) + minimized desktop shortcut; uninstall notes.

**Verify:** `tests/test_phase1_reliability.py` — 14 tests (staleness sweep, fail-fast on
offline agents, ping token/mark-offline, tool-message passthrough, execute_stream chunks/end,
BOTH timeout-kill paths incl. the silent-process case, decode cascade, chat DB path).
Suite: **189 passed / 33** (same documented drift). `smoke_phase0.py` still green; agent
compiles; `repro_bug.py` OK.

---

### Session 6 (cont.) — Phase 2: phone-app UX fixes + Phase 3: dead-code purge → 100% green suite

**Phase 2 — Frontend (`Frontend/`, tsc-clean):**
- `executeCommand` client timeout now tracks the backend timeout (+20s) — the old
  10s default killed installs/builds on the phone while they kept running on the laptop.
- Cold-start/timeout/network errors get honest messages ("server waking up, try again")
  instead of the misleading "Invalid pairing code"; 401 detection now matches the real
  error format and points to Settings → API key.
- **API-key Settings UI added** (Server Connection card → API Key row + secure-entry
  modal; stored via SecureStore, sent on every request through existing buildHeaders).
  This unblocks enabling `JARVIS_API_KEY`/`JARVIS_REQUIRE_API_KEY` on Render.
- **Unpair no longer dead-ends**: Settings emits `jarvis-unpaired`; the root layout
  listens and swaps to the pairing screen in-place (no app restart).
- **IDE screen streams live**: onToken renders into an in-place growing assistant
  message (was: buffer-everything, render-once-at-done).
- Chat-screen race fixed: streaming paths keep `isLoading` set until their callbacks
  finish — the finally block no longer resets it early (overlapping sends were possible).

**Phase 3 — backend prune (verified app-invisible: zero Frontend calls to any removed route):**
- DELETED: `self_heal/` + router, `workflows/` + router, `events/` (Kafka), the unused
  multi-device stack (`devices/registry|protocol|distributor|multi_device|universal_controller`,
  `api/v1/devices.py`, `device_management.py`, unmounted `laptop_controller.py`), drifted
  tests for those systems, and 7 root-level scratch scripts.
- KEPT (alive, documented): `agent/loop.py` (OODA AgentLoop — powers autonomous.py Mission
  runs; its self-heal/distributor hooks removed, `_run_health_check` is now a no-op hook),
  `agent/pipeline.py` (wired into agent streaming behind should_use_pipeline).
- Executor SELF_HEAL strategy degrades to one retry then abort (engine is gone).
- `devices/__init__.py` now exports only the live pieces (agent_registry, device_credentials).

**Tests: every drifted test repaired or deleted — suite is 100% GREEN for the first time:
177 passed / 0 failed** (start of session: 134 passed / 33 failed). test_core rewritten to
the registry/schema API, test_observability to `Tracer(name=)`/SpanEvent attrs, test_api to
current routes (removed ones asserted 404), test_pairing_security's Fernet tests replaced by
a module-gone guard.

**CI:** new `.github/workflows/ci.yml` (pytest + Frontend tsc on push/PR to main);
`deploy-render.yml` now RUNS THE TESTS FIRST and only triggers the Render deploy hook on green.

**Remaining known-debt (honest list):** phone XHR stream cancel still flag-based (no
xhr.abort()); rate limiter still per-process in-memory; Render free tier still sleeps
(upgrade path documented in render.yaml); FreeLLM key rotation pending (dashboard action);
approval UI beyond Mission screen pending; long-command job model (job-id + poll) pending —
current execute path now waits correctly but holds one HTTP request.


### Session 7 — v1 plan → tickets → sub-agent implementation (waves 1–3); deploys made manual

**Mandate:** turn the v1 implementation plan into tickets with the Matt Pocock skills
(setup → to-tickets → implement → code-review), implement each ticket as a separate sub-agent
on its own branch → PR → review → merge. The owner skipped credential rotation (does it last).
**The owner paused after wave 2 to review, then said "continue" (2026-12-31): wave 3 is running.**

#### Before development
- **PR #10 — merging to `main` no longer deploys.** `deploy-render.yml` is
  `workflow_dispatch`-only (ref + typed `confirm` + `production` environment + full gate);
  the broken `deploy-fly.yml` is deleted. The PR also published the four Phase 0–3 commits
  that had NEVER been pushed — `origin/main` was still `e3d54d7`, so production was running
  pre-Phase-0 code until someone deploys deliberately:
  `gh workflow run deploy-render.yml -f ref=main -f confirm=deploy`.
- **Tracker:** GitHub Issues. Epic #42 indexes agent tickets #16–#41 (+ follow-ups #46, #47,
  #57, #58, #62, #64) and the owner's human tickets #11–#15. `CONTEXT.md` is the glossary (Device id is
  NOT a Pairing code; Phone session; Approved root; Run / Proposal / Approval / Repair).
- **Gap analysis first:** the plan was written against `e3d54d7`; Phases 0–3 had already
  closed several of its items (the 33-failure triage, the CI gate, the key out of
  `config.py`), so tickets cover only the real gaps.

#### Merged — PR → ticket
#43 → #22 fixture · #45 → #17 cleanup · #44 → #20 store · #49 → #16 toolchain ·
#48 → #18 lockdown · #51 → #23 router · #52 → #21 protocol · #53 → #19 redaction ·
#54 → #47 Router admin API · #55 → #24 signing · #50 → #46 test-home hygiene.
Wave 3 (2026-12-31): #61 → #58 test isolation · #63 → #30 coding runs · #56 → #25 + #57
on-laptop enforcement.

**Suite: 177 → 747 → 1620 passed / 0 failed on `main`** (Windows; Linux 1615 + 5
Windows-only skips; `main` @ `f8f85d0`, measured by the orchestrator in a clean env). CI now
runs it on ubuntu with
Python 3.12 + 3.14 and Node 24 from hashed lockfiles, plus Router vitest and gitleaks; it had
only ever run on Windows before, and the process-kill tests no longer skip on Linux.

What matters when resuming, per area:
- **Tests never touch the real `~/.jarvis`** (#50). `tests/conftest.py` redirects
  HOME/USERPROFILE to a temp dir BEFORE any `jarvis` import (`tests/test_home_isolation.py`
  pins it). Root cause: any test that enters the app lifespan (`with TestClient(app)`) runs
  `set_runtime_ai_provider()` against the real home and rewrote the owner's
  `llm_runtime.json` to a 32-byte stub. **A standalone script does NOT get this protection —
  set HOME/USERPROFILE to a temp dir before importing `jarvis` in one.** #58 closed by #61:
  the settings' `env_file` is None for the whole session and tree-scanning guards read
  tracked files only (`tests/repo_tree.py`). Still open: #62 — the result depends on test
  order across files and on EXPORTED `JARVIS_*` shell variables.
- **Storage** (#44): `src/jarvis/storage/` — SQLite `jarvis.db` under `data_dir`, ordered
  transactional migrations (names compared; an older build boots on a newer DB when every
  migration it knows is present), `DeviceCredentialRepository` (INSERT-only `enroll` →
  `DeviceAlreadyEnrolledError`), `PhoneSessionRepository` (token = `<session id>.<secret>`;
  lookup by id + `secrets.compare_digest`; only `sha256(secret)` stored; migrations 1–3,
  #30 added `coding_runs`).
  `normalize_device_id` lives in `core/identifiers.py`. First start imports the old
  `device_credentials.json` (renamed `.imported`); a corrupt one fails the boot on purpose.
- **Lockdown** (#48, #54): `/project/ai/keys` is admin-only and 503 when no `JARVIS_API_KEY`;
  the Router's `/v1/device-key` is gone; the Router's whole `/api/*` admin API sits behind
  `requireAdmin` (`FREELLM_ADMIN_KEY`, fail-closed 503, must differ from the proxy key,
  strict `Bearer`); the app no longer fetches a key; no fallback secrets anywhere;
  whitespace-only means "not configured" on both sides.
- **Router** (#51): retryability by upstream STATUS (not substrings); capacity 400s rotate;
  a mid-stream failure is one explicit `stream_error` frame with no `[DONE]`; `ask-stream`
  emits an SSE `error` and never saves an error as the answer; verified models carry
  `verified_at` (in-Router probe, ≤ 12 requests/day, `MODEL_VERIFY_*`); `GET /project/ai/models`
  + IDE picker. **Deploy the Router BEFORE or with the backend.**
- **Protocol handshake** (#52, at protocol 3 then — **protocol 4 since PR #56**):
  `devices/protocol.py` — the version gate runs BEFORE enrollment (a
  refused agent is never issued a token), declared capabilities are stored and echoed, an
  undeclared type is refused (`unsupported_capability`), `cwd` is absolute, re-register is
  atomic per device (old waiters settled with `agent_replaced`, old socket closed after the
  swap — awaiting it first cost 10 s on a half-dead connection), registration fields are
  bounded, every failure carries an `error_type`.
- **Signing** (#55): `AgentRegistry.send_frame` is the single signed, sequenced send path
  (AST-guarded); `hmac_auth.verify_frame` returns a tagged verdict in the order unsigned →
  signature → sequence → clock; `hmac_strict` defaults ON; the agent's `_verify_inbound`
  mirrors it and keeps a 256-id request ledger (a repeated `execute` never runs twice);
  `websocket_url` refuses clear-text to any non-loopback host; the Admin key travels in the
  `X-API-Key` header. ~~Transitional: a signed frame without `seq` is still accepted — #57.~~
  **Closed in PR #56: protocol 4 refuses it on both sides, with no setting** (see below).
- **Redaction** (#53): `security/redact.py` — `redact(text)` (anchored shapes + registered
  secrets via `register_secret`), `redact_obj(value)` (walks parsed structures, masks values
  under credential-named keys), ONE `logging.Filter`, ONE `sse_frame` builder for every
  emitter. **Never regex serialized JSON; never mask bare hex / SHAs** — the first attempt
  mangled commit SHAs and emitted unparseable frames the phone silently dropped; review
  caught it. gitleaks runs in CI; `.gitleaksignore` holds exactly one fingerprint
  (the `render.yaml` key, TODO rotate).
- **Toolchain** (#16): `requires-python >=3.12`; `requirements.lock` + `requirements-dev.lock`
  (uv, hashed, regenerate command in the README); Dockerfiles `python:3.12-slim`;
  `Frontend/.nvmrc` 24. **The next deploy is a PRODUCTION upgrade** (starlette 0.x → 1.x,
  openai 2.x → 3.x, Python 3.11 → 3.12): smoke-test LLM/SSE paths after deploying.

#### #25 + #57 — On-laptop enforcement and the required sequence (PR #56, MERGED 2026-12-31 as `f8f85d0`)

Finished after a usage-limit cut-off: the first agent's seven commits, its WIP refactor
(kept — verified behaviour-preserving: 670/0 on its base with it, the same count as without),
a merge of `main` (#53/#54/#55/#61) and the protocol-4 sequence rule; then a review round
(below) that closed real bypasses the reviewers reproduced, a micro-round that closed the
`.git` gap, and a merge of `main` again (#63). **Suite on `main`: 1620 passed / 0
failed on Windows; on Linux 1615 passed + 5 skipped** (the Windows-only junction, findstr
and PATHEXT probes) — on a real Linux checkout in WSL (the venv is built from
`requirements-dev.lock`; `/tmp` does not survive a reboot, so expect to rebuild it).

**Protocol 4** (both sides; a protocol-3 agent is denied at register and told to update).
The Laptop Agent no longer trusts the Backend's classification; it enforces the laptop
user's own policy from `~/.jarvis/approved_roots.json` (`{"roots": [...], "grants": [...]}`),
edited ONLY by `jarvis_agent.py --allow | --disallow | --list-roots | --grant | --revoke`
(these touch the file and exit) and re-read on every request.

- **Every command names its origin.** `origin: "agent"` carries `argv` (optional `cwd`,
  `stdin`); `origin: "human"` carries `command` (the phone's manual terminal line). The
  laptop refuses a frame that mixes them or omits the origin (`invalid_request`).
- **Agent channel on the laptop:** argv, no shell (`_resolve_program`, over absolute PATH
  entries only, the PATHEXT forms before the bare name — `code` and `npm` are POSIX shell
  scripts without their extension, which Windows cannot run — → `create_subprocess_exec`),
  after a mirror of the Backend's allow-list /
  grant-gated set / denied interpreters / metachar sets / git rules
  (`tests/test_agent_enforcement.py::TestCommandPolicyMirror` fails on drift). A program is
  matched by its **bare name only** — an `argv[0]` holding `/`, `\` or `:` is refused (a
  path inside a root is a file the model wrote). `cd`/`echo`/`dir`/`type` are cmd builtins on
  Windows and are NOT executables → `spawn_failed`; use the file tools. An agent-channel
  command needs a cwd inside an approved root. The program is resolved at authorisation, and
  when it resolved to a `.cmd`/`.bat` shim an argument holding `"` is refused (cmd.exe
  re-parses the line it hands the shim).
- **Manual terminal:** shell string as typed, needs `--grant manual_terminal`
  (`grant_required` otherwise), logged `origin: human` in `~/.jarvis/audit.log`.
- **Containment** (`resolve_in_approved_root`): lexical pass (drive/UNC by shape,
  `..`-collapsed, Windows case-insensitive with an ASCII-only fold, trailing-dot/space and
  `.. `-style components refused) AND a realpath pass on the laptop (junction/symlink out of
  a root → `workspace_not_approved`). Every file op, every search hit and every cwd goes
  through it. Review round: a laptop operates only on paths in **its own grammar** (on
  Windows a leading-slash path is a drive-less Windows path, refused; a POSIX-spelled root
  used to skip the realpath pass), `~/.jarvis` is **unreachable** whatever the roots say (the
  policy file was model-writable through `--allow ~`), and when `realpath` raises nothing is
  allowed (it used to fail open). The system-prefix write block-list is gone.
- **Server:** `AgentRegistry._command_frame` builds every command frame (both channels,
  plain and streaming) and is where the command policy meets the wire;
  `send_argv_to_agent` / `stream_argv_to_agent` are the only way onto the agent channel,
  `send_command_to_agent` / `stream_command_from_agent` the manual terminal only, and the
  public `send_agent_request` **refuses** `execute` / `execute_stream` (`invalid_request`) —
  it used to put any frame on the wire, signature included. Every frame leaves through
  `send_frame` — never a raw socket write (the AST guard in `test_message_signing.py` counts
  every send method against a per-module allow-list). Free text goes in `stdin` (Claude's
  prompt, Jules's issue via `gh api --input -`, IDE commit via `git commit -F -`).
  `canonicalize_for_shell` is deleted — no string ever reaches a shell.
- **Two gates, one helper each:** `api/manual_terminal.py::manual_terminal_check` (the
  direct route and both pairing routes; the copies had drifted) and
  `protocol.laptop_refusal` (every sender that relays what the laptop said).
  `tests/test_one_gate.py` fails on a second copy.
- **`gh` and `claude`** pass the Backend's allow-list (`LAPTOP_GRANT_GATED`) and are gated on
  the laptop by `--grant github_cli` / `--grant claude_code`.
- **An approved root alone runs NO code (review round).** Every program that executes code
  or commands through its arguments — 37 **code runners** (23 programs are data-only): interpreters, package managers,
  build tools, containers, test runners, config-loading tools, and `env` (which runs the
  program it is given) — is `grant_required` until the laptop user grants `run_code`
  (`--allow <dir>` alone lets the model run NO code; `--grant run_code` lets it run code as
  your user — approved roots confine file operations, not code; #34 is the intended gate).
  `CODE_RUNNERS` in `command_policy.py` is the single list; a pin fails if a program in the
  base list is neither data-only nor a runner, and if a runner has no test row.
- **Timeouts** clamped to 1..600 s on both sides (`protocol.clamp_timeout`,
  agent `_clamp_timeout`); the defaults differ (server 60 s, laptop 120 s).
- **git** refuses the arguments through which it runs a program, goes elsewhere, or reads a
  file of the model's as its own (`GIT_*` in `command_policy.py`, mirrored, run through
  both): global options before the subcommand (`-c`, `--config-env`, `-C`, `--git-dir`,
  `--work-tree`, `--exec-path`); `--upload-pack`, `--receive-pack`, `--exec`, `--template`,
  `--separate-git-dir` and `--unsafe-paths` wherever they appear; `clone -c|--config|-u` and
  `ls-remote -u` after the subcommand; `difftool`/`mergetool`/`filter-branch`; any
  `credential*` subcommand; `bisect run`, `rebase --exec|-x`, `submodule update|foreach`,
  `grep -O|--open-files-in-pager`; an `ext::` URL. **`git config` only reads**: every option
  must be in `GIT_CONFIG_READ_OPTIONS` with at most one key after it (two with `--get*`).
  A short option's value may be attached (`-xwhoami`) and a long option may be given by its
  unambiguous start (`push --exe=`) — `_option_named` matches both.
- **The other allow-listed programs** get the same question (`PROGRAM_REFUSED_OPTIONS` +
  `PROGRAM_REFUSED_BECAUSE`, mirrored): `find` `-exec|-execdir|-ok|-okdir` (a program) and
  `-delete`; `curl -K|--config` and `wget -e|--execute` (settings of the model's, an output
  path among them); `code`/`cursor` `--install-extension`, `--extensions-dir`,
  `--user-data-dir`, `--extensionDevelopmentPath` (an extension is a program).
- **Git's own directory is protected (micro-round, closes the `.git` gap).** `git` is
  allow-listed and runs what it finds in `.git/`, so `file_write .git/hooks/pre-commit` and
  a later `git commit` was code execution with no grant — for the laptop user too. The
  laptop refuses every write into it with `protected_path` (`protocol.PROTECTED_PATH`,
  relayed like the laptop's other refusals) and an audit row: by **name** — any path with a
  `.git` component, at any depth, case-blind, judged on the spelling asked for and on the
  real path (a link into it, Windows' 8.3 name `GIT~1`); by **contents** — nothing is
  written below a directory holding git's HEAD, objects and refs, whatever it is called
  (`--separate-git-dir`; `is_git_directory` is git's own test). `.git/config` is not read
  either (a remote URL can carry a credential; `file_search` returns no line of it); other
  reads are. An agent-channel command's **cwd and every argument** are judged the same way
  (`curl -o .git/hooks/x`, `git log --output=.git/x`, an attached `-o.git/x`, a relative
  `../gitdata/hooks/x`) — the name rule on the Backend too (one table, `GIT_NAMES`). The
  manual terminal is untouched. The agent has no rename/move/delete: `file_write` is its
  only mutating operation.
- **The audit trail holds no secret.** Everything the agent writes about a command — console
  line, `command` row, `command_refused` row — goes through `_redact_text`: URL credentials,
  a value assigned to a credential-bearing name or passed to such a flag, an authorization
  header, a bearer token, a token known by its prefix. Anchored, never by length (a commit
  SHA stays readable). Every refusal is written, the five file handlers' too (`file_refused`).
- **file_search** names the query as a pattern (`-e`, then `--` before the path): a bare
  `--pre=cmd.exe` made ripgrep launch cmd.exe on every file. findstr has no such form and
  re-parses its command line, so a query it would read as a switch, or that holds `"` or `\`,
  is refused.
- **The sequence is required (#57).** Protocol 4 carries signing, the two channels AND this
  rule; nothing was ever deployed, so there was no transition to keep. `verify_frame` and the
  agent's `_verify_inbound` refuse a signed frame with no `seq` as `bad_sequence`,
  unconditionally — there is no setting on either side. Counted per reason and logged by
  type and reason, never by payload; like a replay, it gets no reply. `sign_message` takes a
  required integer `seq` and raises on anything else, so the Backend cannot build one. In a
  test, `tests/wire.signed(secret, None, …)` builds that frame by hand.
- **Agent tests sign their frames and use one request id per request** (#55's note). A test
  that types a shell line sends `origin: "human"` and grants the terminal
  (`mod.main(["--grant", "manual_terminal"])`); a repeated request id is answered from the
  ledger instead of running.

**Review round (after the two-axis review of `a87be17`, 2026-12-31).** Both axes passed with
fixes; every item was closed test-first and committed as its own green slice. The reviewers
reproduced each bypass and the pins reproduce them too, end to end: `file_write evil.py` then
`[python, evil.py]` reading a file outside the root (`run_code`); the policy file written by
the model through `--allow ~` (own directory unreachable); a planted `<root>\tools\npm.cmd`
matching the allow-list as `npm` (bare names only); `.\python.exe.CMD` planted where the agent
was started (PATH entries only); `--pre=cmd.exe` as a search query (ripgrep launched cmd.exe;
named as a pattern now); a junction reached through a POSIX-spelled root; `realpath` raising
(let through; fails closed now); passwords in `audit.log`; `send_agent_request` putting a raw
command frame on the wire; both channels in one frame (argv won by silence); `platform:
"Windows"` read as POSIX; a `TypeError` on `cwd=123`; two gates with drifted copies; a socket
guard that saw one method. Suite 989 → 1237.

**Micro-round (2026-12-31, after 1237): the `.git` gap and a sweep of the same shape.**
The `.git` gap was flagged here before anyone had to find it; the rule for the round was
that its class — a file the model can write inside an approved root, and an allow-listed
program that executes, sources or copies it — cannot ship as a follow-up. Closed, each
test-first, each its own commit: (1) git's own directory, protected (the bullet above);
(2) `git config include.path <file in the work tree>`, which passed the key block-list and
had git read the model's file as configuration on every later command — `git config` only
reads now, and the key lists (`GIT_CONFIG_REFUSED_PREFIXES/SUFFIXES`) are gone, since a
list of "the keys that run a program" is a list of what one happened to think of
(`filter.*.process`, `diff.*.textconv` were not on it either, and `-f <file> alias.x cmd`
hid the key from it); (3) `git init|clone --template=<dir>` copied hooks of the model's
into a new repository's `.git/hooks`; (4) `git rebase -xwhoami` ran — the pair rule
matched the option exactly, and a short option takes its value attached; the program-
naming options were only looked for before the subcommand (`clone -c`, `fetch
--upload-pack`), and long options take their unambiguous start (`push --exe=`);
(5) `find -exec`/`-delete`, `curl -K`, `wget -e`, `code|cursor --install-extension`
`--extensions-dir` `--user-data-dir` `--extensionDevelopmentPath`. What the sweep found
and did NOT close is recorded in PR #56's Follow-ups under #64, one line per program
(the hooks, aliases and editor the laptop USER installed run on model-issued git commands;
argv-named writes outside the roots; reads anywhere, `printenv` first; network egress;
`git daemon`/`serve`/`instaweb`; `code --inspect-brk`; what VS Code does with an untrusted
folder, with the docs as the source). Two fixes fell out of the new pins: a URL argument
taken as a path made Windows answer "invalid name", which the contents rule took for
"cannot tell" and refused `curl -o out.txt https://h/x`; and `_resolve_program` tried the
bare name before PATHEXT, so on Windows it handed the POSIX shim (`code`, `npm`) to
CreateProcess — "not a valid Win32 application" for every `code` and `npm` on the agent
channel. Suite 1237 → 1432.

**Gotchas learned:** `@dataclass` in the agent file needs real (non-string) annotations — the
test loader imports it under a name absent from `sys.modules`. The app lifespan
(`set_runtime_ai_provider`) writes the session home's `llm_runtime.json`, so
`test_home_isolation`'s "file absent" assertion is order-dependent — #62 removes the
dependence (until then, app-starting tests sit in files that sort after it). Python 3.14 `ntpath.isabs(r"\foo")` is False; Win32
strips trailing dots/spaces per component; `os.path.realpath` resolves junctions and 8.3
names but may return a `\\?\` prefix. **A merge auto-resolves into semantic breaks:** git
took the branch's `_sse(...)` call in `external_agents.py` after #53 had deleted the
helper — a `NameError` at runtime, in a hunk nobody had to resolve. After any merge, grep
the auto-merged files for symbols the other side removed, and run the whole suite before
committing the merge. Line endings are per-file here (CRLF and LF both committed): edit on
bytes or with a tool that preserves them. `scripts/smoke_phase0.py` boots the real app —
run it with HOME/USERPROFILE at a scratch dir (verified 2026-12-31: it writes a 32-byte
`llm_runtime.json` wherever HOME points). **Tests written on this Windows box had only ever
run here until CI took them to Linux:** three shell-syntax examples were cmd.exe's (`%`, `!`,
`^`) and ran as plain arguments on POSIX, a remediation path is bare there where it is quoted
here, and a contained Windows path fed to `file_write` created files *named* `C:\Users\…`
in the current directory. Write host-independent tests (name the platform's set explicitly;
keep a handler's filesystem work under `tmp_path`), and before pushing, run the suite on
Linux — WSL Ubuntu with the hashed dev lockfile in a throwaway venv works; `git ls-files`
cannot resolve a Windows-created worktree there, so #61's tree-scanning guards are the one
expected failure. **Run the Linux suite on a real Linux checkout instead** (a
`git clone --no-local --depth 1 -b <branch> file:///mnt/c/<repo>` into WSL's `/tmp`, the
venv's `bin` on `PATH` — a bare `python` is otherwise not found): then the tree-scanning
guards run for real too, and they matter, since three more were added this round.

**Lessons from the review round:** a red run can be more real than intended — the pre-fix
probe for `run_code` actually ran `npm install` and `npx evil` on this machine (they are
installed here); pick probe arguments that are harmless if the gate is broken. A pin that only
inspects lines shaped the right way skips the drifted line and passes (the README/installer
sync pin did); find every candidate first, then judge each. A pin whose outcome depends on
which tool is installed proves nothing — plant a fake tool that records its argv. A row meant
to pin git rules must hold no shell syntax, or the metacharacter screen refuses it first. This
shell (Git Bash via the harness) halves backslashes inside a quoted heredoc: write scratch
scripts with a file, never a heredoc regex. The tree-scanning helpers see tracked files
only — stage a new module before trusting a guard that should name it. Several `realpath`
forms are best checked against the file's bytes (`AUDIT_FILE.read_bytes()`), not a parser.

**Lessons from the micro-round:** the target of a git directory is found by what git
itself requires of one (`is_git_directory`: HEAD, objects, refs), not by following a
`.git` file — the file's target can be anywhere, and only the common directory holds what
runs. A name rule on the string is not enough where the filesystem has a second name for a
directory: Windows gives `.git` the 8.3 name `GIT~1`, and only the real path says so. When
every argument is taken as a path, decide what "nothing by that name" means on the host
(WinError 123/161/206) before deciding to fail closed, or the first URL refuses the
command. A red run reaches the spawn: `code --install-extension` ran (and failed only
because of the shim bug) — harmless arguments first, always.

**Open:** argv arguments are not root-contained (only `cwd` is), so a data-only program can
still read or write outside the roots (`cat`, `curl -o`, `git clone <dir>`), `printenv`
prints the environment, and the hooks, aliases and editor the laptop user installed run on
model-issued git commands — the sweep's list is in PR #56's Follow-ups under #64. `GET
/github/auth/status` has no workspace so its `gh` sync is refused by the laptop until the
app passes one. Output capture is unbounded; `curl`/`wget` can exfiltrate;
`docker run` mounts are unchecked — filed as **#64** (blocked by #26).

#### #30 — Coding runs: the Run record (PR #63, MERGED 2026-12-31 as `830263f`)

`storage/runs.py` (+ migration 3 `coding_runs`): a Run with an ordered event log (`seq` =
MAX+1 under `BEGIN IMMEDIATE`), approvals and receipts; `start` is one atomic claim, every
terminal transition is a conditional update (`WHERE status = 'running'`), the repository
refuses writes to an ended run (`RunEndedError`), and `PRAGMA foreign_keys = ON` cascades the
children. `storage/run_retention.py` + `JARVIS_RUN_RETENTION_DAYS` (30, 1..36500) prune at
startup and daily, keyed on `updated_at`; at boot `fail_interrupted` marks every `running`
run `failed {reason: process_restarted}` — **correct only while the backend is one process**
(#35 owns the multi-worker case). `api/v1/runs.py`: `POST/GET /api/v1/runs`,
`GET /api/v1/runs/{id}` with `after_seq` (bounded to 2⁶³−1) and cursor paging.
`agent_stream.py`: an optional `run_id` records every step (`_StepLog`; storage via
`to_thread` — a per-frame SQLite write stalled the loop 7.25 s under a lock). **Without
`run_id` the frames are byte-identical to before** (proven by loading `main`'s module beside
the branch's over 13–17 scenarios; now pinned whole). With `run_id` the first frame is `run`;
`pairing_code` is required (400 `run_needs_device`); another device's or a non-ReAct run is
409. A store failure costs the record, never the stream; a cancel during the opening claim
ends the run from the worker thread that lands it.

What is NOT there yet: receipts and approvals have **no production writer** (#31 writes
receipts, #34 approvals, #36 the Claude path). The `/api/v1/runs` routes are guarded by the
Admin key ONLY — with no `JARVIS_API_KEY` anyone reachable reads every device's runs,
receipts included — deploy with the key set (#12) or land #28 first (it names `/runs`).
Replay notes for #35 are on that issue (cursor = last PERSISTED row; compare whole id lists).

#### #58 — tests never read the repo's `.env`; guards read tracked files (PR #61, `f17e0ea`)

`tests/conftest.py` sets `Settings.model_config["env_file"] = None` for the session (pinned:
`.env` is read at class-build time, so a pydantic-settings that read it later would go red,
not silent); `tests/repo_tree.py::tracked_files()` (`git ls-files`) feeds the tree-scanning
guards in `test_lockdown.py`, `test_message_signing.py`, `test_server_urls.py`. Disclosed
narrowing: an untracked file under a scanned root is not seen locally — CI runs on a full
checkout. #62 is the remainder (order dependence, exported env).

#### Rollout notes for what is merged but NOT deployed
- **PR #56 is a protocol break on purpose:** once deployed, every older agent is refused at
  `register` and told to update. Deploy the Backend first, then replace
  `agent-installer/jarvis_agent.py` on each laptop and restart the agent. An `http://`
  server URL to any non-loopback host is refused (#55) — `JARVIS_SERVER` must be `https://`.
  **With `--allow <dir>` alone the model runs NO code** — a laptop that relied on
  `python`/`npm test` over the agent channel needs `--grant run_code`; the server's GitHub
  routes need `--grant github_cli`; the Claude Code button needs `--grant claude_code`; the
  manual terminal needs `--grant manual_terminal` (the policy flags may be given more than
  once; `--allow` requires an existing folder). A program is matched by bare name, so a
  sender that named it by path is refused; `~/.jarvis` is unreachable and the audit trail is
  masked. `hmac_strict` defaults ON; with it OFF the Backend still accepts an unsigned frame
  from the laptop, and such a frame carries no `seq` and skips the sequence check (the laptop
  has no lenient mode). The agent writes nothing inside `.git` (`protected_path`, and
  `.git/config` is not read), `git config` only reads, and `git init --template`,
  `find -exec`, `curl -K`, `code --install-extension` and their kin are refused
  (`rejected_command`); on Windows `code` and `npm` resolve to their `.cmd` shims at last.
  Open in VS Code/Cursor is sent by the app as a MANUAL line (`code "<path>"`), so it needs
  `manual_terminal`. The installer's shortcuts still carry none of these grants — #29.
- **PR #63:** set `JARVIS_API_KEY` before deploying (above).

#### Wave 3 — in progress (2026-12-31)
#26 cancel, #27 pairing, #62 test isolation — one worktree each under `.wt/`. Ownership:
#62 alone edits `tests/conftest.py`; in the single-file agent #26 owns the exec engine and
#27 a separate pairing region, each appends one contiguous block; the protocol stays 4 (new
message types are opt-in through declared capabilities). Expected merge order: #26, #62, #27.

#### Not started
#28 session-authz (+#32 app-session — the two MUST deploy together: #28 makes the backend
require Phone sessions, #32 makes the app send them), #29 installer (after #27; add the
grants to its shortcuts), #31 worktree (unblocked: writes receipts), #33 web-session,
#34 approval, #35 resume, #36 claude-path, #37 repair, #38 release-ci, #39 deploy-verify,
#40 release, #41 rename; follow-up #64 (after #26). Owner's: #11 test environment, #12
Render auth + secrets, #13 rollout, #14 key rotation (LAST — pointless before the Router
stopped serving the key, which #18/#47 fixed), #15 demo. **Awaiting the owner's decision:
PR #60, an outside contributor's optional Hexagon run-replay integration (an SDK wheel from
the contributor's own GitHub release; overlaps #30/#35; this repo's CI has never run on it)
— left untouched.** Its one correct technical point (replay cursor = last persisted row) is
recorded on #35.

#### Process lessons (hard-won)
- **Sub-agents cannot spawn sub-agents**, so the two-axis `/code-review` (Standards vs Spec in
  separate contexts) has to be run BY THE ORCHESTRATOR for every PR. It paid for itself on
  every single one: non-constant-time token compare, a weakened test, the re-register race and
  10 s stall, redaction that corrupted JSON, a test that called production with the real key,
  an environment-dependent test, docs that contradicted the glossary.
- **Parallel worktrees** live under `.wt/` (git-excluded via `.git/info/exclude`), one branch
  per ticket, `Frontend/node_modules` as a junction. **Never `cd` into `.wt/*` from the main
  session** — the session's default cwd is inherited by every sub-agent's shell, and deleting
  that folder bricks them (it happened once). Use subshells or `git -C`. Never delete a
  worktree directory while an agent launched during its lifetime is alive.
- Sub-agents were cut off by the model usage limit mid-wave (resets 2027-01-01): prefer
  smaller waves, and when an agent dies commit its WIP as a labelled commit + draft PR so the
  work survives (that is what PR #56 was).
- A nested worktree makes tree-scanning guard tests fail in the main checkout
  (`test_lockdown.py` sees a stale placeholder under `.wt/`) — fixed by #61 (guards read
  tracked files only).
- CI failing while local passes (or the reverse) has twice been the same story: unpinned
  deps (fixed by the lockfiles) or the developer's `.env` (#58, fixed by #61). Check the
  environment before the code.
- **A fix round gets a verification pass of its own** — a fresh agent re-runs every original
  probe against the final head and reads the fix diff for what it broke. It found NEW
  defects both times it mattered: #63's move to `to_thread` opened two cancel-path gaps (a
  run left `running` when the client vanished during the opening write; a dropped late write
  nobody logged). A fix that moves work between the loop and a thread must pin its
  interleavings.
- **Wait for both axes, then send ONE consolidated round.** Two partial rounds cost the
  implementer two context switches and two suite runs for nothing.
- **A security fix round is checked in BOTH directions.** #56's last round closed more than
  asked; the verifier reconstructed the exact argv every server sender puts on the wire and
  ran it through BOTH policies with a normal laptop's grants (all passed; Claude Code needs
  `claude_code`, not `run_code`). "Nothing forbidden gets through" and "nothing the phone
  sends is blocked" are separate claims with separate evidence.
- **An implementer's declared follow-up that contradicts an acceptance criterion is a
  must-fix, not a follow-up.** #25's criterion said "interpreters refused"; the ported
  allow-list kept `python`/`node` and the PR listed it under Follow-ups → `--grant run_code`.
  The same rule closed the `.git` hook gap the implementer flagged itself — the most useful
  line in its report.
- **Resume the ORIGINAL implementer for fix rounds** (SendMessage by agent id): it kept the
  design in its head through three rounds on #25 and three on #30; a fresh agent would have
  re-read a 2700-line file each time.
- **Reviewers need the same filesystem rules as implementers.** One created and removed
  `C:\zzroot` at the drive root for a junction probe — say "temp dirs only under `%TEMP%`".
  And `ls --time-style=+%H:%M` prints no date: a file "modified at 14:11" was October's.
  Check full timestamps before raising an alarm about the owner's `~/.jarvis`.
- **Merging from the main checkout:** `gh pr merge --delete-branch` cannot delete a local
  branch checked out in a worktree AND leaves the remote branch — delete the remote
  explicitly (`git push origin --delete`), then the junction (`cmd //c rmdir`, after checking
  the reparse-point bit), then `git worktree remove`, then `git branch -D`, then pull.
- **Parallel implementers in one single file** (the laptop agent): assign regions, require
  "one contiguous block at the END of the dispatcher / arg parser", give shared fixtures
  their own files (`tests/<area>_fixtures.py`) and give `tests/conftest.py` to exactly one
  ticket. The smaller ticket merges first; the larger one merges `origin/main` once before
  its PR.
- **A MSYS path trap:** in Git Bash a grep pattern starting with `/` is rewritten into a
  Windows path (`/api/v1|…` became `C:/Program Files/Git/api/v1|…`). Set
  `MSYS_NO_PATHCONV=1`. PowerShell `-LiteralPath` is easy to mistype; a failed `Test-Path`
  then skips the junction creation silently — verify the reparse-point bit after.

---

## Agent skills

### Issue tracker

Issues, specs and tickets for this repo live as GitHub issues (via the `gh` CLI). See `docs/agents/issue-tracker.md`.

### Triage labels

Default vocabulary: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `CONTEXT.md` + `docs/adr/` at the repo root. See `docs/agents/domain.md`.
