"""Rolling per-minute usage buckets that back hourly rate caps."""
from __future__ import annotations

import asyncio
import datetime

from state import USAGE_KEEP_MINUTES, State


def _state(tmp_path):
    state = State(tmp_path)
    state.data["usage_min"] = {}
    return state


def test_usage_window_sums_only_buckets_in_window(tmp_path):
    st = _state(tmp_path)
    now = datetime.datetime.now()
    st.data["usage_min"]["p1"] = {
        # 3 and 58 minutes ago — inside a 60-minute window.
        (now - datetime.timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M"):
            {"in": 100, "out": 50, "reqs": 1, "cost": 0.0},
        (now - datetime.timedelta(minutes=58)).strftime("%Y-%m-%dT%H:%M"):
            {"in": 0, "out": 0, "reqs": 2, "cost": 0.0},
        # 61 minutes ago — outside any 60-minute window.
        (now - datetime.timedelta(minutes=61)).strftime("%Y-%m-%dT%H:%M"):
            {"in": 0, "out": 0, "reqs": 9, "cost": 0.0},
    }
    hour = st.usage_hourly("p1")
    assert hour["reqs"] == 3
    assert hour["in"] == 100
    assert hour["out"] == 50
    assert st.usage_window("p1", 30)["reqs"] == 1
    assert st.usage_window("p1", 0) == {"in": 0, "out": 0, "reqs": 0, "cost": 0.0}


def test_usage_window_unknown_provider_is_zero(tmp_path):
    st = _state(tmp_path)
    assert st.usage_hourly("nope") == {"in": 0, "out": 0, "reqs": 0, "cost": 0.0}


def test_add_usage_writes_and_prunes_minute_buckets(tmp_path):
    async def exercise():
        st = _state(tmp_path)
        await st.add_usage("p1", 10, 5, cost_usd=0.01)
        buckets = st.data["usage_min"]["p1"]
        assert len(buckets) == 1
        key, bucket = next(iter(buckets.items()))
        assert key == st._minute_key()
        assert bucket["reqs"] == 1
        assert bucket["in"] == 10
        assert bucket["out"] == 5
        assert bucket["cost"] == 0.01
        assert st.usage_hourly("p1")["reqs"] == 1
        # Stale buckets far outside the keep window are pruned after the next write.
        stale = (datetime.datetime.now()
                 - datetime.timedelta(minutes=USAGE_KEEP_MINUTES + 5)).strftime("%Y-%m-%dT%H:%M")
        st.data["usage_min"]["p1"][stale] = {"in": 0, "out": 0, "reqs": 99, "cost": 0.0}
        await st.add_usage("p1", 1, 1)
        assert stale not in st.data["usage_min"]["p1"]
        bucket_reqs = sum(b["reqs"] for b in st.data["usage_min"]["p1"].values())
        assert 2 <= bucket_reqs < 99

    asyncio.run(exercise())
