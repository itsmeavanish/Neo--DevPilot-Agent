# JARVIS - Remote Dev Control

Control your laptop from your phone with AI assistance.

The phone app and the laptop agent both connect to a hosted backend,
`https://neo-api-oths.onrender.com`; they never talk to each other
directly. See [SETUP_GUIDE.txt](SETUP_GUIDE.txt) for the end-to-end
setup and [DEPLOYMENT.md](DEPLOYMENT.md) for hosting and deploys.

## Toolchain

| Component        | Version              | Pinned by                                                                     |
| ---------------- | -------------------- | ----------------------------------------------------------------------------- |
| Python (Backend) | 3.12 baseline        | `requires-python` in `pyproject.toml`; `python:3.12-slim` in both Dockerfiles |
| Python packages  | exact, hash-verified | `requirements.lock` (runtime), `requirements-dev.lock` (runtime + dev tools)  |
| Build backend    | setuptools 84.2.1    | `[build-system]` in `pyproject.toml`                                          |
| Node (Phone app) | 24.x                 | `Frontend/.nvmrc`; `engines` in `Frontend/package.json`                       |

CI, the deploy gate and both Docker images install from the lock files, so every
environment gets identical package versions. Installing without them
(`pip install -e ".[dev]"`) resolves whatever is newest that day, which is how
CI and a dev machine ended up on different FastAPI versions.

### Install the Backend's dependencies

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install --require-hashes -r requirements-dev.lock   # runtime + dev tools
pip install --no-deps -e .
```

Production images install `requirements.lock` only.

### Regenerate the lock files

After changing `dependencies` in `pyproject.toml` (requires [uv](https://docs.astral.sh/uv/)),
run both commands **in this order** — the second is constrained by the first, so
runtime versions can never differ between CI and production:

```bash
uv pip compile pyproject.toml --universal --generate-hashes -o requirements.lock
uv pip compile pyproject.toml --extra dev --universal --generate-hashes -c requirements.lock -o requirements-dev.lock
```

`--universal` makes one lock serve every platform and Python 3.12+ through
environment markers, and `--generate-hashes` lets `--require-hashes` verify
every download. The build backend (setuptools) is pinned separately in
`[build-system]`; bump it deliberately, like the locks.

## Quick Start

### 1. Connect a Laptop

Hand the `agent-installer/` folder to the laptop's user. They run
`install.bat` once: it installs the agent into `%USERPROFILE%\.jarvis`
and registers a logon task that keeps it running. The laptop's
**device id** (6 characters) is saved in `%USERPROFILE%\.jarvis\pairing_code`
(the agent currently labels it "YOUR PAIRING CODE"; the label is being
renamed). It connects to the hosted backend by default. To point it
at a different server, pass the URL: `install.bat http://<host>:8000`.

The agent works only inside folders its user has approved, and only for
actions they have granted. Nothing is approved after install, so the
phone's first file request is refused with the exact command to run; until
then the laptop answers only `ping` and telemetry, which touch no file and
run no command. On the laptop, with the agent's own Python:

```bat
:: Approve a folder: the phone's Files and IDE work inside it.
"%USERPROFILE%\.jarvis\venv\Scripts\python.exe" "%USERPROFILE%\.jarvis\jarvis_agent.py" --allow "C:\path\to\project"

:: Let the model run code there. `--allow <dir>` alone lets the model run
:: NO code. `--grant run_code` lets it run code as your user — approved
:: roots confine file operations, not code; the revision-bound approval
:: flow (#34) is the intended gate.
"%USERPROFILE%\.jarvis\venv\Scripts\python.exe" "%USERPROFILE%\.jarvis\jarvis_agent.py" --grant run_code

:: Allow the phone's manual terminal. The app's Terminal, its Git screen and
:: "Open in VS Code / Cursor" all send shell commands as typed, and each
:: needs this grant; until it is given they are refused with this command.
"%USERPROFILE%\.jarvis\venv\Scripts\python.exe" "%USERPROFILE%\.jarvis\jarvis_agent.py" --grant manual_terminal

:: A coding session from the phone, in one line: the project, code, the
:: terminal and the Claude Code CLI. Every flag may be given more than once.
"%USERPROFILE%\.jarvis\venv\Scripts\python.exe" "%USERPROFILE%\.jarvis\jarvis_agent.py" --allow "C:\path\to\project" --grant run_code --grant manual_terminal --grant claude_code
```

`--allow` takes an existing folder and fails (exit 1) on one that is missing
or is a file; `--list-roots` shows what is approved; `--disallow <dir>` and
`--revoke <name>` take it back. The Claude Code and GitHub CLIs each need their own grant:
`--grant claude_code`, `--grant github_cli`. Inside an approved root, one
place stays closed to the agent whatever the roots say: git's own directory
(`.git`), where `git` — allow-listed — finds the hooks and settings it runs.
A write there is refused with `protected_path`, and so is a command that
names it (`curl -o .git/hooks/x`). Nor is a file of the model's taken as a
program's own settings: `git config` only reads, and `git init
--template=<dir>`, `find -exec`, `curl -K` and `code --install-extension`
are refused. Every command the laptop runs,
and every refusal — of a command or of a file operation — is written to
`%USERPROFILE%\.jarvis\audit.log`: commands with their origin (`agent` or
`human`), and any credential in them masked.

**Upgrading from an agent before `run_code`:** `python`, `node`, `npm`,
`pip`, `docker`, the test runners and the rest of that family used to run on
an approved root alone. They are refused with `grant_required` until the
laptop user runs `--grant run_code`.

### 2. Run the Phone App

Node 24 (see [Toolchain](#toolchain); with nvm: `nvm use`).

`cd Frontend`
`npm install`
`npx expo start`

Enter the laptop's device id. The app also connects to the
hosted backend by default; its Server URL can be changed in the app.

### 3. Run Your Own Backend (optional)

Python 3.12+; dependencies come from the lock files (see [Toolchain](#toolchain)):

`pip install --require-hashes -r requirements-dev.lock`
`pip install --no-deps -e .`
`python run.py`

The default backend URL is defined once per platform, and
`tests/test_server_urls.py` fails if the three ever disagree:

- `agent-installer/jarvis_agent.py` → default `JARVIS_SERVER` (or set
  `JARVIS_SERVER` in `%USERPROFILE%\.jarvis\config.env`)
- `agent-installer/install.bat` → `SERVER_URL`
- `Frontend/lib/config.ts` → `DEFAULT_BACKEND_URL`

## Features

| Feature          | Description                                             |
| ---------------- | ------------------------------------------------------- |
| **Terminal**     | Execute shell commands on the paired laptop             |
| **Files**        | Browse and edit code files on the laptop                |
| **AI Chat**      | Plan and run tasks with models from the FreeLLM router  |
| **IDE**          | Open VS Code or Cursor on the laptop                    |
| **Git**          | Status, commit, push, pull                              |

## Project Structure

```
.
├── run.py                # Dev launcher (also run by the Dockerfiles)
├── agent-installer/      # Laptop Agent + one-click Windows installer
├── Frontend/             # Phone app (Expo / React Native)
├── src/jarvis/           # Backend (FastAPI)
├── freellmapi/           # FreeLLM router (vendored, deployed separately)
├── scripts/              # Manual tools, not run by CI
│   └── smoke_phase0.py   #   live smoke: boots the server, drives the agent handshake
├── tests/                # Pytest suite (run by CI)
├── docs/archive/         # Historical planning documents, kept for reference only
├── SETUP_GUIDE.txt       # End-to-end setup
├── DEPLOYMENT.md         # Hosting, deploys, APK builds
└── render.yaml           # Render service definition
```

## Testing

`python -m pytest tests/ -q` runs the suite CI runs. The live smoke
test is separate, because it boots a real server:
`python scripts/smoke_phase0.py`. The suite never touches your real
`~/.jarvis`; the smoke script is a standalone program and does not get
that protection, so point `HOME` and `USERPROFILE` at a scratch directory
before running it.
