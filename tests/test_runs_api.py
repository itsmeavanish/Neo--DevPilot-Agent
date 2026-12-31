"""
Coding runs over HTTP (issue #30): `POST /api/v1/runs` opens one, `GET
/api/v1/runs` lists a Device's or a workspace's, `GET /api/v1/runs/{id}`
reopens one with its events.

These routes take `device_id` the way the sibling agent routes do. They are
not yet guarded by a Phone session (#28 adds that dependency everywhere);
until then the global middleware is what stands in front of them.

Fixtures use a repository on the same file the server opens, so a test can
seed a run at a chosen instant and read the result back through the API.
"""

import base64
import json
import re
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from jarvis.storage import Database, RunRepository
from tests.redaction_fixtures import FAKE_ROUTER_KEY, leaky_output, leaky_output_masked
from tests.runs_fixtures import NOW, OTHER_WORKSPACE, PATCH_HASH, PYTEST, REVISION, T0, WORKSPACE

DEVICE = "AB12CD"
MINUTE = timedelta(minutes=1)
RECORD_KEYS = {
    "id", "device_id", "workspace", "intent", "agent_path", "base_revision",
    "provider", "model", "status", "created_at", "updated_at", "finished_at",
}


@pytest.fixture()
def client():
    from jarvis.main import app

    return TestClient(app)


@pytest.fixture()
def store(fresh_data_dir) -> RunRepository:
    """The store behind the API: `jarvis.db` in the configured data dir."""
    return RunRepository(Database(fresh_data_dir / "jarvis.db"))


def _open(client, **overrides) -> dict:
    body = {"device_id": "ab12cd", "workspace": WORKSPACE, "intent": "fix the failing test"} | overrides
    response = client.post("/api/v1/runs", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _aware_utc(payload) -> None:
    """Every ISO-timestamp string in a nested payload parses back as an aware
    datetime at UTC (the wire contract of test_aware_clocks.py)."""
    stamps = []
    if isinstance(payload, dict):
        for value in payload.values():
            _aware_utc(value)
            if isinstance(value, str) and re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", value):
                stamps.append(value)
    elif isinstance(payload, list):
        for item in payload:
            _aware_utc(item)
    for stamp in stamps:
        parsed = datetime.fromisoformat(stamp)
        assert parsed.tzinfo is not None and parsed.utcoffset() == timedelta(0), stamp


class TestOpenARun:
    def test_opens_a_pending_run_for_a_device_and_a_workspace(self, client, no_admin_key, fresh_data_dir):
        run = _open(client)

        assert set(run) == RECORD_KEYS
        assert run["status"] == "pending"
        assert run["device_id"] == "AB12CD"  # canonical, like every other Device id key
        assert run["workspace"] == WORKSPACE
        assert run["intent"] == "fix the failing test"
        assert run["agent_path"] == "react"
        assert run["base_revision"] is None and run["finished_at"] is None
        _aware_utc(run)

    def test_what_a_run_may_be_told_about_itself_comes_back(self, client, no_admin_key, fresh_data_dir):
        run = _open(
            client, agent_path="claude", base_revision=REVISION, provider="anthropic", model="opus",
        )

        assert (run["agent_path"], run["base_revision"]) == ("claude", REVISION)
        assert (run["provider"], run["model"]) == ("anthropic", "opus")

    def test_the_run_is_in_the_store_the_stream_records_into(self, client, no_admin_key, fresh_data_dir, store):
        run = _open(client)

        assert store.get(run["id"]).to_dict() == run

    @pytest.mark.parametrize("missing", ["device_id", "workspace", "intent"])
    def test_a_run_needs_a_device_a_workspace_and_an_intent(self, client, no_admin_key, fresh_data_dir, missing):
        body = {"device_id": DEVICE, "workspace": WORKSPACE, "intent": "fix"}
        del body[missing]

        assert client.post("/api/v1/runs", json=body).status_code == 422

    def test_an_agent_path_that_is_not_one_of_the_two_is_refused(self, client, no_admin_key, fresh_data_dir):
        body = {"device_id": DEVICE, "workspace": WORKSPACE, "intent": "fix", "agent_path": "jules"}

        assert client.post("/api/v1/runs", json=body).status_code == 422

    def test_needs_the_admin_key_when_one_is_configured(self, client, with_admin_key, admin_key, fresh_data_dir):
        body = {"device_id": DEVICE, "workspace": WORKSPACE, "intent": "fix"}

        assert client.post("/api/v1/runs", json=body).status_code == 401
        assert client.post("/api/v1/runs", json=body, headers={"X-API-Key": admin_key}).status_code == 201


def _seed(store) -> list:
    """Three runs for DEVICE a minute apart, one for another device."""
    return [
        store.create("ab12cd", workspace=WORKSPACE, intent="first", now=T0),
        store.create("ab12cd", workspace=WORKSPACE, intent="second", now=T0 + MINUTE),
        store.create("ab12cd", workspace=WORKSPACE, intent="third", now=T0 + 2 * MINUTE),
        store.create("ef34gh", workspace=OTHER_WORKSPACE, intent="other device", now=T0 + 3 * MINUTE),
    ]


def _intents(page: dict) -> list[str]:
    return [run["intent"] for run in page["runs"]]


class TestListRuns:
    def test_a_devices_runs_newest_first_with_a_cursor_to_the_next_page(self, client, no_admin_key, store):
        _seed(store)

        first = client.get("/api/v1/runs", params={"device_id": DEVICE, "limit": 2}).json()
        second = client.get("/api/v1/runs", params={"device_id": DEVICE, "limit": 2, "cursor": first["next_cursor"]}).json()

        assert _intents(first) == ["third", "second"]
        assert _intents(second) == ["first"]
        assert second["next_cursor"] is None

    def test_a_workspace_is_listed_across_devices(self, client, no_admin_key, store):
        _seed(store)
        store.create("ef34gh", workspace=WORKSPACE, intent="elsewhere", now=T0 + 4 * MINUTE)

        page = client.get("/api/v1/runs", params={"workspace": WORKSPACE}).json()

        assert _intents(page) == ["elsewhere", "third", "second", "first"]

    def test_the_cursor_needs_no_url_encoding(self, client, no_admin_key, store):
        """The phone pastes `next_cursor` into the next request as it is. A
        timestamp with `+` and `:` in it would not survive that trip."""
        _seed(store)

        page = client.get("/api/v1/runs", params={"device_id": DEVICE, "limit": 1}).json()

        assert re.fullmatch(r"[A-Za-z0-9_-]+", page["next_cursor"])

    @pytest.mark.parametrize(
        "bad, status",
        [
            ("not a cursor", 400),
            ("x", 400),  # not base64
            ("!!!", 400),  # not base64 either: every character is outside the alphabet
            (base64.urlsafe_b64encode(b"hello").decode(), 400),  # base64, but not one of ours
            ("a" * 5000, 422),  # longer than any cursor this server issues
        ],
    )
    def test_a_malformed_cursor_is_refused_not_crashed(self, client, no_admin_key, store, bad, status):
        _seed(store)

        assert client.get("/api/v1/runs", params={"cursor": bad}).status_code == status

    @pytest.mark.parametrize("limit", [0, -1, 201])
    def test_the_page_size_is_bounded(self, client, no_admin_key, store, limit):
        assert client.get("/api/v1/runs", params={"limit": limit}).status_code == 422

    def test_unfiltered_is_every_run_and_an_empty_filter_is_no_filter(self, client, no_admin_key, store):
        _seed(store)

        everything = client.get("/api/v1/runs").json()
        blank = client.get("/api/v1/runs", params={"device_id": "", "workspace": ""}).json()

        assert _intents(everything) == ["other device", "third", "second", "first"]
        assert _intents(blank) == _intents(everything)

    def test_a_device_matches_in_any_case(self, client, no_admin_key, store):
        _seed(store)

        assert _intents(client.get("/api/v1/runs", params={"device_id": " ab12cd "}).json()) == [
            "third", "second", "first",
        ]


class TestReopenARun:
    def _completed(self, store):
        run = store.create("ab12cd", workspace=WORKSPACE, intent="fix", now=NOW)
        store.start(run.id, provider="freellm", model="groq/llama", now=NOW + MINUTE)
        store.append_event(run.id, "tool_call", {"tool": "read_file", "args": {"path": ".env"}}, now=NOW + MINUTE)
        receipt = store.record_receipt(run.id, command=PYTEST, exit_code=0, duration_ms=10, now=NOW + 2 * MINUTE)
        store.record_approval(
            run.id, base_revision=REVISION, patch_hash=PATCH_HASH, decision="approved", decided_by="phone",
            now=NOW + 3 * MINUTE,
        )
        store.finish(run.id, "completed", now=NOW + 4 * MINUTE)
        return store.get(run.id), receipt

    def test_reopens_a_run_with_its_events_approvals_and_receipts(self, client, no_admin_key, store):
        run, receipt = self._completed(store)

        response = client.get(f"/api/v1/runs/{run.id}")

        assert response.status_code == 200
        body = response.json()
        assert set(body) == {"run", "events", "approvals", "receipts", "next_after_seq"}
        assert body["run"] == run.to_dict()
        assert body["run"]["status"] == "completed"
        assert [(e["seq"], e["type"]) for e in body["events"]] == [
            (1, "status"), (2, "tool_call"), (3, "receipt"), (4, "approval"), (5, "status"),
        ]
        assert body["events"][1]["payload"] == {"tool": "read_file", "args": {"path": ".env"}}
        assert body["events"][0] == {
            "run_id": run.id, "seq": 1, "type": "status", "payload": {"status": "running"},
            "created_at": body["events"][0]["created_at"],
        }
        [approval] = body["approvals"]
        assert (approval["decision"], approval["patch_hash"], approval["decided_by"]) == ("approved", PATCH_HASH, "phone")
        assert body["receipts"] == [receipt.to_dict()]
        assert body["next_after_seq"] is None
        _aware_utc(body)

    @pytest.mark.parametrize("after_seq", [2**63, 99999999999999999999999999])
    def test_an_after_seq_too_large_for_the_store_is_refused_before_it_gets_there(self, client, no_admin_key, store, after_seq):
        """A number SQLite cannot hold reached the query and came back as a
        500. It is the request that is wrong: 422."""
        run = store.create("ab12cd", workspace=WORKSPACE, intent="fix")

        response = client.get(f"/api/v1/runs/{run.id}", params={"after_seq": after_seq})

        assert response.status_code == 422

    def test_the_largest_after_seq_the_store_can_hold_is_a_valid_empty_page(self, client, no_admin_key, store):
        run = store.create("ab12cd", workspace=WORKSPACE, intent="fix")
        store.append_event(run.id, "step", {"n": 1})

        response = client.get(f"/api/v1/runs/{run.id}", params={"after_seq": 2**63 - 1})

        assert response.status_code == 200
        assert (response.json()["events"], response.json()["next_after_seq"]) == ([], None)

    def test_events_page_by_after_seq(self, client, no_admin_key, store):
        run = store.create("ab12cd", workspace=WORKSPACE, intent="fix")
        for n in range(1, 6):
            store.append_event(run.id, "step", {"n": n})

        first = client.get(f"/api/v1/runs/{run.id}", params={"after_seq": 2, "limit": 2}).json()
        second = client.get(f"/api/v1/runs/{run.id}", params={"after_seq": first["next_after_seq"], "limit": 2}).json()

        assert [e["seq"] for e in first["events"]] == [3, 4]
        assert first["next_after_seq"] == 4
        assert [e["seq"] for e in second["events"]] == [5]
        assert second["next_after_seq"] is None  # the end of the log

    def test_a_whole_log_fits_one_page_by_default(self, client, no_admin_key, store):
        run = store.create("ab12cd", workspace=WORKSPACE, intent="fix")
        for n in range(150):
            store.append_event(run.id, "step", {"n": n})

        default = client.get(f"/api/v1/runs/{run.id}").json()
        biggest = client.get(f"/api/v1/runs/{run.id}", params={"limit": 500}).json()

        assert len(default["events"]) == 100 and default["next_after_seq"] == 100
        assert len(biggest["events"]) == 150 and biggest["next_after_seq"] is None

    def test_what_was_masked_on_the_way_in_is_masked_on_the_way_out(self, client, no_admin_key, store):
        run = store.create("ab12cd", workspace=WORKSPACE, intent="read the .env")
        store.append_event(run.id, "tool_result", {"tool": "read_file", "result": leaky_output()})

        body = client.get(f"/api/v1/runs/{run.id}").json()

        assert body["events"][0]["payload"]["result"] == leaky_output_masked()
        assert FAKE_ROUTER_KEY not in json.dumps(body)

    def test_an_unknown_run_is_404(self, client, no_admin_key, fresh_data_dir):
        assert client.get("/api/v1/runs/no-such-run").status_code == 404

    def test_needs_the_admin_key_when_one_is_configured(self, client, with_admin_key, admin_key, store):
        run = store.create("ab12cd", workspace=WORKSPACE, intent="fix")

        assert client.get("/api/v1/runs").status_code == 401
        assert client.get(f"/api/v1/runs/{run.id}").status_code == 401
        ok = {"X-API-Key": admin_key}
        assert client.get("/api/v1/runs", headers=ok).status_code == 200
        assert client.get(f"/api/v1/runs/{run.id}", headers=ok).status_code == 200
