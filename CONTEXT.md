# CONTEXT — Neo DevPilot domain glossary

Vocabulary that tickets, tests, UI copy and code should share. When a term exists
here, use it rather than a synonym. Add terms when a decision resolves one.

## The pieces

- **Backend** (a.k.a. server) — the FastAPI service on Render. The Phone app talks
  to it over HTTP/SSE; the Laptop Agent talks to it over a WebSocket.
- **Phone app** — the Expo/React Native client (Android first). Screens: Chat, IDE,
  Files, Mission, Settings, Pairing.
- **Laptop Agent** — the single-file Python script (`agent-installer/jarvis_agent.py`)
  running on a paired Windows laptop. It executes what the Backend relays and must stay
  self-contained (only `websockets` and `psutil`).
- **Router** (FreeLLM router, `freellmapi/`) — the vendored OpenAI-compatible
  multi-provider LLM proxy. A separate deployable from the Backend.
- **Device** — one paired laptop, identified by its **Device id**.
- **Device id** — the stable public identifier of a Device. Historically called
  "pairing code" in code and stored in `~/.jarvis/pairing_code`; it is NOT a pairing code.
- **Device token** — the 256-bit secret a Laptop Agent presents when it connects. Stored
  hashed on the Backend. Proves the laptop is the Device that enrolled.
- **Pairing code** — a short-lived (5 min), single-use code shown on the laptop and
  exchanged for a Phone session after **Laptop consent**. Distinct from the Device id.
- **Laptop consent** — the laptop user's explicit yes/no on a pairing request or a new
  approved root.
- **Phone session** — the revocable per-phone credential bound to exactly one Device,
  issued after a successful pairing. Stored hashed on the Backend, in SecureStore on the
  phone.
- **Admin key** — the owner's credential, and the only thing that authorizes owner-only
  actions (changing the Backend's LLM key; on the Router, every `/api/*` route and the whole
  dashboard). The one public `/api` route is the `/api/ping` liveness probe. `/v1/*` is the
  proxy surface, not the admin surface: it never takes the Admin key. On the Backend it is
  the env var `JARVIS_API_KEY`, sent by the Phone app as the `X-API-Key` header and by the
  Laptop Agent as the same header on its WebSocket (never in the URL); on the Router it is
  the env var `FREELLM_ADMIN_KEY`, sent as a bearer token. Surrounding whitespace
  is never part of it: a whitespace-only value is "not configured", and owner-only routes then
  fail closed (503) rather than run open. It is never the FreeLLM key — a Router whose two
  values are equal refuses its Admin key the same way — and it is not a proxy credential.
- **FreeLLM key** — the Router's own `freellmapi-…` bearer key, which the Backend presents
  to the Router (`JARVIS_FREELLM_API_KEY`). A secret the owner protects, not a credential
  for owner-only routes: it unlocks nothing by itself.
- **Workspace** — a folder on the laptop the user opened (IDE / Files). It must sit
  inside an **Approved root**.
- **Approved root** — a directory the laptop user granted the Laptop Agent permission to
  operate within. The containment boundary for every file operation and command cwd.
  Kept, with the **Grants**, in `~/.jarvis/approved_roots.json`; edited only with
  `jarvis_agent.py --allow <dir>` / `--disallow <dir>` / `--list-roots`. A laptop operates
  only on paths in its own grammar, and the agent's own directory (`~/.jarvis`) is outside
  every root, whatever the file says.
- **Grant** — an action the laptop user allows the Laptop Agent to perform. Every message
  type is granted until revoked (`--revoke file_write`); `manual_terminal`, `run_code`,
  `claude_code` and `github_cli` are granted only on request (`--grant`). Refused with
  `grant_required` and the exact command to run. `--allow <dir>` alone lets the model run
  NO code. `--grant run_code` lets it run code as your user — approved roots confine file
  operations, not code; the revision-bound approval flow (#34) is the intended gate.

## Talking to the laptop

- **Protocol** — the WebSocket message protocol between Backend and Laptop Agent, versioned
  by `protocol_version`. Both sides must negotiate a supported version at `register`.
  Protocol 4: every command names its **origin**, and every frame is signed **and**
  sequenced — a signed frame without a `seq` is refused.
- **Session secret** — the per-registration HMAC key the Backend issues in `registered`.
  After that every **frame**, in both directions, is **signed** with it and carries `seq`,
  a per-direction **sequence number**. A frame that is unsigned, tampered, replayed (its
  `seq` does not advance), carries no `seq` at all, or is outside the timestamp window is
  refused on both sides; the last is the typed error `clock_skew`. The handshake frames —
  `register`, `registered`, `registration_denied` — are the only unsigned ones.
- **Capabilities** — the message types an agent handles and the Backend may send to it.
  Negotiated at registration; enforced on both ends. An agent declares its granted message
  types, so a revoked one is refused by the Backend before it reaches the laptop.
- **Typed error** — how the Backend and the Laptop Agent refuse each other: a value with
  `success: false`, a machine-readable `error_type` (`reason` on a `registration_denied`)
  and a human-readable `error`. Never a bare string, and never a timeout standing in for a
  refusal. The laptop's own refusals include `workspace_not_approved`, `grant_required` and
  `protected_path`.
- **Manual terminal** (human channel) — commands typed by the phone user in the IDE
  terminal. Shell semantics, typo-guarded, granted separately on the laptop. On the wire:
  `command` (the user's line, as typed) + `origin: "human"`; logged on the laptop as
  `origin: human`.
- **Agent channel** — commands issued by an agent path rather than typed by a human.
  Executed argv-only under the **Command policy**. On the wire: `argv` + `origin: "agent"`,
  with an absolute `cwd` inside an approved root; free text for the program (a prompt, an
  issue body) travels in `stdin`, never in the command line. The two channels never mix: a
  shell string on the agent channel, or argv on the manual terminal, is refused.
- **Command policy** — the allowlist policy for agent-channel commands
  (`security/command_policy.py`), applied on the server and re-checked on the laptop. It
  admits a program by its bare name only, and splits what it admits in two: programs that
  treat their arguments as data, and **code runners** (interpreters, package managers,
  build tools, containers, test runners, config-loading tools, `env`) that execute code or
  commands through theirs — refused with `grant_required` until the laptop user grants
  `run_code`. For `git` it also refuses the arguments through which git runs a program, goes
  to another repository, or reads a file of the model's as its own (`git config` only reads;
  `--template`, `--upload-pack`, `submodule update`, `bisect run`, `rebase --exec`, an
  `ext::` URL); for the other programs, the options that make them run code or take their
  settings from a file (`find -exec`, `curl -K`, `code --install-extension`). And no command
  on the agent channel names a path in **Git's directory** — as an argument or as its cwd.
- **Git's directory** — `.git`, at any depth, and the `.git` file of a linked work tree;
  inside an approved root, and still not the agent's to change: `git` is allow-listed and
  runs what it finds there (a hook on the next commit, an alias, a filter — for the laptop
  user as well). A write is refused with `protected_path`, by the name and by where the path
  really leads (a link into it, Windows' 8.3 name `GIT~1`), and so is a write below any
  directory that holds git's HEAD, objects and refs, whatever it is called. `.git/config` is
  not read either (a remote URL can carry a credential); other reads are. The manual terminal
  is not affected.
- **Audit trail** — `~/.jarvis/audit.log` on the laptop: one JSON line for every command
  run, every command refused and every file operation refused, a command with its origin
  (`agent` or `human`). It says what ran and never a credential: every value is masked on
  the way in.
- **Request id** — the server-minted correlation id on every command. The laptop dedupes
  on it: a repeated id never runs twice; it is answered with the first outcome (or the
  typed error `duplicate` when that outcome was not kept).
- **ToolInvoker** — the single gate every tool call passes through (schema →
  authorization → risk → timeout → audit).

## Coding runs

- **Agent path** — **ReAct** (server-side loop over Router models using paired tools) or
  **Claude Code** (delegates to the `claude` CLI on the laptop). **Jules** is dispatch-only
  (opens a GitHub issue) and is not a coding-run path.
- **Run** (coding run) — one delegated change: intent → work in a **Run worktree** →
  **Proposal** → **Approval** → tests (**Repair** ≤ 2) → **Commit** decision → **Push**
  decision. Identified by a **Run id**; every step is an ordered **Event**.
- **Run worktree** — a disposable git worktree + branch (`jarvis/run-<id>`) at the
  **Base revision** where a Run stages its edits. A Run never edits the user's working tree.
- **Base revision** — the commit the Run worktree was created from.
- **Proposal** — the patch (diff) + base revision + intended commands that a Run offers
  for approval.
- **Patch hash** — SHA-256 of the proposal patch. Together with the base revision it is
  what an **Approval** is bound to; a changed patch makes the approval stale.
- **Approval** — the phone user's approve / reject decision on a Proposal. Required for
  both agent paths. Rejection changes nothing in the user's tree.
- **Repair** — one re-attempt after feeding failed test output back to the model. At most
  two per Run.
- **Receipt** — what actually ran on the laptop for a Run: command, cwd, exit status,
  duration.
- **Undo** — reverting a Run's commit (before push) or removing its worktree.
- **Run status** — `pending` (opened, nothing recorded yet) → `running` (one
  stream is recording into it) → `completed` | `failed`. One stream records a
  Run, and its Event log is written once.
- **Run retention** — how long a Run is kept after the last thing that happened
  to it (`JARVIS_RUN_RETENTION_DAYS`, 30 by default), then deleted together with
  its Events, Approvals and Receipts. The clock is the last change, not the
  status: a Run that is still moving is never pruned, and one that stopped
  without finishing — never started, or its stream died — is pruned whatever
  its status says.

## LLM

- **Model catalog** — the models the Router lists as enabled. A **verified** model also
  passed a recent probe. The two are shown separately.
- **Partial-stream failure** — an upstream failure after the first token. Surfaced
  explicitly; never a silent truncation.
