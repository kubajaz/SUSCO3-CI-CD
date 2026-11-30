# Matrix benchmark

Four variants of the same matrix product `A @ B`. Each mode stands in for a different commit, from a clean `np.dot` to increasingly expensive code. Matrices are drawn after `np.random.seed(42)`, so the same size and seed always rebuild the same inputs.

The default matrix size is 4096, the seed is 42, and the mode runs 20 times. The script prints each run's duration and the average.

```bash
python3 matrix_benchmark.py --mode baseline
python3 matrix_benchmark.py --mode commit_reg_low
python3 matrix_benchmark.py --mode commit_reg_med
python3 matrix_benchmark.py --mode commit_reg_high
```

Extra flags: `--repeats`, `--size`, `--seed`.

The same flags work in Docker:

```bash
docker build -t matrix-benchmark .
docker run --rm matrix-benchmark --mode commit_reg_low
```

## TCP daemon

The Docker image runs the benchmark as a daemon by default. The listener is
bound to all pod/container interfaces on port `9000`.

```bash
docker run --rm -p 9000:9000 matrix-benchmark
printf '1\n' | nc 127.0.0.1 9000
```

Send only one of these commands in a TCP connection:

- `1`: baseline
- `2`: small regression (`commit_reg_low`)
- `3`: medium regression (`commit_reg_med`)
- `4`: big regression (`commit_reg_high`)

The benchmark settings can be passed to the daemon:

```bash
python3 matrix_benchmark.py --daemon --host 127.0.0.1 --port 9000 \
  --repeats 3 --size 512
```

## Kubernetes

Build and publish an image named where the cluster can pull it, update
`spec.template.spec.containers[].image` in `k8s/deployment.yaml`, then apply:

```bash
kubectl apply -f k8s/deployment.yaml
kubectl apply -f k8s/service.yaml
```

The service is a `LoadBalancer`. Get its external address and send a command:

```bash
kubectl get service matrix-benchmark
printf '1\n' | nc <EXTERNAL-IP> 9000
```

For a local cluster or to test before the external load balancer is allocated,
use port-forwarding:

```bash
kubectl port-forward service/matrix-benchmark 9000:9000
printf '1\n' | nc 127.0.0.1 9000
```

## Modes

The percentages are a rough size of the extra CPU time at the default matrix size. They depend on the BLAS library and the core count.

### `baseline`

Clean vectorised product: one `np.dot(A, B)` call. This is the reference, with no extra work.

### `commit_reg_low`

A small regression, about 5–10% more CPU time.

- an unnecessary copy of `A` before the multiply,
- a short loop that only scans every eighth row of that copy,
- a second multiply of a thin strip (about 4% of the rows); that strip result is discarded.

### `commit_reg_med`

A medium regression, about 15–20% more CPU time.

- the matrix is split into two horizontal blocks,
- each block is cast to `float64` with a copy, then multiplied on its own,
- the blocks are concatenated at the end,
- a strip of about 5% of the columns is multiplied again and that result is discarded.

### `commit_reg_high`

A large regression, about 30–50% more CPU time.

- the product is computed in nested loops: 3 row blocks by 2 blocks of the inner dimension,
- every tile gets a new buffer and is then copied once more,
- tile results are accumulated into the output matrix.


# TeaStore Energy Regression Testing (ERT) Pipeline

Service-level Energy Regression Testing pipeline for the TeaStore microservice on a single-node Debian 13 (`trixie`) Kubernetes host. Designed to determine the **smallest number of test runs ($n$)** required to reliably detect energy regressions in CI/CD using interleaved A/B benchmarking across two side-by-side namespaces (`teastore` as `HEAD~1` baseline, `teastore-head` as `HEAD` candidate).

---

## 1. Prerequisites & Setup

* **Host Stack:** Single-node Kubernetes (`mkctl`) with `kube-prometheus-stack` and Kepler deployed in the `monitoring` namespace (Prometheus exposed on NodePort `31974`), `jq`, and readable Intel RAPL counters (`/sys/class/powercap/intel-rapl:0/energy_uj`).
* **Locust Virtual Environment:**
  ```bash
  python3 -m venv /opt/locust-venv
  /opt/locust-venv/bin/pip install --upgrade pip locust
  ```
* **Host Webhook & Script:** Place `update_and_test.sh` at `/usr/local/bin/update_and_test.sh` (`chmod +x`) and expose it via the `webhook` daemon on port `9000` (`/hooks/trigger-tests?mode=<label>`).
* **CI/CD Workflow:** Place `trigger-server.yml` in `.github/workflows/` and configure the `WEBHOOK_TOKEN` repository secret. The workflow enforces sequential execution (`concurrency.cancel-in-progress: false`) so concurrent runs cannot corrupt measurements.

---

## 2. Helm Deployment & Regression Injection

Deploy `teastore-head` alongside the existing `teastore` (`30080`) namespace for true interleaved A/B execution:

```bash
# 1. Install candidate TeaStore release via Helm
helm install teastore-head examples/helm/ \
  --namespace teastore-head \
  --create-namespace

# 2. Expose teastore-head WebUI on NodePort 30081
mkctl -n teastore-head patch svc teastore-webui --type='json' \
  -p='[{"op": "replace", "path": "/spec/type", "value": "NodePort"}, {"op": "add", "path": "/spec/ports/0/nodePort", "value": 30081}]'

# 3. Inject realistic cache regression (teastore-head only)
mkctl -n teastore-head set env statefulset/teastore-head-image CACHE_SIZE=0
mkctl -n teastore-head rollout status statefulset/teastore-head-image
```

*(To revert the cache regression, run `mkctl -n teastore-head set env statefulset/teastore-head-image CACHE_SIZE-`.)*

---

## 3. How to Start & Test

* **Direct Headless Locust Check:**
  ```bash
  /opt/locust-venv/bin/locust \
    -f /root/TeaStore/examples/locust/locustfile.py \
    --headless -u 10 -r 5 -t 45s --only-summary \
    --host "http://127.0.0.1:30080/tools.descartes.teastore.webui"
  ```
* **Verify Prometheus & RAPL Endpoints:**
  ```bash
  curl -sG "http://127.0.0.1:31974/api/v1/query" \
    --data-urlencode 'query=sum(kepler_pod_cpu_joules_total{pod_namespace="teastore", zone="package"})' \
    | jq -r '.data.result[0].value[1] // "EMPTY"'

  cat /sys/class/powercap/intel-rapl:0/energy_uj /sys/class/powercap/intel-rapl:0/max_energy_range_uj
  ```
* **Manual Webhook Trigger:**
  ```bash
  curl -i -X POST \
    -H "X-Webhook-Token: <WEBHOOK_TOKEN>" \
    "http://127.0.0.1:9000/hooks/trigger-tests?mode=base"
  ```
* **Automated Interleaved Sweep (GitHub Actions):** Go to **Actions → Trigger Remote Tests → Run workflow** and set `label` (e.g., `head` or `cache-reg`), `warmup_rounds` (`1`–`2`), and `repetitions` (e.g., `15`). The workflow runs alternating warm-ups (`warmup-base`, `warmup-head`) followed by interleaved `base -> <label>` pairs with a `10s` cooldown between every run.
* **Inspect Logged Results:**
  ```bash
  column -t -s, /var/log/ert_results.csv
  ```

---

## 4. What `/usr/local/bin/update_and_test.sh` Does

1. **Namespace Routing:** Maps `base`, `baseline`, `warmup`, and `warmup-base` to `teastore` (`127.0.0.1:30080`), and all other labels (`head`, `cache-reg`, `warmup-head`, commit SHAs) to `teastore-head` (`127.0.0.1:30081`).
2. **Unmeasured Warm-up:** Any label matching `warmup*` runs the Locust burst to stabilize Java/Tomcat JIT compilation and caches, then exits without writing to the CSV.
3. **RAPL Bracketing:** Captures `t_start`, `energy_uj`, and `max_energy_range_uj` immediately before Locust, and `t_end` + `energy_uj` immediately after, calculating a wrap-around-safe `rapl_host_j` delta.
4. **Fixed Load Burst:** Executes headless Locust (`10` users, spawn rate `5`, `45s` duration) against the routed NodePort.
5. **Scrape-Buffered Prometheus Deltas:** Sleeps `6s` after `t_end`, then issues instant queries to `http://127.0.0.1:31974/api/v1/query` at `t_start` and `t_end + 5` for both aggregate namespace energy (`kepler_ns_j`) and target pod energy (`kepler_pod_j`, filtered by `TARGET_POD_REGEX`).
6. **CSV Logging:** Appends `timestamp_iso,label,namespace,t_start,t_end,duration_s,kepler_ns_j,kepler_pod_j,rapl_host_j` to `/var/log/ert_results.csv` and echoes the row to stdout.

---

## 5. Current Status

| Phase | Status | Details |
| :--- | :--- | :--- |
| **Testbed & Pipeline** | Done | Side-by-side Helm namespaces (`30080`/`30081`), interleaved `trigger-server.yml`, and wrap-safe RAPL + Kepler CSV logging verified. |
| **A/A Control Sweep** | Done | 15 interleaved pairs (30 runs) completed and archived to `/var/log/ert_aa_control.csv`. |
| **Cache Regression Smoke Test** | Done | `CACHE_SIZE=0` on `statefulset/teastore-head-image` (`TARGET_POD_REGEX=".*image.*"`) validated over 2 pairs: `kepler_pod_j` **+19.3%**, `kepler_ns_j` **+11.3%**, `rapl_host_j` **+1.8%**. |
| **Full `cache-reg` Sweep** | Next | Clear smoke rows from `/var/log/ert_results.csv`, run 15 pairs (`label=cache-reg`, `warmup_rounds=1`, `repetitions=15`), and archive to `/var/log/ert_cache_reg.csv`. |
| **Statistical & Power Analysis** | Pending | Compute baseline $CV$, A/A False Positive Rate, and bootstrap Power vs. $n$ curves (Student's t-test $p < 0.05$ + Cohen's $d \ge 0.8$) across all three granularities, followed by optional Small/Medium/Large synthetic regressions in `teastore-webui`. |