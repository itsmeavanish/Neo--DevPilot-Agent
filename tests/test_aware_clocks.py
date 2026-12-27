"""
Clocks that serialize outward are timezone-aware UTC.

`datetime.utcnow()` is deprecated since Python 3.12 and promoted to an error by
the `filterwarnings` entry in pyproject.toml. That guard catches the deprecated
call; these tests pin the other half of the contract — the wire format: every
timestamp a payload emits parses back as an aware datetime at UTC.
"""

import re
from datetime import datetime, timedelta, timezone

import pytest

_ISO_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")


def _timestamps(payload):
    """Every ISO-timestamp string in a nested payload (dicts, lists)."""
    if isinstance(payload, dict):
        for value in payload.values():
            yield from _timestamps(value)
    elif isinstance(payload, (list, tuple)):
        for value in payload:
            yield from _timestamps(value)
    elif isinstance(payload, str) and _ISO_TIMESTAMP.match(payload):
        yield payload


def _assert_aware_utc(payload) -> None:
    stamps = list(_timestamps(payload))
    assert stamps, "payload carried no timestamp — the test is no longer checking anything"
    for stamp in stamps:
        parsed = datetime.fromisoformat(stamp)
        assert parsed.tzinfo is not None, f"{stamp!r} is naive"
        assert parsed.utcoffset() == timedelta(0), f"{stamp!r} is not UTC"


def _span_payload():
    from jarvis.observability.tracing import Span

    span = Span(name="op")
    span.add_event("checkpoint")
    span.end()
    return span.to_dict()


def _event_payload():
    from jarvis.observability.tracing import SpanEvent

    return SpanEvent(name="event").to_dict()


def _metric_payload():
    from jarvis.observability.metrics import Counter

    counter = Counter(name="requests")
    counter.inc()
    return counter.to_dict()


def _component_health_payload():
    from jarvis.observability.dashboard import ComponentHealth

    return ComponentHealth(name="database", healthy=True).to_dict()


def _memory_payload():
    from jarvis.memory.models.memory_item import MemoryItem

    item = MemoryItem(content="remembered")
    item.update_access()
    return item.to_dict()


def _file_change_payload():
    from jarvis.ide.models import FileChange, FileChangeType

    return FileChange(type=FileChangeType.MODIFIED, path="a.py").to_dict()


def _dashboard_overview_payload():
    from jarvis.observability.dashboard import DashboardAggregator

    return DashboardAggregator().get_overview()


PAYLOADS = [
    pytest.param(_span_payload, id="span"),
    pytest.param(_event_payload, id="span-event"),
    pytest.param(_metric_payload, id="metric-value"),
    pytest.param(_component_health_payload, id="component-health"),
    pytest.param(_memory_payload, id="memory-item"),
    pytest.param(_file_change_payload, id="file-change"),
    pytest.param(_dashboard_overview_payload, id="dashboard-overview"),
]


@pytest.mark.parametrize("make_payload", PAYLOADS)
def test_serialized_timestamps_are_aware_utc(make_payload):
    _assert_aware_utc(make_payload())


@pytest.mark.asyncio
async def test_health_check_result_is_aware_utc():
    from jarvis.observability.dashboard import DashboardAggregator

    async def check():
        return True, "Connected"

    health = await DashboardAggregator().check_component_health("database", check)
    assert health.healthy and health.latency_ms is not None
    _assert_aware_utc(health.to_dict())


def test_memory_item_round_trips_through_dict():
    from jarvis.memory.models.memory_item import MemoryItem

    restored = MemoryItem.from_dict(MemoryItem(content="remembered").to_dict())
    _assert_aware_utc(restored.to_dict())


class TestMemoryItemExpiry:
    """`expires_at` may be loaded from storage written before the clocks were
    timezone-aware (naive `utcnow()` values) — expiry must still answer."""

    @pytest.mark.parametrize("aware", [True, False])
    def test_expired(self, aware):
        from jarvis.memory.models.memory_item import MemoryItem

        stamp = datetime(2020, 1, 1)
        item = MemoryItem(content="old", expires_at=stamp.replace(tzinfo=timezone.utc) if aware else stamp)
        assert item.is_expired is True

    @pytest.mark.parametrize("aware", [True, False])
    def test_not_expired(self, aware):
        from jarvis.memory.models.memory_item import MemoryItem

        stamp = datetime.now(timezone.utc) + timedelta(hours=1)
        item = MemoryItem(content="fresh", expires_at=stamp if aware else stamp.replace(tzinfo=None))
        assert item.is_expired is False

    def test_no_expiry(self):
        from jarvis.memory.models.memory_item import MemoryItem

        assert MemoryItem(content="forever").is_expired is False
