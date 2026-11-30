#!/bin/bash
set -euo pipefail

LABEL="${1:-baseline}"
LOCUST_BIN="/opt/locust-venv/bin/locust"
LOCUST_FILE="/root/TeaStore/examples/locust/locustfile.py"
TARGET_HOST="http://127.0.0.1:30080/tools.descartes.teastore.webui"

USERS=10
SPAWN_RATE=5
DURATION="45s"

t_start=$(date +%s)
echo "START label=${LABEL} t_start=${t_start}"

"$LOCUST_BIN" \
  -f "$LOCUST_FILE" \
  --headless \
  -u "$USERS" \
  -r "$SPAWN_RATE" \
  -t "$DURATION" \
  --only-summary \
  --host "$TARGET_HOST"

t_end=$(date +%s)
echo "END label=${LABEL} t_end=${t_end} duration=$((t_end - t_start))s"