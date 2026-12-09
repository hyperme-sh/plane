from datetime import UTC, datetime, timedelta

from hypermesh_service.threshold_suggestions import SeriesRun, suggest_series_limits


ACTIVE = {"decode_lower_tolerance": 0.10, "max_relative_spread": 0.20, "thermal_slack_c": 15}
BASE = datetime(2026, 1, 1, tzinfo=UTC)


def sample(host, day, rate=95, *, hour=0):
    return SeriesRun(f"{host}-{day}-{hour}", host, BASE + timedelta(days=day, hours=hour),
                     rate, 0, 100, None, None)


def test_repeated_runs_on_one_host_cannot_propose_limits():
    result = suggest_series_limits([sample("a", day) for day in range(4)], ACTIVE)
    assert result["status"] == "insufficient_coverage"
    assert result["run_count"] == 4
    assert result["host_count"] == 1
    assert result["changes"] == {}


def test_proposal_replays_boundaries_and_does_not_invent_thermal_data():
    runs = [sample("a", 0), sample("a", 1), sample("b", 0, 85), sample("b", 1, 85),
            sample("b", 0, 10, hour=0)]
    # The same UTC day contributes one run, with later completions taking precedence.
    runs[2] = sample("b", 0, 85, hour=1)
    result = suggest_series_limits(runs, ACTIVE)
    assert result["status"] == "advisory"
    assert result["run_count"] == 4
    assert result["repeated_host_count"] == 2
    assert result["replay"] == {"pass_to_fail": 0, "fail_to_pass": 2}
    assert "thermal_slack_c" not in result["changes"]
    assert ACTIVE["decode_lower_tolerance"] == 0.10


def test_native_replay_proposes_both_decode_bounds_only():
    from hypermesh_service.threshold_suggestions import NativeRun

    runs = [NativeRun(f"{host}-{day}", host, BASE + timedelta(days=day), 85, 120, 100)
            for host in ("metal-a", "metal-b") for day in (0, 1)]
    active = {"decode_lower_tolerance": 0.10, "decode_upper_tolerance": 0.10}
    result = suggest_series_limits(runs, active)
    assert result["changes"] == {
        "decode_lower_tolerance": {"active": 0.10, "suggested": 0.15},
        "decode_upper_tolerance": {"active": 0.10, "suggested": 0.20},
    }
    assert result["replay"] == {"pass_to_fail": 0, "fail_to_pass": 4}
