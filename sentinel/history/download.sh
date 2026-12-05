#!/usr/bin/env bash
# Download the AgentLogs subset used by Sentinel (~470 MB) into data/raw/.
# Source: https://huggingface.co/datasets/risenlab/agentlogs (RISEN Lab, CC BY 4.0)
set -euo pipefail
cd "$(dirname "$0")/../.."
B=https://huggingface.co/datasets/risenlab/agentlogs/resolve/main
mkdir -p data/raw/agent_sessions data/raw/agent_session_logs
for i in 0 1 2; do
  f=part_0000${i}_of_00003.parquet
  [ -f data/raw/agent_sessions/$f ] || curl -fL -o data/raw/agent_sessions/$f "$B/agent_sessions/$f" &
done
for i in 0 1; do   # 2 of 505 log shards; add more numbers here for more tool-call history
  f=part_0000${i}_of_00505.parquet
  [ -f data/raw/agent_session_logs/$f ] || curl -fL -o data/raw/agent_session_logs/$f "$B/agent_session_logs/$f" &
done
wait
echo "done: $(du -sh data/raw | cut -f1) in data/raw"
