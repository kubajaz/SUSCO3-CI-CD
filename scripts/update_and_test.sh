#!/bin/bash
set -euo pipefail

LABEL="${1:-base}"

# --- Configuration ---
LOCUST_BIN="/opt/locust-venv/bin/locust"
LOCUST_FILE="/root/TeaStore/examples/locust/locustfile.py"
PROM_URL="http://127.0.0.1:31974/api/v1/query"
RAPL_ENERGY="/sys/class/powercap/intel-rapl:0/energy_uj"
RAPL_MAX="/sys/class/powercap/intel-rapl:0/max_energy_range_uj"
CSV_FILE="/var/log/ert_results.csv"

USERS=10
SPAWN_RATE=5
DURATION="45s"
TARGET_POD_REGEX="teastore-webui.*"

# Route base/warmup-base to teastore (30080); head/warmup-head/commit SHAs to teastore-head (30081)
case "$LABEL" in
  base|baseline|warmup|warmup-base)
    NS="teastore"
    NODEPORT="30080"
    ;;
  *)
    NS="teastore-head"
    NODEPORT="30081"
    ;;
esac

TARGET_HOST="http://127.0.0.1:${NODEPORT}/tools.descartes.teastore.webui"

# --- Helper: Prometheus Instant Query ---
prom_query() {
  local query="$1"
  local ts="$2"
  curl -sG "$PROM_URL" \
    --data-urlencode "query=${query}" \
    --data-urlencode "time=${ts}" \
    | jq -r '.data.result[0].value[1] // "NaN"'
}

# --- Helper: Safe Float Delta ---
calc_delta() {
  local start_val="$1"
  local end_val="$2"
  if [[ "$start_val" == "NaN" || "$end_val" == "NaN" ]]; then
    echo "NaN"
  else
    awk -v s="$start_val" -v e="$end_val" 'BEGIN { printf "%.6f", (e - s) }'
  fi
}

# --- Warm-up Run (Unmeasured) ---
if [[ "$LABEL" == warmup* ]]; then
  echo "WARMUP label=${LABEL} ns=${NS} port=${NODEPORT}"
  "$LOCUST_BIN" -f "$LOCUST_FILE" --headless \
    -u "$USERS" -r "$SPAWN_RATE" -t "$DURATION" \
    --only-summary --host "$TARGET_HOST"
  exit 0
fi

# --- Pre-Run Snapshots ---
rapl_max=$(cat "$RAPL_MAX")
t_start=$(date +%s)
rapl_start=$(cat "$RAPL_ENERGY")

echo "START label=${LABEL} ns=${NS} t_start=${t_start}"

# --- Execute Fixed Locust Burst ---
"$LOCUST_BIN" -f "$LOCUST_FILE" --headless \
  -u "$USERS" -r "$SPAWN_RATE" -t "$DURATION" \
  --only-summary --host "$TARGET_HOST"

# --- Post-Run RAPL Snapshot ---
rapl_end=$(cat "$RAPL_ENERGY")
t_end=$(date +%s)
duration_s=$((t_end - t_start))

# Wrap-around-safe RAPL delta in Joules
rapl_host_j=$(awk -v s="$rapl_start" -v e="$rapl_end" -v m="$rapl_max" \
  'BEGIN { d = (e >= s) ? (e - s) : ((m - s) + e); printf "%.6f", d / 1e6 }')

# --- Wait for Kepler 5s Scrape Buffer ---
sleep 6
t_query_end=$((t_end + 5))

# --- Query Prometheus (Aggregate Namespace + Individual Pod) ---
q_ns="sum(kepler_pod_cpu_joules_total{pod_namespace=\"${NS}\", zone=\"package\"})"
q_pod="sum(kepler_pod_cpu_joules_total{pod_namespace=\"${NS}\", pod_name=~\"${TARGET_POD_REGEX}\", zone=\"package\"})"

ns_start=$(prom_query "$q_ns" "$t_start")
ns_end=$(prom_query "$q_ns" "$t_query_end")
kepler_ns_j=$(calc_delta "$ns_start" "$ns_end")

pod_start=$(prom_query "$q_pod" "$t_start")
pod_end=$(prom_query "$q_pod" "$t_query_end")
kepler_pod_j=$(calc_delta "$pod_start" "$pod_end")

# --- Append to CSV ---
if [[ ! -f "$CSV_FILE" ]]; then
  echo "timestamp_iso,label,namespace,t_start,t_end,duration_s,kepler_ns_j,kepler_pod_j,rapl_host_j" > "$CSV_FILE"
fi

ts_iso=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
row="${ts_iso},${LABEL},${NS},${t_start},${t_end},${duration_s},${kepler_ns_j},${kepler_pod_j},${rapl_host_j}"
echo "$row" >> "$CSV_FILE"

echo "LOGGED ${row}"