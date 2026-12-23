# Copyright (c) 2026 MinchinWeb
"""Tests for heating-call detection and response."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.home_thermal_lab.calls import (
    Call,
    calls_from_states,
    respond,
    summarise,
)

T0 = datetime(2026, 11, 2, 6, 0, tzinfo=UTC)


def _row(minute: float, action: str, equipment: str = "", temp: float = 20.0):
    return {
        "last_updated": (T0 + timedelta(minutes=minute)).isoformat(),
        "attributes": {
            "hvac_action": action,
            "equipment_running": equipment,
            "current_temperature": temp,
        },
    }


def test_calls_and_stages():
    states = [
        _row(0, "idle"),
        _row(10, "heating", "auxHeat1,fan"),
        _row(20, "idle", "fan"),
        _row(40, "heating", "auxHeat1,fan"),
        _row(70, "heating", "auxHeat2,fan"),
        _row(85, "idle"),
    ]
    calls = calls_from_states(states, T0 + timedelta(hours=2))
    assert [c.minutes for c in calls] == [10, 45]
    assert [c.stage for c in calls] == ["low", "stepped"]
    assert calls[1].high_minutes == pytest.approx(15)


def test_response_lag_dip_rebound():
    call = Call(T0, T0 + timedelta(minutes=20), 0.0)
    series = [
        (T0 - timedelta(minutes=5), 20.0),
        (T0 + timedelta(minutes=4), 20.0),
        (T0 + timedelta(minutes=6), 20.1),
        (T0 + timedelta(minutes=20), 20.8),
        (T0 + timedelta(minutes=23), 20.9),
        (T0 + timedelta(minutes=35), 20.4),
        (T0 + timedelta(minutes=60), 20.6),
    ]
    r = respond(call, series)
    assert r.lag == pytest.approx(6)
    assert r.rise == pytest.approx(0.8)
    assert r.overshoot == pytest.approx(0.1)
    assert r.dip == pytest.approx(-0.4)
    assert r.dip_minutes == pytest.approx(15)
    assert r.rebound == pytest.approx(0.2)
    s = summarise([r])
    assert s["low"]["calls"] == 1
    assert s["stepped"]["calls"] == 0
    assert s["low"]["median_rise"] == pytest.approx(0.8)


def test_held_readings_keeps_gaps():
    from custom_components.home_thermal_lab.calls import held_readings

    def row(minute, state, **attributes):
        when = f"2026-11-01T00:{minute:02d}:00+00:00"
        return {
            "state": state,
            "last_changed": when,
            "last_updated": when,
            "attributes": attributes,
        }

    rows = [row(10, "unavailable"), row(0, "20.5"), row(20, "nan"), row(30, "19")]
    assert [v for _, v in held_readings(rows)] == [20.5, None, None, 19.0]
    rows = [row(0, "heat", current_temperature=20.5), row(10, "unavailable")]
    got = held_readings(rows, "current_temperature")
    assert [v for _, v in got] == [20.5, None]


def test_end_silences_follows_the_sensors_own_habit():
    from custom_components.home_thermal_lab.calls import end_silences

    hour = timedelta(hours=1)
    # every 15 minutes for a day, then nothing for 5 hours, then back
    chatty = [(T0 + k * hour / 4, 20.0) for k in range(97)]
    last = chatty[-1][0]
    back = (last + 5 * hour, 18.0)
    got = end_silences([*chatty, back], back[0] + hour)
    assert got == [*chatty, (last + hour, None), back]
    # still silent at the end of the window
    assert end_silences(chatty, last + 5 * hour)[-1] == (last + hour, None)
    assert end_silences(chatty, last + 2 * hour) == chatty
    # a slow sensor that holds 4 hours at a time is not silent after 6
    slow = [(T0 + 4 * k * hour, 20.0) for k in range(20)]
    assert end_silences(slow, slow[-1][0] + 6 * hour) == slow
    # one reading all week says nothing about its habit
    assert end_silences([(T0, 20.0)], T0 + 168 * hour) == [
        (T0, 20.0),
        (T0 + 4 * hour, None),
    ]
    assert end_silences([], T0) == []
    # an unavailable stretch is already unknown, however long
    out = [(T0, 20.0), (T0 + hour, None), (T0 + 90 * hour, 20.0)]
    assert end_silences(out, T0 + 91 * hour) == out


def test_attribute_updates_show_a_sensor_is_alive():
    from custom_components.home_thermal_lab.calls import end_silences, held_readings

    rows = [
        {
            "state": "20.5",
            "last_changed": T0.isoformat(),
            "last_updated": (T0 + timedelta(hours=k)).isoformat(),
        }
        for k in range(24)
    ]
    readings = held_readings(rows)
    assert end_silences(readings, T0 + timedelta(hours=24)) == readings


def test_reporting_is_unknown_while_the_thermostat_is_out():
    from custom_components.home_thermal_lab.calls import reporting

    states = ["heat", "unavailable", "off", "unknown"]
    rows = [
        {"state": s, "last_updated": (T0 + timedelta(minutes=k)).isoformat()}
        for k, s in enumerate(states)
    ]
    got = reporting(rows, T0 + timedelta(hours=1))
    assert [v for _, v in got] == [1.0, None, 1.0, None]


def test_heat_setpoints_reads_changes_only():
    from datetime import UTC, datetime

    from custom_components.home_thermal_lab.calls import heat_setpoints

    def row(minute, **attrs):
        when = datetime(2026, 11, 2, 6, minute, tzinfo=UTC).isoformat()
        return {"state": "heat", "last_updated": when, "attributes": attrs}

    rows = [
        row(10, temperature=21.0),
        row(0, temperature=19.0),
        row(20, temperature=21.0),
        row(30, target_temp_low=20.5),
        row(40),
    ]
    got = heat_setpoints(rows)
    assert [v for _, v in got] == [19.0, 21.0, 20.5]
    assert got[0][0].minute == 0
