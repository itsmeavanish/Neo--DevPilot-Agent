# Neo DevPilot (JARVIS)

An AI-assisted developer control plane that connects a mobile app to a paired workstation. Run development commands, inspect files, control an IDE, and delegate multi-step work to an agent without sitting at the laptop.

## Architecture

```text
Mobile client (Expo) <--> FastAPI backend <--> Paired workstation agent
                    HTTPS + SSE          Signed WebSocket
                              |
                       LLM provider router
```

The backend supports plan-and-execute and ReAct loops. Both use a shared tool invoker to validate and execute calls, then stream results to the client.

## What it does

- **Remote development:** terminal, file explorer, Git operations, and IDE control over a paired workstation.
- **Agent execution:** planning, typed tool calls, iterative reasoning, tool feedback, and streaming responses.
- **Model routing:** OpenAI-compatible provider interface and routing across supported LLM providers, including local Ollama configurations.
- **Device management:** pairing and multi-workstation workflows.
- **Security boundaries:** capability-scoped pairing, HMAC-signed agent messages, command policy for agent-generated operations, session tokens and audit logging. Human terminal access is distinct from autonomous agent command policy; use only trusted devices and networks.

## Repository layout

| Path | Responsibility |
| --- | --- |
| `Frontend/` | Expo / React Native client |
| `src/jarvis/agent/` | Planner, executor, ReAct loop, tool invocation and typed protocol |
| `src/jarvis/security/` | HMAC authentication, command policy, session tokens and auditing |
| `agent-installer/` | Workstation agent and installation tooling |
| `freellmapi/` | LLM provider router |
| `tests/` | Agent protocol, security, pairing and reliability tests |

## Local development

Requires Python 3.11+, Node.js and an authorized workstation.

```bash
python -m pip install -e ".[dev]"
# Copy src/.env.example to src/.env and configure fresh credentials.
python run.py --check
python run.py
```

Configure the backend URL in `Frontend/lib/config.ts` and the workstation agent's `JARVIS_SERVER` setting as needed. Keep API keys and device credentials out of Git. For remote access, use a trusted, authenticated connection and limit access to your own paired devices.

```bash
cd Frontend
npm install
npx expo start
```

## Testing

From the repository root, run `python -m pytest`. The suite includes command-policy, tool-invocation, pairing and agent-protocol cases. This README documents the repository structure; deployment or runtime performance is not asserted here.

## Further reading

- [Engineering summary](PROJECT_SUMMARY.md)
- [Deployment guide](DEPLOYMENT.md)

Built by [Avanish Upadhyay](https://github.com/itsmeavanish).
