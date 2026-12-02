#!/usr/bin/env bash
# Start (or restart) the RamCove evaluation worker w-h100-1 on the H100 host.
#
# Everything the worker uses lives under /workspace/ramcove on that host: code and Python (app/), model
# weights (models/), the worker's secret key (secrets/worker.env, root-only), logs and temp files. Nothing is
# installed into the system: the worker runs as a transient systemd unit, which does not survive a reboot,
# so run this script again after the host restarts. Engine containers are started by the worker through Docker.
#
#   bash /workspace/ramcove/app/infra/worker/start-worker-h100.sh          # start or restart
#   systemctl status ramcove-worker-h100                                   # state
#   tail -f /workspace/ramcove/logs/worker.log                             # log
#   systemctl stop ramcove-worker-h100                                     # stop
set -euo pipefail
R=${RAMCOVE_ROOT:-/workspace/ramcove}
UNIT=ramcove-worker-h100
ARGS=$R/app/config/engine_args/ramcove-p1-h100pcie-qwen38-27b-fp8@1.1.0.json

for f in "$R/secrets/worker.env" "$R/app/.venv/bin/python" "$ARGS" "$R/models/Qwen3.8-27B-FP8/config.json"; do
  [ -e "$f" ] || { echo "missing $f"; exit 1; }
done
mkdir -p "$R/logs/engine" "$R/tmp"

# The worker signs every request for one network, and the API refuses a signature made for another. Ask the
# API which network it serves (the dev chain, the test network or mainnet), unless it is set explicitly.
API=${RAMCOVE_API_ORIGIN:-http://127.0.0.1:8787}
NETWORK=${RAMCOVE_WORKER_NETWORK:-$(curl -fsS --max-time 20 "$API/v1/meta" \
  | "$R/app/.venv/bin/python" -c 'import json,sys; print(json.load(sys.stdin)["network"])')} \
  || { echo "could not read the network from $API/v1/meta; set RAMCOVE_WORKER_NETWORK"; exit 1; }
[ -n "$NETWORK" ] || { echo "no network from $API/v1/meta"; exit 1; }
echo "network: $NETWORK"

systemctl stop "$UNIT" 2>/dev/null || true
systemctl reset-failed "$UNIT" 2>/dev/null || true
# an engine the stopped worker started is orphaned and still holds the GPU's memory: remove it first
# (the API releases the job that worker held when the new worker asks for work, and it starts again)
docker ps -aq --filter label=ramcove=engine | xargs -r docker rm -f >/dev/null
systemd-run --unit "$UNIT" \
  --description "RamCove evaluation worker w-h100-1 (H100 PCIe; container isolation, interim)" \
  --working-directory "$R/app" \
  -p After=docker.service -p Requires=docker.service \
  -p Restart=always -p RestartSec=10 \
  -p EnvironmentFile="$R/secrets/worker.env" \
  -p StandardOutput=append:"$R/logs/worker.log" -p StandardError=append:"$R/logs/worker.log" \
  --setenv RAMCOVE_WORKER_ID=w-h100-1 \
  --setenv RAMCOVE_API_ORIGIN="$API" \
  --setenv RAMCOVE_WORKER_NETWORK="$NETWORK" \
  --setenv RAMCOVE_WORKER_PROVIDER=container-gpu \
  --setenv RAMCOVE_ENGINE_IMAGE=vllm/vllm-openai:v0.34.0 \
  --setenv RAMCOVE_ENGINE_ARGS_FILE="$ARGS" \
  --setenv RAMCOVE_MODEL_DIR="$R/models/Qwen3.8-27B-FP8" \
  --setenv RAMCOVE_ENGINE_LOG_DIR="$R/logs/engine" \
  --setenv TMPDIR="$R/tmp" --setenv HF_HOME="$R/cache/hf" --setenv HF_HUB_OFFLINE=1 \
  "$R/app/.venv/bin/python" -m ramcove_worker.main
sleep 3
systemctl is-active "$UNIT"
