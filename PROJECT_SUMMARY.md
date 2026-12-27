# JARVIS — Neo DevPilot Agent

### Your entire development machine, autonomously driven by AI agents — from your phone.

| | |
|---|---|
| **Author** | Avanish Upadhyay |
| **Role** | Software Engineering Intern, Prossima Technologies — sole engineer, end to end |
| **Timeline** | March 25 → July 9, 2026 (~3.5 months: architecture → build → security hardening → production deploy) |
| **Stack** | Python 3.12 · FastAPI · WebSockets/SSE · React Native (Expo, TypeScript) · Node.js/Express · Docker · Render CI/CD · SQLite · Redis + pgvector · pytest |
| **Scale** | ~50,000 LOC across 4 deployables · ~170 API endpoints · 18 agent tools · 16 LLM providers / 151 models · 9 app screens |
| **Personal contribution** | 38/42 commits · **+111,230 / −38,847 lines authored** · architecture, code, tests, security, docs, deployment |

---

## 1. What JARVIS Is

JARVIS is a **production-deployed autonomous developer-assistant platform**. You type a natural-language intent on your phone —

> *"Run the test suite on my laptop and tell me which tests are failing and why"*

— and an AI agent **plans the work as a sequence of tool calls, executes it on your laptop (or in the cloud), streams its reasoning back to you live**, and reports the result. Alongside its own agent, it orchestrates third-party AI agents (Claude Code, Jules, GitHub Copilot) on your machine, and it runs on a **self-built LLM routing layer** that gives it access to ~151 models across 16 providers on free tiers — so the whole product runs at near-zero infrastructure cost.

It is four cooperating deployables, all built and wired together by me:

```
┌──────────────────┐  HTTPS + SSE   ┌──────────────────────┐  WSS + HMAC-SHA256  ┌──────────────────────┐
│   MOBILE APP     │ ─────────────► │    JARVIS BACKEND     │ ◄─────────────────► │   LAPTOP AGENT       │
│  React Native    │ ◄───────────── │   FastAPI (Render)    │   bidirectional     │  Python daemon       │
│  Expo (iOS/And/  │  live agent    │  ~170 endpoints       │  command/results    │  (auto-installer)    │
│   Web) 9 screens │  streaming     │  agent kernel + tools │  capability-scoped  │  executes on device  │
└──────────────────┘                └──────────┬───────────┘                     └──────────────────────┘
                                               │ OpenAI-compatible API
                                               ▼
                                    ┌──────────────────────┐
                                    │   FreeLLM ROUTER     │
                                    │  16 providers        │
                                    │  151 models catalog  │
                                    │  key mgmt + failover │
                                    └──────────────────────┘
```

---

## 2. The Problem

Every developer knows the moment: you're away from your desk and you need to check a build, restart a service, commit a fix, run tests, or open a project for a teammate. Remote-desktop apps are unusable on a phone screen, and raw SSH apps give you no intelligence — just a terminal where one typo can be catastrophic.

JARVIS answers a different question: **what if your laptop had an agent you could brief from your phone?** One that plans multi-step work, uses real tools (shell, git, files, Docker, VS Code), knows the difference between a safe command and a destructive one, streams its reasoning so you can watch it think, and — critically — **treats its own LLM-generated commands as untrusted input**.

---

## 3. What I Built — Component by Component

### 3.1 The Agent Kernel (the brain) — `src/jarvis/agent/` (~2,750 LOC)

The core of the product is a dual-pattern agent engine I designed so both paths converge on a single, audited execution gate:

- **Plan-and-Execute (OODA loop)** — `planner.py` prompts the LLM with the full tool catalog to emit a structured JSON plan (`{reasoning, steps[{tool, params, risk}]}`), parsed into typed `Plan`/`PlanStep` dataclasses with risk levels (LOW → CRITICAL) and per-step failure strategies (abort / continue / retry-with-backoff / **self-heal-then-retry**). Includes a rule-based fallback planner so core commands work even with no LLM configured. Includes an approval gate (DRY_RUN / CONFIRM / STRICT modes) that **fails closed** — a high-risk step without an approval callback is refused, never executed.
- **ReAct loop** — `react_loop.py` drives the iterative reason → act → observe cycle with async-generator streaming (`thinking | tool_call | tool_result | final_answer` events). It prefers **native OpenAI-style function calling** when the provider supports it and degrades gracefully to a JSON-in-text protocol when it doesn't. This is the loop that powers the phone's live agent view over SSE.
- **Typed protocol parser** — `types.py` parses every LLM response exactly once into a **tagged union**: `AgentMessage = ToolCall | FinalAnswer | Malformed`, with `assert_never` exhaustiveness checking. Malformed output isn't dropped — it's **fed back to the model as a corrective observation** (with a 2-streak circuit breaker). This design eliminated an entire class of regex-parsing bugs.
- **Multi-model pipeline** — `pipeline.py`, an orchestrator that can run UNDERSTAND → PLAN → IMPLEMENT phases on different model tiers, kept as dormant infrastructure behind a feature flag.

### 3.2 The Tool System — 18 registered tools — `src/jarvis/tools/` (~3,700 LOC)

A `BaseTool` / `ToolResult` / `ToolRegistry` framework where LLM function-calling schemas are **auto-generated from tool definitions** (no hand-maintained descriptions to drift). `ToolResult` is internally a success/failure **sum type** (`error is None ⇔ success`), so failures are values, not exceptions.

Tools span local and remote execution:

| Domain | Tools |
|---|---|
| Shell | `run_command` (allowlisted, argv-parsed), `run_paired_command` (on the paired laptop) |
| Files | `read_file`, `write_file`, `list_directory` + paired equivalents (workspace-root-scoped, system paths blocked) |
| Git | `git` — status/diff/log/commit/push/pull workflows |
| DevOps | `docker` (containers/images), `process` (list/kill by name or port), `system_info`, `read_logs` |
| IDE | `vscode` — open files/folders in VS Code or Cursor, resolve editor binaries cross-platform |
| Telemetry | `paired_system_info` — CPU/memory/disk/top-processes from the laptop with **zero shell execution** |
| AI | `code_review` (scored, severity-tagged), `generate_code`, `explain_command` |

### 3.3 Security Engineering — the part I'm proudest of — `src/jarvis/security/`, `agent/invoker.py`

The hardest design constraint in any LLM agent: **the model's output is untrusted input**. I built a defense-in-depth stack around that premise:

- **Parse-based command policy** (`security/command_policy.py`) — not regex blocklists. It parses every agent-proposed command into argv (Windows-aware), rejects *all* shell metacharacters with model-actionable error messages, enforces a strict **allowlist** of binaries, and *never* allowlists interpreters (powershell/bash/cmd/wmic) — because "a shell for the model is a bypass of the entire policy." Even the one supported pattern (`cd <dir> && <cmd>`) is extracted into a *structured cwd field that is itself screened* — my own tests caught an injection attempt via `cd a&b` during development.
- **Two-tier trust** — agent-generated commands get the strict policy above; human-typed commands from the phone keep real terminal semantics with only a catastrophic-typo guard (`rm -rf /`, `format c:`, fork bombs).
- **ToolInvoker — the single gate** (`agent/invoker.py`) — every tool call from every code path (ReAct, Executor, Pipeline) flows through one function: schema validation → pairing/capability authorization → CRITICAL-risk refusal → hard timeout → audit log → `ToolResult` value. **No exception ever crosses it.** This is the "make illegal states unrepresentable" principle applied to an entire execution layer.
- **Capability-scoped pairing** — a paired laptop grants explicit capabilities (`shell`, `read_fs`, `write_fs`, `git`); tools check the *parsed* decision, not raw strings.
- **Transport security** — every WebSocket message between cloud and laptop is **HMAC-SHA256 signed with 30-second replay tolerance**; short-lived session tokens bound to pairing codes (deliberately not JWT).
- **Append-only audit log** — `tool_exec` / `tool_denied` events with risk level, denial reason, and pairing code (JSONL, verified in production).
- **API hardening** — `secrets.compare_digest` key comparison, fail-closed mode via `JARVIS_REQUIRE_API_KEY`, rate limiting middleware.

This pass added **62 boundary/security tests** covering injection-via-cwd, quote breakouts, allowlist bypasses, and chained-command rejection.

### 3.4 Device Pairing & Remote Execution — `src/jarvis/devices/` (~2,700 LOC), `agent-installer/`

The full pairing lifecycle: phone mints a 6-char pairing code (300s TTL) → laptop agent (a lightweight Python daemon with a one-click `install.bat` for non-technical users) connects out via **WSS** to `/api/v1/ws/agents/{code}` → registers hostname/platform/capabilities → receives an HMAC secret and scoped capabilities → the backend relays phone commands to the laptop and streams results back. Beyond the happy path I built: a **device registry with heartbeats**, a **task distributor with load-balancing strategies** for multiple laptops, reconnect with backoff, per-device rotating tokens, and a Universal Controller with **SSH and Wake-on-LAN fallbacks**. The agent handles cross-platform execution (Windows `findstr` vs grep, path guards like `C:\windows`, timeouts) and dispatches 9 message types including file read/write/search and telemetry.

### 3.5 External Agent Orchestration — `api/v1/mobile/external_agents.py`

JARVIS doesn't just *be* an agent — it **drives other agents** on your laptop:

- **Claude Code**: runs `claude -p --output-format stream-json` remotely via the pairing channel and relays parsed events to the phone as SSE — including surfacing non-JSON pre-stream failures (e.g., workspace trust warnings) as *actionable error events* instead of silently swallowing them.
- **Jules**: dispatches work by creating GitHub issues via `gh`; I made the dispatch resilient to GitHub's collaborator-assignment restriction (graceful retry without assignee + remediation guidance).
- **GitHub Copilot**: integrated at the LLM-provider layer (client + CLI provider) and in the app's IDE screen.

### 3.6 LLM Layer + FreeLLM Router — `src/jarvis/llm/`, `freellmapi/`

- **Provider abstraction** (`llm/client.py`): an ABC with `chat`, `chat_stream`, `list_models`, and `chat_with_tools` returning typed `LLMResponse`/`ToolCallPayload`; native tool-calling in the default provider with one-shot degrade-to-text when a rotated model rejects `tools`. Providers: **FreeLLM** (default), **Ollama** (local), **Copilot/Copilot CLI**. Hot-reloadable runtime config (`~/.jarvis/llm_runtime.json`) so providers/keys change without restart.
- **The router**: I integrated, configured, and production-hardened an MIT-licensed open-source OpenAI-compatible router (tashfeenahmed/freellmapi — credited; not written from scratch) and built the deployment, unified key management (AES-256-GCM-encrypted upstream keys, static key seeding for Render's ephemeral filesystems), failover-chain logic, and the backend client around it. Result: **one endpoint, 16 free providers (Google, Groq, Cerebras, SambaNova, NVIDIA NIM, Mistral, OpenRouter, GitHub Models, Cohere, Cloudflare, Zhipu, HuggingFace…), ~151 cataloged models, ~1B+ free tokens/month**, plus its own React admin dashboard and 23 test files. Fixes I shipped on top: treating upstream 401/403 as retryable to skip dead providers, and permanent static-key seeding.

### 3.7 The Mobile App — `Frontend/` (React Native + Expo 54, TypeScript, ~8,100 LOC)

A cross-platform (iOS/Android/Web) client with 9 screens: a **JARVIS chat tab** with live agent streaming, a **Cursor-like IDE screen** (editor + terminal output + Copilot panel — the largest screen at ~1,800 LOC), a **workspace file browser/editor**, mission control, device pairing, analytics, and settings (backend URL, pairing code, API key in secure storage). The interesting engineering: React Native has no `fetch` ReadableStream, so I implemented **SSE over XHR** to stream agent reasoning, tool calls, and Claude Code events live to the phone. Shipped as an installable APK via EAS.

### 3.8 Platform Services — `memory/`, `self_heal/`, `workflows/`, `observability/`, `ide/`, `events/`

- **Memory** (~1,900 LOC): unified facade over Redis (short-term) + PostgreSQL/pgvector (long-term, Ollama embeddings) — the agent retrieves relevant past patterns and error fixes before planning, and stores successful executions to learn from.
- **Self-heal engine** (~2,600 LOC): monitors (disk, port, process, dependency) + resolvers (port-free, cleanup, dependency-install, restart) — and wired into the *plan executor itself*: a failed step with `on_error=SELF_HEAL` triggers `auto_resolve()` then retries.
- **Workflow engine** (~2,300 LOC): YAML/JSON workflows with schedule / file-watch / **webhook** triggers, validation, templates, and an AI endpoint that *generates* workflows from a description.
- **Observability** (~1,100 LOC): thread-safe counters/gauges/histograms with **Prometheus-format export**, OpenTelemetry-style span tracing, and aggregated dashboards — exposed through 15 routes including readiness/liveness probes.
- **IDE adapters** (~1,500 LOC): unified interface over VS Code and Cursor (auto-detected) for workspace, diagnostics, edits, and command execution.
- **Event bus**: Kafka pub/sub with ~15 typed topics (`jarvis.agent.*`, `jarvis.workflow.*`, `jarvis.system.*`).

### 3.9 Deployment & CI/CD

Backend ships as a hardened Docker image (python:3.12-slim, **non-root user**, `$PORT`-aware) to **Render** (primary, live at production), with Railway and Fly.io configs and **GitHub Actions auto-deploy on push to main** for both Render hooks and Fly. The router and app have their own build pipelines (Docker multi-stage; EAS APK).

### 3.10 Testing & Engineering Practice

- **10 pytest suites** (protocol, command policy, tool invoker, API, devices, workflows, self-heal, observability, IDE, core) — **134 passing**; the security hardening pass alone added 62 boundary tests.
- **Parse-don't-validate architecture** across the boundary layer: tagged unions, sum-typed results, exhaustiveness checks, errors-as-values — borrowed from the best of TypeScript/Rust thinking and applied to Python.
- A full correctness sweep converting naive UTC clocks to timezone-aware datetimes across every serializing module.
- Deadlock hunt in the metrics registry: `Histogram.to_dict()` nested a non-reentrant `threading.Lock` through its parent — the observability endpoint **hung for every caller since it was written**; fixed with `RLock` and verified live.
- Honest tech-debt ledger kept in `AGENTS.md` (33 legacy tests reference pre-refactor internal APIs and are queued for repair; dormant pipeline orchestrator; one unwired legacy router) — I'd rather ship with a known, documented debt list than pretend it's clean.

---

## 4. Hard Problems I Solved (the war stories)

These are the bugs and design fights that taught me the most — each found, root-caused, fixed, and regression-tested by me:

1. **Command injection through a "safe" pattern.** My command policy allowed `cd <dir> && <cmd>`. My own boundary test showed `cd a&b` smuggled a second command through the path. Fix: extract `cd` into a structured, screened `cwd` field — the only string ever sent to the shell is a canonically rebuilt one.
2. **The metrics deadlock.** `/api/v1/observability/metrics` hung forever — for everyone — because a histogram's serialization re-entered a held lock. Found by reading, fixed with `RLock`, verified against the live endpoint.
3. **"Open Folder" silently did nothing.** The planner lowercased the whole intent (corrupting `C:\` paths) and left the keyword "folder" inside the extracted path, so `Path.resolve()` looked in the wrong place and the tool reported "not found." Rewrote path extraction to preserve original case/spacing, strip keywords structurally, and pass new-window flags.
4. **Config layering that ate the .env.** `~/.jarvis/llm_runtime.json` silently overrode `.env`, pointing the LLM at a dead LAN IP. Root-caused the precedence chain (defaults → .env → runtime JSON wins) and repointed to the production router.
5. **Claude Code running with no tools.** The CLI's "workspace has not been trusted" warning was a non-JSON line that my stream parser skipped — so Claude silently produced nothing. Fixed both the trust config and, more importantly, the parser: pre-stream warnings now surface as explicit SSE errors with remediation, for every workspace.
6. **GitHub's collaborator rule breaking agent dispatch.** `gh issue create --assignee jules` fails unless `jules` is a collaborator — which broke every Jules dispatch. Built OS-aware command construction with graceful fallback to unassigned issues plus remediation guidance.
7. **Render free-tier ephemeral filesystems** wiping API keys on every deploy — solved with static-key seeding and encrypted upstream-key storage.
8. **Windows is not POSIX.** `shell=True` subprocesses, `code.cmd` resolution, `where` vs `Get-Command`, PATH augmentation retries, backslash-surviving argv parsing — the whole stack now execs parsed argv with `shutil.which` resolution, no shell anywhere in the agent path.

---

## 5. Timeline of the Build

| Phase | Dates | What happened |
|---|---|---|
| **Genesis** | Mar 25 – Apr 14 | Core concept committed ("Neo — A Jarvis DevPilot Agent"); agent skeleton working end-to-end |
| **Agent comes alive** | May 19 – 30 | ReAct agent operational; production-readiness pass; Gemini provider; GitHub Actions CI; deploy docs |
| **Free-LLM era** | May 31 – Jun 28 | FreeLLM router integrated (backend + frontend UI); multi-modal pipelines; production hardening of the router; static API keys for Render; agent harness + workspace context |
| **Multi-agent + ship** | Jul 3 – 9 | Claude Code & Jules orchestration; Render deploy fixes; collapsible formatted responses; **v1.0** |
| **Security hardening** (post-v1.0, in working tree) | Jul+ | The full "parse, don't validate" refactor: typed protocol parser, command policy, ToolInvoker gate, 62 boundary tests, deadlock fix, timezone sweep |

Development itself was AI-assisted — parts were built through my own agent pipeline (Jules authored 4 PRs), which means the project is also a **dogfooding story**: the tool was used to build the tool.

---

## 6. By the Numbers

| Metric | Value |
|---|---|
| Total codebase | ~50,600 LOC (Python ~32,800 · TypeScript ~17,700) |
| My authored diff | **+111,230 / −38,847 lines** across 38 commits |
| Backend API surface | ~170 endpoints (REST + 4 WebSocket + 4 SSE) across 23 routers |
| Registered agent tools | 18, with auto-generated LLM schemas |
| LLM providers / models | 16 providers · 151-model catalog · native tool-calling + degrade-to-text |
| Backend modules | 17 subpackages (agent, security, devices, tools, memory, self-heal, workflows, observability, ide, events…) |
| Mobile app | 9 screens · ~8,100 LOC · SSE-over-XHR streaming · EAS APK |
| Tests | 10 suites, 134 passing (62 added in the security pass) |
| Deployment targets | Render (live) + Railway + Fly.io, auto-deploy CI |
| Security | HMAC-signed WSS, capability scopes, parse-based command allowlist, single invoker gate, audit log |

---

## 7. What This Project Demonstrates

- **System design**: a 4-service distributed system (mobile ↔ cloud ↔ device ↔ LLM-fabric) with real protocol choices (SSE vs WebSocket vs REST) and honest tradeoffs.
- **Production engineering**: Docker, CI/CD, health/readiness probes, Prometheus metrics, structured audit logs, rate limiting, fail-closed auth modes, deployment on free-tier cloud with its real constraints (ephemeral disks, cold starts, dead upstreams).
- **Security thinking under novelty**: treating LLM output as hostile input is a 2026-grade problem, and this project has a coherent, tested answer to it — not a blocklist, a parsing discipline.
- **Debugging craft**: a deadlock that hung an endpoint for everyone, config-layering ghosts, stream-parser blind spots, Windows/POSIX divergence — all root-caused, not papered over.
- **Product sense**: pairing codes that expire, installers for non-technical users, error messages that tell the model *and* the human what to do next, and a debt ledger kept in the open.
- **Judgment about scope**: knowing which subsystem to build deeply (agent kernel, security, pairing) and which to integrate and harden rather than rewrite (the LLM router) — and saying so plainly.

---

## 8. Run It

```bash
# Backend
pip install -e . && python run.py            # http://localhost:8000  (/health)

# Mobile app
cd Frontend && npm install && npx expo start  # iOS / Android / Web

# Laptop agent (any machine you want to control)
cd agent-installer && install.bat             # then run the desktop shortcut

# Tests
python -m pytest tests/ -q
```

---

*Attribution, for the record: `freellmapi/` is a vendored MIT-licensed open-source project (github.com/tashfeenahmed/freellmapi) that I integrated, configured, secured, and deployed — the surrounding client, failover, key-management, and deployment work is mine. Everything under `src/jarvis/`, `Frontend/`, and `agent-installer/` is my work, with 4 PRs authored by Jules through my own agent pipeline as part of dogfooding it.*
