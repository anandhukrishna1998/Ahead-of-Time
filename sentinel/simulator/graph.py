"""Observed interaction graph summaries (association, not causation)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import networkx as nx

from sentinel.storage.client import ClickHouseClient, get_client
from sentinel.storage.queries import get_graph_edges


def graph_summary(
    scenario_id: str,
    workload_id: str,
    cutoff: datetime,
    window_minutes: int = 30,
    client: ClickHouseClient | None = None,
) -> dict[str, Any]:
    edges = get_graph_edges(
        scenario_id, workload_id, cutoff, window_minutes=window_minutes, client=client
    )
    g = nx.Graph()
    flagged = nx.Graph()
    for e in edges:
        a, b = e["agent_id"], e["peer_agent_id"]
        if not a or not b:
            continue
        g.add_edge(a, b, weight=int(e["edge_weight"]))
        if int(e["denied_weight"]) > 0:
            flagged.add_edge(a, b, weight=int(e["denied_weight"]))

    largest = 0
    if flagged.number_of_nodes():
        largest = max(len(c) for c in nx.connected_components(flagged))

    return {
        "workload_id": workload_id,
        "nodes": g.number_of_nodes(),
        "edges": g.number_of_edges(),
        "flagged_nodes": flagged.number_of_nodes(),
        "flagged_edges": flagged.number_of_edges(),
        "flagged_component_size": largest,
        "note": "Associations from shared-resource / peer events — not causal attribution",
        "sample_edges": [
            {"a": u, "b": v, "denied": d.get("weight", 0)}
            for u, v, d in list(flagged.edges(data=True))[:12]
        ],
    }


def store_graph_features(
    scenario_id: str,
    workload_id: str,
    bucket: datetime,
    summary: dict[str, Any],
    client: ClickHouseClient | None = None,
) -> None:
    ch = client or get_client()
    ch.insert_dicts(
        "graph_features",
        [
            {
                "scenario_id": scenario_id,
                "bucket": bucket,
                "workload_id": workload_id,
                "flagged_component_size": int(summary["flagged_component_size"]),
                "flagged_edge_count": int(summary["flagged_edges"]),
                "growth_rate": 0.0,
                "computed_at": datetime.now(timezone.utc),
            }
        ],
        columns=[
            "scenario_id",
            "bucket",
            "workload_id",
            "flagged_component_size",
            "flagged_edge_count",
            "growth_rate",
            "computed_at",
        ],
    )
