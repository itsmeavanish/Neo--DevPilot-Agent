# JARVIS - Remote Dev Control

Control your laptop from your phone with AI assistance.

The phone app and the laptop agent both connect to a hosted backend,
`https://neo-api-oths.onrender.com`; they never talk to each other
directly. See [SETUP_GUIDE.txt](SETUP_GUIDE.txt) for the end-to-end
setup and [DEPLOYMENT.md](DEPLOYMENT.md) for hosting and deploys.

## Quick Start

### 1. Connect a Laptop

Hand the `agent-installer/` folder to the laptop's user. They run
`install.bat` once: it installs the agent into `%USERPROFILE%\.jarvis`
and registers a logon task that keeps it running. The laptop's
**device id** (6 characters) is saved in `%USERPROFILE%\.jarvis\pairing_code`
(the agent currently labels it "YOUR PAIRING CODE"; the label is being
renamed). It connects to the hosted backend by default. To point it
at a different server, pass the URL: `install.bat http://<host>:8000`.

### 2. Run the Phone App

`cd Frontend`
`npm install`
`npx expo start`

Enter the laptop's device id. The app also connects to the
hosted backend by default; its Server URL can be changed in the app.

### 3. Run Your Own Backend (optional)

`pip install -e .`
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
`python scripts/smoke_phase0.py`.
