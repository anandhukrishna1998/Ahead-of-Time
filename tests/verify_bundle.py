"""Verify an imported bundle against ClickHouse from the independent source rows."""
import argparse
from datetime import datetime, timedelta
from pathlib import Path

import clickhouse_connect

from sentinel.bundle import read_bundle
from sentinel.storage import connect, features, load


def verify(client, path):
    manifest, tables = read_bundle(path)
    dataset = manifest["dataset_id"]
    # Running twice also exercises recovery from previously committed inserts.
    load(client, path)
    load(client, path)
    real_and_twin = dict(client.query(
        "SELECT source, count() FROM sentinel.agent_events FINAL WHERE dataset_id={d:String} GROUP BY source",
        parameters={"d": dataset}).result_rows)
    assert sum(real_and_twin.values()) == manifest["tables"]["agent_events"]["rows"]
    assert real_and_twin["agentlogs"] > 0 and real_and_twin["digital_twin"] > 0
    for gap in (row for row in tables["eval_truth"] if row["kind"] == "monitoring_interruption"):
        scenario = gap["scenario_id"]
        end = datetime.fromisoformat(gap["ends_at"])
        rows = list(features(client, dataset, scenario, end, 5).named_results())
        missing = [row for row in rows if row["workload_id"] == gap["workload_id"]]
        assert len(missing) == 5
        assert all(r["expected_sessions"] == 20 and r["audit_coverage"] == 0
                   and r["tool_calls"] is None and r["flagged_sessions"] is None for r in missing)
        assert any(r["audit_coverage"] == 1 for r in rows)
    # Choose a closed minute with a record delivered after the cutoff.
    events = [r for r in tables["agent_events"] if r["source"] == "digital_twin"]
    late = next(r for r in events if r["event_ts"][:16] < r["ingested_at"][:16]
                and datetime.fromisoformat(r["ingested_at"]).second > 0)
    bucket = datetime.fromisoformat(late["event_ts"]).replace(second=0, microsecond=0)
    cutoff = bucket + timedelta(minutes=1)
    matching = [r for r in events if r["scenario_id"] == late["scenario_id"]
                and r["workload_id"] == late["workload_id"] and r["event_ts"][:16] == late["event_ts"][:16]]
    visible = sum(datetime.fromisoformat(r["ingested_at"]) <= cutoff for r in matching)
    result = features(client, dataset, late["scenario_id"], cutoff, 1)
    observed = next(r for r in result.named_results() if r["workload_id"] == late["workload_id"])
    assert visible < len(matching) and observed["observed_events"] == visible
    print(f"Verified {real_and_twin}, 2 monitoring gaps, late-arrival cutoff and repeat import.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path)
    parser.add_argument("--bundle", type=Path, default=Path("build/sentinel-dataset.zip"))
    args = parser.parse_args()
    with (connect(args.config) if args.config else clickhouse_connect.get_client(interface="chdb")) as db:
        verify(db, args.bundle)
