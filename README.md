# JARVIS - Remote Dev Control

Control your laptop from your phone with AI assistance.

## Toolchain

| Component        | Version              | Pinned by                                                                         |
| ---------------- | -------------------- | --------------------------------------------------------------------------------- |
| Python (Backend) | 3.12 baseline        | `requires-python` in `pyproject.toml`; `python:3.12-slim` in both Dockerfiles     |
| Python packages  | exact, hash-verified | `requirements.lock` (runtime), `requirements-dev.lock` (runtime + dev tools)      |
| Node (Phone app) | 24.x                 | `Frontend/.nvmrc`; `engines` in `Frontend/package.json`                           |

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
every download.

## Quick Start

### 1. Start Backend

Python 3.12+ (see [Toolchain](#toolchain)).

`python run.py`

### 2. Expose with ngrok

`ngrok http 8000`

Copy the **https** forwarding URL and keep it in sync with:

- `Frontend/lib/config.ts` → `DEFAULT_BACKEND_URL`
- `agent-installer/jarvis_agent.py` → default `JARVIS_SERVER` (or set `JARVIS_SERVER` in `%USERPROFILE%\.jarvis\config.env`)

### 3. Run Mobile App

Node 24 (see [Toolchain](#toolchain); with nvm: `nvm use`).

`cd Frontend`
`npm install`
`npx expo start`

## Features

| Feature          | Description                      |
| ---------------- | -------------------------------- |
| **Terminal**     | Execute shell commands remotely  |
| **Files**        | Browse and edit code files       |
| **AI Chat**      | GitHub Copilot / Ollama / OpenAI |
| **IDE**          | Open VS Code or Cursor           |
| **Git**          | Status, commit, push, pull       |
| **Multi-Laptop** | Switch between devices           |

## Project Structure
