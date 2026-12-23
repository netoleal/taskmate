from __future__ import annotations

import asyncio
import datetime as dt
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.util import dt as dt_util

import custom_components.taskmate as tm
from custom_components.taskmate.coord_points import (
    penalty_progression_expiry,
    progressive_penalty_points,
)
from custom_components.taskmate.models import Penalty, PointsTransaction
from custom_components.taskmate.sensor import TaskMateOverallStatsSensor

from .test_completion_eligibility import _make_system, run

UTC = dt.timezone.utc


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("add_penalty", {"name": "late", "points": 10}),
        ("update_penalty", {"penalty_id": "p1"}),
    ],
)
async def test_penalty_services_accept_home_assistant_boolean_strings(service, data, monkeypatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(tm.cv, "boolean", lambda value: {"on": True, "false": False}[value])
    monkeypatch.setattr(tm.cv, "ensure_list", lambda value: value if isinstance(value, list) else [value])
    monkeypatch.setattr(tm.cv, "string", str)
    schemas = {}

    class Services:
        def async_register(self, domain, name, handler, schema=None, **kwargs):
            schemas[name] = schema

    await tm._async_register_services(SimpleNamespace(services=Services()))
    assert schemas[service]({**data, "progression_enabled": "on"})["progression_enabled"] is True
    assert schemas[service]({**data, "progression_enabled": "false"})["progression_enabled"] is False


def test_penalty_service_editor_exposes_progression_and_zero_points() -> None:
    descriptions = tm._load_base_descriptions()
    for service in ("add_penalty", "update_penalty"):
        fields = descriptions[service]["fields"]
        assert fields["points"]["selector"]["number"]["min"] == 0
        assert "boolean" in fields["progression_enabled"]["selector"]
        assert "select" in fields["progression_window_type"]["selector"]
        assert fields["progression_window_hours"]["selector"]["number"]["max"] == 720


def test_progression_service_fields_and_error_have_backend_translations() -> None:
    import json
    from pathlib import Path

    root = Path(tm.__file__).parent
    for path in [root / "strings.json", *(root / "translations").glob("*.json")]:
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["exceptions"]["invalid_progression_configuration"]["message"], str(path)
        for service in ("add_penalty", "update_penalty"):
            for field in ("progression_enabled", "progression_window_type", "progression_window_hours"):
                assert data["services"][service]["fields"][field]["name"], f"{path}: {service}.{field}"


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        (5, [5, 6, 8, 10, 12, 12]),
        (6, [6, 8, 9, 12, 15, 15]),
        (8, [8, 10, 13, 16, 20, 20]),
        (10, [10, 13, 16, 20, 24, 25]),
        (15, [15, 19, 23, 29, 37, 37]),
        (20, [20, 25, 31, 39, 49, 50]),
    ],
)
def test_progressive_price_table(base: int, expected: list[int]) -> None:
    for count, wanted in enumerate(expected):
        assert progressive_penalty_points(base, count) == wanted
    assert progressive_penalty_points(base, 10**6) == expected[-1]
    assert 0 < progressive_penalty_points(base, 10**6) <= (base * 5) // 2


def test_progressive_price_half_up_and_base_one() -> None:
    assert progressive_penalty_points(10, 1) == 13
    assert progressive_penalty_points(1, 2) == 2


def test_expiry_rolling_boundary() -> None:
    penalty = Penalty(
        name="late", points=10, progression_enabled=True, progression_window_type="rolling", progression_window_hours=24
    )
    last_at = dt.datetime(2024, 3, 20, 12, 0, tzinfo=UTC)
    expiry = penalty_progression_expiry(penalty, last_at)

    assert expiry == last_at + dt.timedelta(hours=24)
    assert last_at + dt.timedelta(hours=24) - dt.timedelta(seconds=1) < expiry
    assert expiry == last_at + dt.timedelta(hours=24)
    assert penalty_progression_expiry(penalty, expiry) == expiry + dt.timedelta(hours=24)


def test_daily_expiry_uses_ha_timezone_across_dst() -> None:
    zone = ZoneInfo("America/New_York")
    spring_last = dt.datetime(2024, 3, 10, 23, 30, tzinfo=zone)
    fall_last = dt.datetime(2024, 11, 3, 23, 30, tzinfo=zone)
    penalty = Penalty(name="late", points=10, progression_enabled=True, progression_window_type="daily")

    with (
        patch.object(dt_util, "get_default_time_zone", return_value=zone, create=True),
        patch.object(dt_util, "as_local", side_effect=lambda value: value.astimezone(zone), create=True),
        patch.object(dt_util, "as_utc", side_effect=lambda value: value.astimezone(UTC), create=True),
    ):
        assert penalty_progression_expiry(penalty, spring_last) == dt.datetime(2024, 3, 11, 4, 0, tzinfo=UTC)
        assert penalty_progression_expiry(penalty, fall_last) == dt.datetime(2024, 11, 4, 5, 0, tzinfo=UTC)


def test_daily_progression_ignores_future_dated_backup_chain() -> None:
    coord, storage, _ = _make_system()
    child = run(coord.async_add_child("A"))
    penalty = run(coord.async_add_penalty("future", 10, progression_enabled=True))
    data = storage.export_data()
    data["penalty_progressions"] = {
        child.id: {
            penalty.id: {
                "prefix_count": 2,
                "prefix_last_at": "2024-03-20T13:00:00+00:00",
                "occurrences": [],
            }
        }
    }
    storage.import_data(data)

    state = coord._penalty_progression_state(
        storage.get_penalty(penalty.id),
        child.id,
        dt.datetime(2024, 3, 20, 12, 0, tzinfo=UTC),
    )

    assert state is None


@pytest.mark.parametrize("prefix_last_at", [None, "not-a-date"])
def test_imported_undated_prefix_does_not_increase_active_progression(prefix_last_at) -> None:
    coord, storage, _ = _make_system()
    child = run(coord.async_add_child("A"))
    penalty = run(coord.async_add_penalty("rolling", 10, progression_enabled=True))
    data = storage.export_data()
    data["penalty_progressions"] = {
        child.id: {
            penalty.id: {
                "prefix_count": 5,
                "prefix_last_at": prefix_last_at,
                "occurrences": [{"transaction_id": "t1", "at": "2024-03-20T11:30:00+00:00"}],
            }
        }
    }

    storage.import_data(data)

    state = coord._penalty_progression_state(penalty, child.id, dt.datetime(2024, 3, 20, 12, 0, tzinfo=UTC))
    assert state["count"] == 1
    assert storage.get_section("penalty_progressions", dict)[child.id][penalty.id]["prefix_count"] == 0


def test_undated_live_prefix_does_not_increase_active_progression() -> None:
    coord, storage, _ = _make_system()
    child = run(coord.async_add_child("A"))
    penalty = run(coord.async_add_penalty("daily", 10, progression_enabled=True))
    storage.get_section("penalty_progressions", dict)[child.id] = {
        penalty.id: {
            "prefix_count": 5,
            "prefix_last_at": None,
            "occurrences": [{"transaction_id": "t1", "at": "2024-03-20T11:30:00+00:00"}],
        }
    }

    state = coord._penalty_progression_state(penalty, child.id, dt.datetime(2024, 3, 20, 12, 0, tzinfo=UTC))
    assert state["count"] == 1


def test_compaction_uses_latest_instant_across_timezone_offsets() -> None:
    coord, storage, _ = _make_system()
    child = run(coord.async_add_child("A"))
    penalty = run(
        coord.async_add_penalty(
            "rolling", 10, progression_enabled=True, progression_window_type="rolling", progression_window_hours=1
        )
    )
    storage.get_section("penalty_progressions", dict)[child.id] = {
        penalty.id: {
            "prefix_count": 1,
            "prefix_last_at": "2024-03-20T14:00:00+02:00",
            "occurrences": [{"transaction_id": "t1", "at": "2024-03-20T12:30:00+00:00"}],
        }
    }

    storage._compact_penalty_progressions(
        [{"id": "t1", "child_id": child.id, "reason_params": {"penalty_id": penalty.id}}]
    )

    state = coord._penalty_progression_state(penalty, child.id, dt.datetime(2024, 3, 20, 13, 10, tzinfo=UTC))
    assert state is not None
    assert state["count"] == 2


def test_compaction_does_not_count_an_invalid_imported_occurrence() -> None:
    coord, storage, _ = _make_system()
    child = run(coord.async_add_child("A"))
    penalty = run(coord.async_add_penalty("daily", 10, progression_enabled=True))
    storage.get_section("penalty_progressions", dict)[child.id] = {
        penalty.id: {
            "prefix_count": 1,
            "prefix_last_at": "2024-03-20T11:00:00+00:00",
            "occurrences": [{"transaction_id": "t1", "at": "invalid"}],
        }
    }

    storage._compact_penalty_progressions(
        [{"id": "t1", "child_id": child.id, "reason_params": {"penalty_id": penalty.id}}]
    )

    state = coord._penalty_progression_state(penalty, child.id, dt.datetime(2024, 3, 20, 12, 0, tzinfo=UTC))
    assert state["count"] == 1


def test_legacy_penalty_model_roundtrip() -> None:
    old = {
        "id": "penalty-old",
        "name": "old",
        "points": 10,
        "description": "legacy",
        "icon": "mdi:alarm",
        "assigned_to": ["child-a"],
        "redemption_chore_id": "chore-a",
        "redemption_percent": 50,
        "redemption_days": 3,
        "warn_first": True,
        "warning_reset": "weekly",
    }

    pen = Penalty.from_dict(old)
    assert pen.to_dict() | {"id": "penalty-old"} == pen.to_dict()
    assert pen.progression_enabled is False
    assert pen.progression_window_type == "daily"
    assert pen.progression_window_hours == 24
    assert pen.name == "old"
    assert pen.points == 10
    assert pen.warning_reset == "weekly"
    assert pen.assigned_to == ["child-a"]


def test_progression_roundtrip_and_malformed_backup_fallback() -> None:
    pen = Penalty(
        name="rolling",
        points=10,
        progression_enabled=True,
        progression_window_type="rolling",
        progression_window_hours=720,
    )
    loaded = Penalty.from_dict(pen.to_dict())
    assert loaded.progression_enabled is True
    assert loaded.progression_window_type == "rolling"
    assert loaded.progression_window_hours == 720

    malformed = [
        {"progression_enabled": True, "points": 0},
        {"progression_enabled": True, "progression_window_type": "hourly"},
        {"progression_enabled": True, "progression_window_hours": False},
        {"progression_enabled": True, "progression_window_hours": 1.5},
        {"progression_enabled": True, "progression_window_hours": 0},
        {"progression_enabled": True, "progression_window_hours": 721},
    ]
    for fields in malformed:
        data = pen.to_dict() | fields
        loaded = Penalty.from_dict(data)
        assert loaded.progression_enabled is False


def test_crud_progression_optional_fields_and_partial_update() -> None:
    coord, storage, _ = _make_system()
    pen = run(
        coord.async_add_penalty(
            name="late",
            points=10,
            progression_enabled=True,
            progression_window_type="rolling",
            progression_window_hours=48,
        )
    )
    assert pen.progression_enabled is True
    assert pen.progression_window_type == "rolling"
    assert pen.progression_window_hours == 48

    pen.name = "renamed"
    pen.points = 15
    run(coord.async_update_penalty(pen))
    saved = storage.get_penalty(pen.id)
    assert saved.name == "renamed"
    assert saved.points == 15
    assert saved.progression_enabled is True
    assert saved.progression_window_type == "rolling"
    assert saved.progression_window_hours == 48


def test_policy_change_resets_only_target_penalty() -> None:
    coord, storage, _ = _make_system()
    pen_a = run(
        coord.async_add_penalty(
            name="A",
            points=10,
            progression_enabled=True,
            progression_window_type="rolling",
            progression_window_hours=24,
        )
    )
    pen_b = run(
        coord.async_add_penalty(
            name="B",
            points=10,
            progression_enabled=True,
            progression_window_type="rolling",
            progression_window_hours=24,
        )
    )
    section = storage.get_section("penalty_progressions", dict)
    section["child-a"] = {
        pen_a.id: {"prefix_count": 2, "prefix_last_at": "2024-03-20T12:00:00+00:00", "occurrences": []},
        pen_b.id: {"prefix_count": 1, "prefix_last_at": "2024-03-20T12:00:00+00:00", "occurrences": []},
    }
    section["child-b"] = {
        pen_a.id: {"prefix_count": 3, "prefix_last_at": "2024-03-20T12:00:00+00:00", "occurrences": []},
    }

    pen_a.name = "A renamed"
    pen_a.points = 15
    run(coord.async_update_penalty(pen_a))
    assert section["child-a"][pen_a.id]["prefix_count"] == 2
    assert section["child-a"][pen_b.id]["prefix_count"] == 1
    assert section["child-b"][pen_a.id]["prefix_count"] == 3

    pen_a.progression_window_type = "daily"
    run(coord.async_update_penalty(pen_a))
    assert pen_a.id not in section["child-a"]
    assert pen_a.id not in section.get("child-b", {})
    assert section["child-a"][pen_b.id]["prefix_count"] == 1


def test_child_and_penalty_isolation() -> None:
    coord, storage, _ = _make_system()
    child_a = run(coord.async_add_child("A"))
    child_b = run(coord.async_add_child("B"))
    for child in (child_a, child_b):
        child.points = 100
        storage.update_child(child)
    pen_p = run(
        coord.async_add_penalty(
            name="P",
            points=10,
            progression_enabled=True,
            progression_window_type="rolling",
            progression_window_hours=24,
        )
    )
    pen_q = run(
        coord.async_add_penalty(
            name="Q",
            points=10,
            progression_enabled=True,
            progression_window_type="rolling",
            progression_window_hours=24,
        )
    )

    run(coord.async_apply_penalty(pen_p.id, child_a.id))
    run(coord.async_apply_penalty(pen_p.id, child_a.id))
    run(coord.async_apply_penalty(pen_q.id, child_a.id))
    run(coord.async_apply_penalty(pen_p.id, child_b.id))

    pen_transactions = [tx for tx in storage.get_points_transactions() if tx.reason.startswith("Penalty:")]
    assert [tx.points for tx in pen_transactions] == [-10, -13, -10, -10]
    assert storage.get_child(child_a.id).points == 67
    assert storage.get_child(child_b.id).points == 90


def test_concurrent_legacy_penalties_keep_their_offer_transaction_ids() -> None:
    coord, storage, _ = _make_system()
    child = run(coord.async_add_child("A"))
    child.points = 100
    storage.update_child(child)
    penalty = run(coord.async_add_penalty("same", 10))
    offers = []
    coord._create_redemption_offer = lambda penalty, child, deducted, *, transaction_id="": offers.append(
        (deducted, transaction_id)
    )

    original_save = storage.async_save

    async def yielding_save():
        await asyncio.sleep(0)
        await original_save()

    storage.async_save = yielding_save

    async def apply_twice():
        await asyncio.gather(
            coord.async_apply_penalty(penalty.id, child.id),
            coord.async_apply_penalty(penalty.id, child.id),
        )

    run(apply_twice())

    transactions = [tx for tx in storage.get_points_transactions() if tx.reason.startswith("Penalty:")]
    assert sorted(offers) == sorted((10, tx.id) for tx in transactions)


def test_undo_new_penalty_does_not_cancel_unrelated_legacy_offer() -> None:
    coord, storage, _ = _make_system()
    child = run(coord.async_add_child("A"))
    child.points = 100
    storage.update_child(child)
    penalty = run(coord.async_add_penalty("same", 10))
    run(coord.async_apply_penalty(penalty.id, child.id))
    transaction = storage.get_points_transactions()[-1]
    offer = {
        "child_id": child.id,
        "penalty_name": penalty.name,
        "created_at": transaction.created_at.isoformat(),
        "status": "open",
    }
    storage.get_section("penalty_redemptions", list).append(offer)

    run(coord.async_undo_transaction(transaction.id))

    assert offer["status"] == "open"


def test_penalty_event_reports_requested_and_actual_points() -> None:
    coord, storage, _ = _make_system()
    child = run(coord.async_add_child("A"))
    child.points = 100
    storage.update_child(child)
    child_with_few_points = run(coord.async_add_child("B"))
    child_with_few_points.points = 3
    storage.update_child(child_with_few_points)
    penalty = run(coord.async_add_penalty("progressive", 10, progression_enabled=True))

    run(coord.async_apply_penalty(penalty.id, child.id))
    run(coord.async_apply_penalty(penalty.id, child.id))
    run(coord.async_apply_penalty(penalty.id, child_with_few_points.id))

    applied_events = [
        call.args[1] for call in coord.hass.bus.async_fire.call_args_list if call.args[0] == "taskmate_penalty_applied"
    ]
    assert [event["points"] for event in applied_events] == [10, 13, 10]
    assert [event["actual_points"] for event in applied_events] == [10, 13, 3]


def test_ordinary_penalty_event_keeps_requested_points_when_balance_is_low() -> None:
    coord, storage, _ = _make_system()
    child = run(coord.async_add_child("A"))
    child.points = 3
    storage.update_child(child)
    penalty = run(coord.async_add_penalty("ordinary", 10))

    run(coord.async_apply_penalty(penalty.id, child.id))

    event = next(
        call.args[1] for call in coord.hass.bus.async_fire.call_args_list if call.args[0] == "taskmate_penalty_applied"
    )
    assert event["points"] == 10
    assert event["actual_points"] == 3


def test_ordinary_penalty_does_not_clear_existing_debt() -> None:
    coord, storage, _ = _make_system()
    child = run(coord.async_add_child("A"))
    child.points = -7
    storage.update_child(child)
    penalty = run(coord.async_add_penalty("ordinary", 10))

    run(coord.async_apply_penalty(penalty.id, child.id))

    assert storage.get_child(child.id).points == -7
    assert storage.get_points_transactions()[-1].points == 0
    assert storage.get_child(child.id).total_penalties_received == 0


def test_undo_zero_manual_debit_preserves_existing_debt() -> None:
    coord, storage, _ = _make_system()
    child = run(coord.async_add_child("A"))
    child.points = -7
    storage.update_child(child)
    transaction = run(coord.async_remove_points(child.id, 10, reason="Manual adjustment"))

    run(coord.async_undo_transaction(transaction.id))

    assert storage.get_child(child.id).points == -7
    assert storage.get_points_transactions() == []


def test_warning_partial_and_zero_do_not_advance_incorrectly() -> None:
    coord, storage, _ = _make_system()
    child = run(coord.async_add_child("A"))
    child.points = 3
    storage.update_child(child)
    pen = run(
        coord.async_add_penalty(
            name="warning",
            points=10,
            warn_first=True,
            warning_reset="daily",
            progression_enabled=True,
            progression_window_type="rolling",
            progression_window_hours=24,
        )
    )
    assert run(coord.async_apply_penalty(pen.id, child.id)) is True
    assert coord.penalty_warnings_for_child(child.id)[0]["points"] == 10
    assert run(coord.async_apply_penalty(pen.id, child.id)) is False
    assert storage.get_child(child.id).points == 0
    assert [tx.points for tx in storage.get_points_transactions() if tx.reason.startswith("Penalty:")] == [-3]
    state = coord._penalty_progression_state(pen, child.id)
    assert state["count"] == 1

    pen_zero = run(
        coord.async_add_penalty(
            name="zero",
            points=10,
            progression_enabled=True,
            progression_window_type="rolling",
            progression_window_hours=24,
        )
    )
    child = storage.get_child(child.id)
    before = len(storage.get_points_transactions())
    run(coord.async_apply_penalty(pen_zero.id, child.id))
    assert len(storage.get_points_transactions()) == before + 1
    assert storage.get_child(child.id).points == 0
    assert coord._penalty_progression_state(pen_zero, child.id) is None


def test_preview_shows_whether_next_application_is_a_warning() -> None:
    coord, storage, _ = _make_system()
    child = run(coord.async_add_child("A"))
    child.points = 100
    storage.update_child(child)
    penalty = run(coord.async_add_penalty("warning", 10, warn_first=True))

    assert coord.penalty_previews_for_child(child.id)[0]["warning_only"] is True
    assert run(coord.async_apply_penalty(penalty.id, child.id)) is True
    assert coord.penalty_previews_for_child(child.id)[0]["warning_only"] is False
    assert run(coord.async_apply_penalty(penalty.id, child.id)) is False
    assert coord.penalty_previews_for_child(child.id)[0]["warning_only"] is False


def test_undo_preserves_compacted_occurrences_at_same_instant() -> None:
    coord, storage, mod = _make_system()
    now = dt.datetime(2024, 3, 20, 12, 0, tzinfo=UTC)
    mod.dt_util._now = now
    child = run(coord.async_add_child("A"))
    child.points = 100
    storage.update_child(child)
    penalty = run(coord.async_add_penalty("same time", 10, progression_enabled=True, progression_window_type="rolling"))
    run(coord.async_apply_penalty(penalty.id, child.id))
    run(coord.async_apply_penalty(penalty.id, child.id))
    run(coord.async_apply_penalty(penalty.id, child.id))
    transactions = storage.get_points_transactions()
    for index in range(198):
        storage.add_points_transaction(
            PointsTransaction(child_id=child.id, points=0, reason=str(index), created_at=now)
        )
    run(coord.async_undo_transaction(transactions[-1].id))
    assert coord.penalty_previews_for_child(child.id, now)[0]["count"] == 2


def test_imported_mixed_timezone_occurrences_do_not_break_preview() -> None:
    coord, storage, _ = _make_system()
    child = run(coord.async_add_child("A"))
    penalty = run(coord.async_add_penalty("backup", 10, progression_enabled=True))
    data = storage.export_data()
    data["penalty_progressions"] = {
        child.id: {
            penalty.id: {
                "prefix_count": 1,
                "prefix_last_at": "2024-03-20T11:00:00",
                "occurrences": [{"transaction_id": "t1", "at": "2024-03-20T11:30:00+00:00"}],
            }
        }
    }
    storage.import_data(data)
    assert coord.penalty_previews_for_child(child.id, dt.datetime(2024, 3, 20, 12, tzinfo=UTC))[0]["count"] == 2


def test_overview_preview_expires_without_a_storage_change() -> None:
    coord, storage, mod = _make_system()
    now = dt.datetime(2024, 3, 20, 12, 0, tzinfo=UTC)
    child = run(coord.async_add_child("A"))
    child.points = 100
    storage.update_child(child)
    penalty = run(
        coord.async_add_penalty(
            "expires", 10, progression_enabled=True, progression_window_type="rolling", progression_window_hours=1
        )
    )
    with patch.object(mod.dt_util, "now", return_value=now):
        run(coord.async_apply_penalty(penalty.id, child.id))

    sensor = object.__new__(TaskMateOverallStatsSensor)
    sensor.coordinator = coord
    sensor._cached_key = None
    sensor._cached_attrs = None
    sensor._build_attributes = lambda: {
        "children": [{"id": child.id, "penalty_previews": coord.penalty_previews_for_child(child.id)}]
    }
    with patch.object(mod.dt_util, "now", return_value=now + dt.timedelta(minutes=59)):
        assert sensor.extra_state_attributes["children"][0]["penalty_previews"][0]["next_points"] == 13
    with patch.object(mod.dt_util, "now", return_value=now + dt.timedelta(hours=1)):
        assert sensor.extra_state_attributes["children"][0]["penalty_previews"][0]["next_points"] == 10


def test_overview_warning_updates_without_a_storage_change() -> None:
    coord, storage, mod = _make_system()
    child = run(coord.async_add_child("A"))
    penalty = run(
        coord.async_add_penalty(
            "warning",
            10,
            warn_first=True,
            progression_enabled=True,
            progression_window_type="rolling",
            progression_window_hours=1,
        )
    )
    storage.get_section("penalty_progressions", dict)[child.id] = {
        penalty.id: {
            "prefix_count": 0,
            "prefix_last_at": None,
            "occurrences": [{"transaction_id": "t1", "at": "2024-03-20T23:40:00+00:00"}],
        }
    }
    storage.get_section("penalty_warnings", dict)[child.id] = {penalty.id: {"period": "2024-03-21", "used": False}}
    sensor = object.__new__(TaskMateOverallStatsSensor)
    sensor.coordinator = coord
    sensor._cached_key = None
    sensor._cached_attrs = None
    sensor._build_attributes = lambda: {
        "children": [{"id": child.id, "penalty_warnings": coord.penalty_warnings_for_child(child.id)}]
    }

    with patch.object(mod.dt_util, "now", return_value=dt.datetime(2024, 3, 21, 0, 20, tzinfo=UTC)):
        assert sensor.extra_state_attributes["children"][0]["penalty_warnings"][0]["points"] == 13
    with patch.object(mod.dt_util, "now", return_value=dt.datetime(2024, 3, 21, 0, 41, tzinfo=UTC)):
        assert sensor.extra_state_attributes["children"][0]["penalty_warnings"][0]["points"] == 10
    with patch.object(mod.dt_util, "now", return_value=dt.datetime(2024, 3, 22, 0, 0, tzinfo=UTC)):
        assert not sensor.extra_state_attributes["children"][0].get("penalty_warnings")


def test_existing_negative_balance_does_not_get_charged_or_advance() -> None:
    coord, storage, _ = _make_system()
    child = run(coord.async_add_child("A"))
    child.points = -7
    storage.update_child(child)
    storage.set_setting("allow_negative_balance", "false")
    pen = run(
        coord.async_add_penalty(
            name="debt",
            points=13,
            progression_enabled=True,
            progression_window_type="rolling",
            progression_window_hours=24,
        )
    )
    before = len(storage.get_points_transactions())
    run(coord.async_apply_penalty(pen.id, child.id))
    assert storage.get_child(child.id).points == -7
    assert coord._penalty_progression_state(pen, child.id) is None
    assert len(storage.get_points_transactions()) == before + 1


def test_history_eviction_retains_compact_chain() -> None:
    coord, storage, mod = _make_system()
    mod.dt_util._now = dt.datetime(2024, 3, 20, 12, 0, tzinfo=UTC)
    child = run(coord.async_add_child("A"))
    pen = run(
        coord.async_add_penalty(
            name="eviction",
            points=10,
            progression_enabled=True,
            progression_window_type="rolling",
            progression_window_hours=24,
        )
    )
    transaction = PointsTransaction(
        child_id=child.id,
        points=-10,
        reason="Penalty: eviction",
        reason_key="penalty",
        reason_params={"name": "eviction", "penalty_id": pen.id},
        created_at=dt.datetime(2024, 3, 20, 12, 0, tzinfo=UTC),
    )
    storage.add_points_transaction(transaction)
    coord._record_penalty_occurrence(pen, transaction)

    with patch.object(mod.dt_util, "now", return_value=dt.datetime(2024, 3, 20, 12, 0, tzinfo=UTC)):
        for index in range(201):
            storage.add_points_transaction(
                PointsTransaction(
                    child_id=child.id,
                    points=-1,
                    reason=f"Unrelated {index}",
                )
            )

    state = coord._penalty_progression_state(pen, child.id)
    assert state is not None
    assert state["count"] == 1
    assert state["prefix_count"] == 1
    assert state["occurrences"] == []


def test_undo_latest_is_exact_and_preserves_previous_charges() -> None:
    coord, storage, _ = _make_system()
    child = run(coord.async_add_child("A"))
    child.points = 100
    storage.update_child(child)
    pen = run(
        coord.async_add_penalty(
            name="undo",
            points=10,
            progression_enabled=True,
            progression_window_type="rolling",
            progression_window_hours=24,
        )
    )
    run(coord.async_apply_penalty(pen.id, child.id))
    run(coord.async_apply_penalty(pen.id, child.id))
    run(coord.async_apply_penalty(pen.id, child.id))
    penalties = [tx for tx in storage.get_points_transactions() if tx.reason_params.get("penalty_id") == pen.id]
    latest = penalties[-1]
    run(coord.async_undo_transaction(latest.id))

    assert storage.get_child(child.id).points == 77
    assert len([tx for tx in storage.get_points_transactions() if tx.reason_params.get("penalty_id") == pen.id]) == 2
    state = coord._penalty_progression_state(pen, child.id)
    assert state["count"] == 2


def test_progressive_undo_preserves_negative_balance() -> None:
    coord, storage, _ = _make_system()
    child = run(coord.async_add_child("A"))
    child.points = -30
    child.total_penalties_received = 10
    child.career_score = -10
    storage.update_child(child)
    pen = run(
        coord.async_add_penalty(
            name="negative",
            points=10,
            progression_enabled=True,
            progression_window_type="rolling",
            progression_window_hours=24,
        )
    )
    transaction = PointsTransaction(
        child_id=child.id,
        points=-10,
        reason="Penalty: negative",
        reason_key="penalty",
        reason_params={"name": "negative", "penalty_id": pen.id},
        created_at=dt.datetime(2024, 3, 20, 12, 0, tzinfo=UTC),
    )
    storage.add_points_transaction(transaction)
    run(coord.async_undo_transaction(transaction.id))

    saved = storage.get_child(child.id)
    assert saved.points == -20
    assert saved.total_penalties_received == 0


def test_preview_is_authoritative_and_does_not_mutate_store() -> None:
    coord, storage, mod = _make_system()
    mod.dt_util._now = dt.datetime(2024, 3, 20, 12, 0, tzinfo=UTC)
    child = run(coord.async_add_child("A"))
    child.points = 100
    storage.update_child(child)
    pen = run(
        coord.async_add_penalty(
            name="preview",
            points=10,
            assigned_to=[child.id],
            progression_enabled=True,
            progression_window_type="rolling",
            progression_window_hours=24,
        )
    )
    run(coord.async_apply_penalty(pen.id, child.id))
    before = storage.export_data()

    preview = coord.penalty_previews_for_child(child.id)

    assert storage.export_data() == before
    assert preview == [
        {
            "penalty_id": pen.id,
            "next_points": 13,
            "count": 1,
            "expires_at": (dt.datetime(2024, 3, 21, 12, 0, tzinfo=UTC)).isoformat().replace("+00:00", "Z"),
            "warning_only": False,
            "warning_expires_at": None,
        }
    ]
