#!/usr/bin/env bash
set -euo pipefail

region=$1
visitor_ip=$2
base=/opt/sentinel-live
release=$(pwd -P)
service=sentinel-live.service
endpoint=/opt/sentinel-timestral/endpoint.json
config=/etc/sentinel-live/clickhouse.json
langfuse=/etc/sentinel-live/langfuse.json
unit=/etc/systemd/system/$service
venv=$base/venv
py=$venv/bin/python

[[ $release =~ ^/opt/sentinel-live/releases/[a-f0-9]{64}$ ]]
if ! command -v python3.11 >/dev/null; then
    dnf -y install python3.11 python3.11-pip
fi
if ! id sentinel-live >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --shell /sbin/nologin sentinel-live
fi
install -d -m 0750 -o root -g sentinel-live /etc/sentinel-live
install -d -m 0750 -o sentinel-live -g sentinel-live /var/lib/sentinel-live
runuser -u sentinel-live -- test -r "$endpoint"
runuser -u sentinel-live -- test -r "$release/build/sentinel-dataset.zip"
if ! "$py" -c 'from importlib.metadata import version; import clickhouse_connect; assert version("clickhouse-connect") == "1.14.0"' 2>/dev/null; then
    python3.11 -m venv "$venv"
    PIP_DISABLE_PIP_VERSION_CHECK=1 "$py" -m pip install --retries 3 --timeout 20 --no-cache-dir 'clickhouse-connect==1.14.0'
fi
PYTHONDONTWRITEBYTECODE=1 "$py" -c 'from sentinel.live import LiveConsole; from sentinel.agent_risk import AgentRisk; from sentinel.risk_timestral import RiskTimestral; from sentinel.risk_observability import RiskObserver; from sentinel.surge.dashboard import DashboardSurge'

umask 077
scratch=$(mktemp -d "$base/.install.XXXXXX")
new_config=$(mktemp /etc/sentinel-live/.clickhouse.XXXXXX)
new_langfuse=$(mktemp /etc/sentinel-live/.langfuse.XXXXXX)
new_unit=$(mktemp /etc/systemd/system/.sentinel-live.XXXXXX)
old_release=$(readlink "$base/current" || true)
was_active=0
if systemctl is-active --quiet "$service"; then was_active=1; fi
switch_started=0

cleanup() {
    result=$?
    trap - EXIT
    set +e
    if [[ $result != 0 && $switch_started == 1 ]]; then
        systemctl stop "$service"
        if [[ -n $old_release ]]; then
            ln -s "$old_release" "$scratch/restore-link"
            mv -Tf "$scratch/restore-link" "$base/current"
        else
            rm -f -- "$base/current"
        fi
        if [[ -f $scratch/old-config ]]; then
            install -m 0640 -o root -g sentinel-live "$scratch/old-config" "$new_config"
            mv -Tf "$new_config" "$config"
        else
            rm -f -- "$config"
        fi
        if [[ -f $scratch/old-langfuse ]]; then
            install -m 0640 -o root -g sentinel-live "$scratch/old-langfuse" "$new_langfuse"
            mv -Tf "$new_langfuse" "$langfuse"
        else
            rm -f -- "$langfuse"
        fi
        if [[ -f $scratch/old-unit ]]; then
            install -m 0644 "$scratch/old-unit" "$new_unit"
            mv -Tf "$new_unit" "$unit"
        else
            rm -f -- "$unit"
        fi
        systemctl daemon-reload
        if [[ $was_active == 1 ]]; then systemctl start "$service"; fi
    fi
    rm -f -- "$new_config" "$new_langfuse" "$new_unit"
    rm -rf -- "$scratch"
    exit "$result"
}
trap cleanup EXIT

aws secretsmanager get-secret-value --secret-id sentinel/live/clickhouse --region "$region" \
    --query SecretString --output text --no-cli-pager > "$new_config"
aws secretsmanager get-secret-value --secret-id sentinel/live/langfuse --region "$region" \
    --query SecretString --output text --no-cli-pager > "$new_langfuse"
PYTHONDONTWRITEBYTECODE=1 "$py" -c 'from sentinel.risk_observability import LangfuseTransport; import sys; LangfuseTransport.from_file(sys.argv[1])' "$new_langfuse"
"$py" - "$new_config" <<'PY'
import json
import sys
from pathlib import Path
config = json.loads(Path(sys.argv[1]).read_text())
if not all(isinstance(config.get(key), str) and config[key] for key in ("host", "username", "password")):
    raise SystemExit("The live ClickHouse secret is missing connection fields")
PY
chown root:sentinel-live "$new_config" "$new_langfuse"
chmod 0640 "$new_config" "$new_langfuse"
cat > "$new_unit" <<UNIT
[Unit]
Description=Sentinel live agents and operator console
Wants=network-online.target
After=network-online.target
[Service]
User=sentinel-live
Group=sentinel-live
WorkingDirectory=/opt/sentinel-live/current
ExecStart=/opt/sentinel-live/venv/bin/python -m sentinel.live --port 8765 --visitor-ip $visitor_ip --bundle /opt/sentinel-live/current/build/sentinel-dataset.zip --journal /var/lib/sentinel-live/live.sqlite3 --clickhouse-config /etc/sentinel-live/clickhouse.json --timestral-endpoint /opt/sentinel-timestral/endpoint.json --langfuse-config /etc/sentinel-live/langfuse.json --surge-model-python /opt/sentinel-timestral/venv/bin/python --surge-model-root /opt/sentinel-timestral/models
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=HF_HUB_OFFLINE=1
Environment=HF_HUB_DISABLE_TELEMETRY=1
Restart=on-failure
RestartSec=4
TimeoutStopSec=85
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectSystem=strict
ReadWritePaths=/var/lib/sentinel-live
CapabilityBoundingSet=
IPAddressDeny=169.254.169.254/32
[Install]
WantedBy=multi-user.target
UNIT
chmod 0644 "$new_unit"

ready() {
    "$py" - "$1" "$visitor_ip" <<'PY'
import json
import math
import sys
import time
from urllib.request import build_opener, ProxyHandler

opener = build_opener(ProxyHandler({}))
def get(path):
    with opener.open("http://127.0.0.1:8765/" + path, timeout=3) as response:
        return json.load(response)

def scored_with_timestral(agent, cutoff):
    forecast = agent.get("timestral") or {}
    values = [forecast.get(key) for key in ("q10", "q50", "q90")]
    return (agent.get("score_mode") == "telemetry_timestral"
            and forecast.get("origin") == forecast.get("target_start") == cutoff
            and all(type(value) in (float, int) and math.isfinite(value) for value in values)
            and values[0] <= values[1] <= values[2])

deadline = time.monotonic() + int(sys.argv[1])
while time.monotonic() < deadline:
    try:
        health, state = get("health"), get("api/state")
        risk, surge = get("api/agent-risk"), get("api/surge")
        if (health["service"] == "sentinel-live" and health["run_id"] == state["run_id"]
                and state["storage"]["status"] == "connected"
                and risk.get("status") == "ready"
                and risk.get("model", {}).get("timestral_used") is True
                and risk.get("evaluation", {}).get("timestral_scored_windows", 0) > 0
                and any(scored_with_timestral(a, risk["as_of"]) for a in risk["agents"])
                and surge.get("status") == "ready"
                and all(len(surge.get("series", {}).get(s, {}).get("forecast", [])) == 24
                        for s in ("all", "claude-sonnet", "claude-opus", "gpt"))
                and any(e["type"] == "tool_call" for e in state["events"])):
            with opener.open(f"http://{sys.argv[2]}:8766/api/surge", timeout=3) as response:
                visitor = json.load(response)
                detail = visitor.get("detail", {})
                if (response.headers.get("X-Sentinel-View") == "public" and visitor["access"] == "public"
                        and all(len(detail.get(s, {}).get("forecast", [])) == 48
                                and len(detail.get(s, {}).get("past", [])) == 168
                                for s in ("all", "claude-sonnet", "claude-opus", "gpt"))):
                    break
    except (OSError, ValueError, KeyError):
        pass
    time.sleep(2)
else:
    raise SystemExit("Live workers, storage, Timestral-scored ten-minute agent risk or expanded Surge forecasts did not become ready")
PY
}

if [[ $old_release == "$release" && $was_active == 1 ]] && cmp -s "$config" "$new_config" \
        && cmp -s "$langfuse" "$new_langfuse" && cmp -s "$unit" "$new_unit" && ready 8; then
    systemctl enable "$service"
    exit 0
fi
if [[ -f $config ]]; then cp "$config" "$scratch/old-config"; fi
if [[ -f $langfuse ]]; then cp "$langfuse" "$scratch/old-langfuse"; fi
if [[ -f $unit ]]; then cp "$unit" "$scratch/old-unit"; fi
ln -s "$release" "$scratch/release-link"
switch_started=1
mv -Tf "$new_config" "$config"
mv -Tf "$new_langfuse" "$langfuse"
mv -Tf "$new_unit" "$unit"
mv -Tf "$scratch/release-link" "$base/current"
systemctl daemon-reload
systemctl restart "$service"
ready 600
systemctl enable "$service"
echo "Sentinel live agent and ClickHouse health checks passed."
