"""Streamlit operator dashboard for Sentinel."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from sentinel.agent.validator import persist_approval
from sentinel.agent.workflow import investigate_and_prescribe
from sentinel.config import get_settings
from sentinel.data.scenario import ScenarioSpec, generate_and_ingest
from sentinel.forecasting.pipeline import run_forecast_cycle
from sentinel.simulator.graph import graph_summary
from sentinel.simulator.twin import TwinState, apply_action, record_result, score_actions
from sentinel.storage.client import get_client
from sentinel.storage.queries import compute_features_1m, load_forecast

st.set_page_config(page_title="Sentinel", page_icon="🛡️", layout="wide")
settings = get_settings()


def _init_state() -> None:
    if "twin" not in st.session_state:
        st.session_state.twin = TwinState(scenario_id=settings.default_scenario_id)
    if "last_investigation" not in st.session_state:
        st.session_state.last_investigation = None
    if "cutoff" not in st.session_state:
        st.session_state.cutoff = None
    if "scenario_ready" not in st.session_state:
        st.session_state.scenario_ready = False
    if "shared_cycle" not in st.session_state:
        st.session_state.shared_cycle = None
    if "shared_investigation" not in st.session_state:
        st.session_state.shared_investigation = None


def shared_mode() -> None:
    """Operator view on shared sessions_hourly + AgentLogs → forecasts/agent_outputs."""
    from datetime import timedelta

    from sentinel.agent.shared_workflow import investigate_shared
    from sentinel.forecasting.shared_pipeline import run_shared_forecast_cycle
    from sentinel.storage.shared import load_shared_forecast, read_hourly_history

    st.subheader("Shared AgentLogs / sessions_hourly")
    st.caption("Writes to sentinel.forecasts and sentinel.agent_outputs on ClickHouse Cloud.")

    if st.button("Run Timestral on train→holdout origin", type="primary"):
        with st.spinner("Forecasting shared series…"):
            st.session_state.shared_cycle = run_shared_forecast_cycle(
                series_ids=("all", "claude-sonnet", "gpt"),
                lookback_hours=168,
                horizon_hours=24,
            )

    cycle = st.session_state.shared_cycle
    if not cycle:
        st.info("Run a shared forecast cycle to populate forecasts.")
        return

    st.write(
        {
            "origin": str(cycle["origin"]),
            "forecast_rows_written": cycle["forecast_rows_written"],
            "alerts": cycle["alert_dicts"],
        }
    )
    series = st.selectbox("Series", list(cycle["forecasts"].keys()))
    fc = cycle["forecasts"][series]
    hist = read_hourly_history(series, cycle["origin"], lookback_hours=72)
    fig = go.Figure()
    if not hist.empty:
        fig.add_trace(
            go.Scatter(x=hist["bucket"], y=hist["incidents"], name="observed incidents", mode="lines")
        )
    future_x = [cycle["origin"] + timedelta(hours=s) for s in range(1, fc.horizon + 1)]
    if "incidents" in fc.quantiles:
        fig.add_trace(go.Scatter(x=future_x, y=fc.quantiles["incidents"][0.9], name="q90", line=dict(dash="dot")))
        fig.add_trace(go.Scatter(x=future_x, y=fc.quantiles["incidents"][0.5], name="q50"))
        fig.add_trace(go.Scatter(x=future_x, y=fc.quantiles["incidents"][0.1], name="q10", line=dict(dash="dot")))
    fig.update_layout(title=f"Incidents — {series} ({fc.model_id})", height=360)
    st.plotly_chart(fig, use_container_width=True)

    if st.button("Investigate + prescribe (writes agent_outputs)"):
        alerts = cycle["alerts"]
        pick = next((a for a in alerts if a.workload_id == series), alerts[0] if alerts else None)
        with st.spinner("Investigating…"):
            st.session_state.shared_investigation = investigate_shared(
                series_id=series,
                forecast_id=fc.forecast_id,
                origin=cycle["origin"],
                alert_severity=pick.severity if pick else "elevated",
                alert_reason=pick.reason if pick else "manual_review",
            )
    inv = st.session_state.shared_investigation
    if inv:
        st.json(inv["proposal"])
        st.caption(f"run_id={inv['run_id']} trace={inv.get('trace_id')}")
        stored = load_shared_forecast(fc.forecast_id)
        st.write(f"forecast rows in CH for this id: {len(stored)}")


def ensure_schema() -> None:
    ch = get_client()
    ch.apply_ddl()


def bootstrap_scenario(seed: int, scenario_id: str) -> dict:
    spec = ScenarioSpec(scenario_id=scenario_id, seed=seed)
    payload = generate_and_ingest(spec)
    st.session_state.twin = TwinState(scenario_id=scenario_id)
    st.session_state.scenario_ready = True
    st.session_state.onset = payload["onset"]
    st.session_state.start_ts = payload["spec"].start_ts
    # Default cutoff: 15 minutes before incident (lead-time demo)
    st.session_state.cutoff = payload["onset"] - timedelta(minutes=15)
    return payload


def forecast_panel(features: pd.DataFrame, forecasts: dict, workload: str) -> None:
    fc = forecasts.get(workload)
    if fc is None:
        st.info("No forecast for this workload yet.")
        return
    hist = features[features["workload_id"] == workload].sort_values("bucket")
    fig = go.Figure()
    if not hist.empty:
        fig.add_trace(
            go.Scatter(
                x=hist["bucket"],
                y=hist["flagged_sessions"],
                name="observed flagged_sessions",
                mode="lines",
            )
        )
    origin = st.session_state.cutoff
    steps = list(range(1, fc.horizon + 1))
    future_x = [origin + timedelta(minutes=s) for s in steps]
    q10 = fc.quantiles["flagged_sessions"][0.1]
    q50 = fc.quantiles["flagged_sessions"][0.5]
    q90 = fc.quantiles["flagged_sessions"][0.9]
    fig.add_trace(go.Scatter(x=future_x, y=q90, name="q90", line=dict(dash="dot")))
    fig.add_trace(go.Scatter(x=future_x, y=q50, name="q50"))
    fig.add_trace(go.Scatter(x=future_x, y=q10, name="q10", line=dict(dash="dot")))
    fig.add_hline(y=settings.flagged_q90_threshold, line_dash="dash", annotation_text="q90 threshold")
    if st.session_state.get("onset"):
        fig.add_vline(x=st.session_state.onset, line_dash="dash", annotation_text="incident onset")
    fig.update_layout(
        title=f"Timestral flagged_sessions — {workload} ({fc.model_id})",
        height=380,
        margin=dict(l=20, r=20, t=40, b=20),
    )
    st.plotly_chart(fig, use_container_width=True)
    st.caption(
        f"Forecast {fc.forecast_id} · latency {fc.latency_ms:.0f} ms · "
        "q90 threshold crossing is an escalation heuristic, not a calibrated breach probability."
    )


def main() -> None:
    _init_state()
    st.title("Sentinel")
    st.subheader("Predictive AI security control plane for agent populations")

    mode = st.sidebar.radio("Data mode", ["Shared Cloud tables", "Synthetic twin"], index=0)
    if mode == "Shared Cloud tables":
        shared_mode()
        return

    with st.sidebar:
        st.header("Setup")
        scenario_id = st.text_input("Scenario ID", settings.default_scenario_id)
        seed = st.number_input("Seed", value=settings.scenario_seed, step=1)
        if st.button("Apply schema + load synthetic scenario", type="primary"):
            with st.spinner("Loading ClickHouse + generating twin…"):
                try:
                    ensure_schema()
                    payload = bootstrap_scenario(int(seed), scenario_id)
                    st.success(
                        f"Ingested {payload['n_events']} events / {payload['n_agents']} agents"
                    )
                except Exception as exc:  # noqa: BLE001
                    st.error(f"Setup failed: {exc}")

        if st.session_state.cutoff and st.session_state.start_ts:
            minutes = int(
                (st.session_state.cutoff - st.session_state.start_ts).total_seconds() // 60
            )
            minutes = st.slider(
                "Replay cutoff (minutes from start)",
                min_value=30,
                max_value=170,
                value=max(30, minutes),
            )
            st.session_state.cutoff = st.session_state.start_ts + timedelta(minutes=minutes)

        st.divider()
        st.markdown(
            "**Stack:** ClickHouse · Timestral · Mistral Large · Langfuse  \n"
            "Actions apply only inside the digital twin."
        )

    if not st.session_state.scenario_ready:
        st.info("Load a synthetic scenario from the sidebar to begin the replay.")
        return

    cutoff: datetime = st.session_state.cutoff
    tabs = st.tabs(["Live", "Forecast", "Decision", "Baselines"])

    # --- Live ---
    with tabs[0]:
        features = compute_features_1m(scenario_id, cutoff, lookback_minutes=180)
        c1, c2, c3, c4 = st.columns(4)
        if features.empty:
            st.warning("No features before cutoff.")
        else:
            latest = features.sort_values("bucket").groupby("workload_id").tail(1)
            c1.metric("Workloads", latest["workload_id"].nunique())
            c2.metric("Flagged sessions (latest)", int(latest["flagged_sessions"].sum()))
            c3.metric("Alert rate mean", f"{latest['alert_rate'].mean():.1f}")
            c4.metric("Audit coverage min", f"{latest['audit_coverage'].min():.2f}")
            st.dataframe(latest, use_container_width=True)

            wl = st.selectbox("Workload graph", sorted(features["workload_id"].unique()))
            g = graph_summary(scenario_id, wl, cutoff)
            st.json(g)

    # --- Forecast ---
    with tabs[1]:
        if st.button("Run Timestral forecast cycle"):
            with st.spinner("Forecasting…"):
                result = run_forecast_cycle(scenario_id, cutoff, include_persistence=True)
                st.session_state.forecast_result = result
        result = st.session_state.get("forecast_result")
        if result:
            st.write("Screen alerts", result["alert_dicts"])
            workloads = list(result["forecasts"].keys())
            if workloads:
                wl = st.selectbox("Forecast workload", workloads, key="fc_wl")
                forecast_panel(result["features"], result["forecasts"], wl)

    # --- Decision ---
    with tabs[2]:
        result = st.session_state.get("forecast_result")
        if not result or not result["alerts"]:
            st.warning("Run a forecast that triggers a screen alert first.")
        else:
            alert = sorted(
                result["alerts"],
                key=lambda a: (
                    0 if a.workload_id == "workload_2" else 1,
                    0 if "flagged" in a.reason or "alert_rate" in a.reason else 1,
                ),
            )[0]
            st.write(
                f"Investigating **{alert.workload_id}** — {alert.reason} "
                f"(value={alert.value:.2f}, threshold={alert.threshold})"
            )
            if st.button("Investigate with Sentinel agent"):
                with st.spinner("Evidence → prescribe…"):
                    inv = investigate_and_prescribe(
                        scenario_id=scenario_id,
                        workload_id=alert.workload_id,
                        cutoff=cutoff,
                        forecast_id=alert.forecast_id,
                        alert_severity=alert.severity,
                    )
                    st.session_state.last_investigation = inv
            inv = st.session_state.last_investigation
            if inv:
                prop = inv["proposal"]
                st.subheader("Recommendation")
                st.json(prop)
                st.write("Ranked options", inv["ranked_options"])
                if inv.get("trace_id"):
                    st.caption(f"Langfuse trace: {inv['trace_id']}")
                col_a, col_b = st.columns(2)
                if col_a.button("Approve (digital twin only)", type="primary"):
                    pid = inv["payload"]["proposal_id"]
                    persist_approval(pid, scenario_id, "approved", reason="operator demo")
                    score = next(
                        (
                            r
                            for r in inv["ranked_options"]
                            if r["action"] == prop["proposed_action"]
                        ),
                        {"security_impact": 0, "disruption_cost": 0, "review_cost": 0},
                    )
                    apply_action(
                        st.session_state.twin,
                        prop["proposed_action"],
                        prop.get("affected_scope") or [alert.workload_id],
                        score,
                    )
                    record_result(
                        scenario_id,
                        pid,
                        prop["proposed_action"],
                        True,
                        st.session_state.twin,
                        inv.get("trace_id", ""),
                    )
                    st.success(
                        f"Applied in twin · state={st.session_state.twin.fingerprint()}"
                    )
                if col_b.button("Reject"):
                    persist_approval(
                        inv["payload"]["proposal_id"],
                        scenario_id,
                        "rejected",
                        reason="operator rejected",
                    )
                    st.warning("Rejection recorded; twin unchanged.")

    # --- Baselines ---
    with tabs[3]:
        st.markdown(
            """
            Run `python -m sentinel.backtest` for paired M0 vs M3 holdout metrics.
            A plain UI with a measured backtest beats a slick demo with no numbers.
            """
        )
        twin = st.session_state.twin
        st.write(
            {
                "security_pressure": twin.security_pressure,
                "tasks_completed": twin.tasks_completed,
                "reviews_used": twin.reviews_used,
                "paused": list(twin.paused_sessions),
                "restricted": list(twin.restricted_workloads),
                "hash": twin.fingerprint(),
            }
        )


if __name__ == "__main__":
    main()
