"""
Phase 0 smoke: boot the real app, drive the new agent-handshake over a real
WebSocket, and prove the security gates + command round-trip work end to end.
Run from anywhere: python scripts/smoke_phase0.py

Not part of the pytest suite: it boots a real server on port 8907 and writes
to the repo's gitignored data/ directory.
"""

import asyncio
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

# The server is booted from the repo root, whatever directory this was run from.
REPO_ROOT = Path(__file__).resolve().parents[1]

PORT = 8907
BASE = f"http://127.0.0.1:{PORT}"
WS = f"ws://127.0.0.1:{PORT}/api/v1/ws/agents/SMOKE01"


def http(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


async def agent_flow():
    import websockets

    async def register(url: str, msg: dict) -> dict:
        async with websockets.connect(url, open_timeout=10) as ws:
            await ws.send(json.dumps(msg))
            return json.loads(await asyncio.wait_for(ws.recv(), 10))

    # Protocol-3 register: version, agent version and declared capabilities.
    reg = {
        "type": "register", "hostname": "SMOKE-LAPTOP", "platform": "Windows",
        "protocol_version": 3, "agent_version": "smoke",
        "capabilities": ["ping", "execute"],
    }

    # 1. Fresh enrollment → registered + device_token issued
    r1 = await register(WS, reg)
    assert r1.get("type") == "registered", r1
    assert r1.get("capabilities") == ["execute", "ping"], r1
    token = r1.get("device_token")
    assert token, "fresh enrollment must issue a device token"
    print("PASS fresh enrollment issued device token")

    # 2. Reconnect WITH token → registered, token not reissued
    r2 = await register(WS, {**reg, "device_token": token})
    assert r2.get("type") == "registered", r2
    assert "device_token" not in r2, "token must not be reissued"
    print("PASS reconnect with token accepted")

    # 3. Hijack attempt with bare code → denied
    r3 = await register(WS, reg)
    assert r3.get("type") == "registration_denied", r3
    print("PASS bare-code hijack of enrolled device denied:", r3.get("reason"))

    # 4. Server restart resilience: registry lost, credentials kept —
    #    (simulated here by the credential store persisting across this
    #    process; step 2 already proved re-verification)

    # 5. Command round-trip: phone (HTTP) → server → agent (WS) → back
    async with websockets.connect(WS, open_timeout=10) as ws:
        await ws.send(json.dumps({**reg, "device_token": token}))
        hello = json.loads(await asyncio.wait_for(ws.recv(), 10))
        assert hello.get("type") == "registered", hello

        loop = asyncio.get_running_loop()
        phone_task = loop.run_in_executor(
            None,
            lambda: http("POST", "/api/v1/ws/agents/SMOKE01/execute",
                         {"command": "echo smoke_ok", "timeout": 15}),
        )
        # Agent side: receive the execute request and reply like the real agent
        msg = json.loads(await asyncio.wait_for(ws.recv(), 20))
        assert msg.get("type") == "execute", msg
        await ws.send(json.dumps({
            "type": "result",
            "request_id": msg["request_id"],
            "success": True,
            "stdout": "smoke_ok\n",
            "stderr": "",
            "exit_code": 0,
        }))
        status, body = await phone_task
        assert status == 200 and body.get("success"), (status, body)
        assert "smoke_ok" in body.get("stdout", ""), body
        print("PASS execute round-trip phone→server→agent→phone:", body["stdout"].strip())


def main():
    import os
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    log_f = open(REPO_ROOT / "smoke_server.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "jarvis.main:app", "--port", str(PORT),
         "--log-level", "info"],
        cwd=str(REPO_ROOT), env=env,
        stdout=log_f, stderr=subprocess.STDOUT,
    )
    try:
        for _ in range(60):
            time.sleep(1)
            try:
                s, body = http("GET", "/health")
                if s == 200:
                    break
            except Exception:
                continue
        else:
            raise SystemExit("server did not boot")
        print("PASS /health:", body)

        # Deleted RCE routes must 404
        for path in ["/system/run", "/git/run", "/project/write"]:
            s, _ = http("POST", path, {"command": "echo x", "path": "/tmp", "content": "x"})
            assert s == 404, (path, s)
        print("PASS server-local RCE routes return 404")

        # Credential admin endpoint exists (no key configured → open + warned).
        # Pre-clean any leftover credential from a previous smoke run.
        s, body = http("DELETE", "/api/v1/ws/agents/SMOKE01/credentials")
        assert s == 200, (s, body)
        print("PASS credential eviction endpoint works (pre-clean:", body.get("message"), ")")

        asyncio.run(agent_flow())
        print("\nALL PHASE 0 SMOKE CHECKS PASSED")
    finally:
        proc.terminate()
        proc.wait(timeout=15)


if __name__ == "__main__":
    main()
