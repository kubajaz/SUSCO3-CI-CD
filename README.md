# Energy Regression Testing (ERT) Pipeline — Project Handover

## 1. Executive Summary & Research Goal

This project empirically determines the **smallest number of CI/CD test runs ($n$)** per commit pair (`HEAD~1` vs. `HEAD`) required to reliably detect energy regressions (e.g., Student's t-test $p < 0.05$, Cohen's $d \ge 0.8$) without incurring prohibitive CI/CD wall-clock overhead.

To prevent build heat, CPU frequency scaling, and runner noise from polluting measurements, **CI orchestration is decoupled from the System Under Test (SUT)**:

* **Orchestrator:** GitHub Actions (`ubuntu-latest`) enforces sequential execution (`concurrency.cancel-in-progress: false`), runs unmeasured warm-ups, and paces interleaved `base -> candidate` triggers with cooldowns.
* **Measurement Node (SUT):** A single-node Debian 13 (`trixie`) Kubernetes host (`mkctl`) runs the workloads and records energy at three granularities: **aggregate namespace (`kepler_ns_j`)**, **target pod (`kepler_pod_j`)**, and **whole-host CPU package RAPL (`rapl_host_j`)**.

The repository currently contains **two complementary test workloads**:

1. **TeaStore Microservice (Realistic Service-Level ERT):** Side-by-side Kubernetes namespaces (`teastore` vs. `teastore-head`) driven by headless Locust to test real-world regressions (e.g., disabling image caching).
2. **Matrix Benchmark (Controlled Synthetic Workload):** A deterministic NumPy matrix-multiplication service (`A @ B`, `size=4096`, `seed=42`) with four built-in regression tiers (`baseline`, `low`, `med`, `high`) to measure how minimum $n$ scales with effect size.

---

## 2. Current Project Status

| Workstream / Phase | Status | Artifacts & Key Results |
| :--- | :--- | :--- |
| **TeaStore Testbed & CI Pipeline** | **Done** | Side-by-side Helm namespaces (`30080` / `30081`), `trigger-server.yml`, and wrap-safe RAPL + Kepler CSV logging in `/usr/local/bin/update_and_test.sh` verified. |
| **TeaStore A/A Control Sweep** | **Done** | 15 interleaved pairs (30 runs) completed and archived at `/var/log/ert_aa_control.csv`. |
| **TeaStore `cache-reg` Smoke Test** | **Done** | `CACHE_SIZE=0` on `statefulset/teastore-head-image` (`TARGET_POD_REGEX=".*image.*"`) validated over 2 pairs: `kepler_pod_j` **+19.3%**, `kepler_ns_j` **+11.3%**, `rapl_host_j` **+1.8%**. |
| **Matrix Benchmark Workload** | **Ready** | Python CLI, Dockerfile (TCP daemon on port `9000`), and K8s manifests (`k8s/deployment.yaml`, `k8s/service.yaml`) implemented with 4 commit modes. |
| **TeaStore Full `cache-reg` Sweep** | **Next** | Clear smoke rows from `/var/log/ert_results.csv`, run 15 pairs (`label=cache-reg`, `warmup_rounds=2`, `repetitions=15`), and archive to `/var/log/ert_cache_reg.csv`. |
| **Statistical & Power Analysis** | **Pending** | Build Python bootstrap analysis on `ert_aa_control.csv` and `ert_cache_reg.csv` to compute baseline $CV$, False Positive Rate (FPR), and Power vs. $n$ curves. |
| **Matrix Benchmark ERT Integration** | **Pending** | Wire `matrix-benchmark` modes (`1`–`4`) into the Kepler/RAPL sweep harness to map minimum $n$ across Small / Medium / Large synthetic regressions. |

---

## 3. Infrastructure & File Inventory

| Component | Location / Endpoint | Role |
| :--- | :--- | :--- |
| **Kubernetes Host** | Debian 13 (`trixie`), CLI: `mkctl` | Single-node cluster hosting workloads and monitoring |
| **Prometheus (Kepler)** | `http://127.0.0.1:31974/api/v1/query` | NodePort `31974` in `monitoring` namespace (`kube-prometheus-stack`) |
| **Intel RAPL** | `/sys/class/powercap/intel-rapl:0/energy_uj` | Hardware CPU package energy counter (wrap limit in `max_energy_range_uj`) |
| **Locust Venv** | `/opt/locust-venv/bin/locust` | Headless load generator (`10` users, spawn rate `5`, `45s` burst) |
| **Host Webhook** | `http://<HOST_IP>:9000/hooks/trigger-tests?mode=<label>` | Executes `/usr/local/bin/update_and_test.sh` (authenticated via `X-Webhook-Token`) |
| **Measurement Script** | `/usr/local/bin/update_and_test.sh` | Routes namespace, runs Locust, collects RAPL + Prometheus deltas, logs CSV |
| **CI/CD Workflow** | `.github/workflows/trigger-server.yml` | Runs alternating warm-ups and interleaved `base -> <label>` pairs |
| **TeaStore Namespaces** | `teastore` (`30080`), `teastore-head` (`30081`) | Baseline (`HEAD~1`) and Candidate (`HEAD`) StatefulSet deployments |
| **Active & Archived Logs** | `/var/log/ert_results.csv`, `/var/log/ert_aa_control.csv` | Raw measurement CSVs (`9` columns per run) |

---

## 4. Track A: TeaStore ERT Setup & Execution Guide

### 4.1 Prerequisites & Helm Deployment

Ensure `jq`, `/opt/locust-venv`, `update_and_test.sh` (`chmod +x`), the port `9000` webhook daemon, and the GitHub Actions secret `WEBHOOK_TOKEN` are configured.

```bash
# Deploy candidate namespace alongside baseline `teastore` (NodePort 30080)
helm install teastore-head examples/helm/ \
  --namespace teastore-head \
  --create-namespace

# Expose teastore-head WebUI on NodePort 30081
mkctl -n teastore-head patch svc teastore-webui --type='json' \
  -p='[{"op": "replace", "path": "/spec/type", "value": "NodePort"}, {"op": "add", "path": "/spec/ports/0/nodePort", "value": 30081}]'

# Inject realistic cache regression (teastore-head only)
mkctl -n teastore-head set env statefulset/teastore-head-image CACHE_SIZE=0
mkctl -n teastore-head rollout status statefulset/teastore-head-image
```

*(Revert with `mkctl -n teastore-head set env statefulset/teastore-head-image CACHE_SIZE-`.)*

### 4.2 How `/usr/local/bin/update_and_test.sh` Works

1. **Routing:** Maps `base`, `baseline`, `warmup`, and `warmup-base` to `teastore` (`30080`); all other labels (`head`, `cache-reg`, `warmup-head`, commit SHAs) route to `teastore-head` (`30081`).
2. **Unmeasured Warm-up:** Labels matching `warmup*` execute the Locust burst to stabilize Tomcat JIT compilation and caches, then exit without writing to CSV.
3. **RAPL Bracketing:** Reads `t_start`, `energy_uj`, and `max_energy_range_uj` before Locust, and `t_end` + `energy_uj` immediately after, computing a wrap-around-safe `rapl_host_j` delta.
4. **Scrape-Buffered Prometheus Queries:** Sleeps `6s` after `t_end`, then queries `127.0.0.1:31974` at `t_start` and `t_end + 5` for `kepler_ns_j` (namespace sum) and `kepler_pod_j` (filtered by `TARGET_POD_REGEX`).
5. **CSV Logging:** Appends `timestamp_iso,label,namespace,t_start,t_end,duration_s,kepler_ns_j,kepler_pod_j,rapl_host_j` to `/var/log/ert_results.csv` and prints the row to stdout.

### 4.3 Step-by-Step Experiment Protocol

1. **Verify health:** Confirm all 7 pods in both `teastore` and `teastore-head` are `1/1 Running`, HTTP `200`/`302` responds on ports `30080`/`30081`, and Prometheus + RAPL return positive values:

   ```bash
   mkctl -n teastore get pods && mkctl -n teastore-head get pods
   curl -sG "http://127.0.0.1:31974/api/v1/query" \
     --data-urlencode 'query=sum(kepler_pod_cpu_joules_total{pod_namespace="teastore", zone="package"})' \
     | jq -r '.data.result[0].value[1] // "EMPTY"'
   cat /sys/class/powercap/intel-rapl:0/energy_uj /sys/class/powercap/intel-rapl:0/max_energy_range_uj
   ```

2. **Align `TARGET_POD_REGEX`:** Ensure `/usr/local/bin/update_and_test.sh` matches the modified pod in both namespaces (e.g., `TARGET_POD_REGEX=".*image.*"` or `".*webui.*"`).
3. **Clear active CSV:** `rm -f /var/log/ert_results.csv` (ensure prior datasets are archived first).
4. **Run 2-pair smoke check (new scenarios only):** In GitHub Actions (**Actions → Trigger Remote Tests → Run workflow**), run `warmup_rounds=2`, `repetitions=2`. Inspect `column -t -s, /var/log/ert_results.csv` for zero `NaN`s and `rapl_host_j > kepler_ns_j > kepler_pod_j > 0`, then clear `/var/log/ert_results.csv`.
5. **Execute full sweep ($N = 15$ pairs):** Trigger **Run workflow** with `label=<scenario>`, `warmup_rounds=2` (or `1` if already warm), and `repetitions=15` (~35 minutes wall-clock: ~62s per measured run + warm-ups). Avoid running other host workloads during the sweep.
6. **Verify & archive:** Confirm `wc -l /var/log/ert_results.csv` is **31** (1 header + 30 rows) and move it to `/var/log/ert_<scenario>.csv`.
7. **Revert `teastore-head`:** Undo the candidate change before starting the next scenario.

---

## 5. Track B: Matrix Benchmark Guide

Four deterministic variants of `A @ B` (`np.random.seed(42)`, default `size=4096`, `repeats=20`) simulating commits with calibrated CPU overhead:

| TCP Command | CLI `--mode` | Expected CPU Overhead | Regression Mechanism |
| :--- | :--- | :--- | :--- |
| `1` | `baseline` | Reference (0%) | Clean vectorized `np.dot(A, B)` |
| `2` | `commit_reg_low` | ~5–10% | Extra copy of `A`, partial row scan (every 8th row), discarded 4% strip multiply |
| `3` | `commit_reg_med` | ~15–20% | Split into 2 horizontal `float64` block copies, multiply separately, concatenate, discarded 5% column strip multiply |
| `4` | `commit_reg_high` | ~30–50% | Nested loops (3 row blocks $\times$ 2 inner blocks), fresh buffer + extra copy per tile, accumulated output |

### Running Locally, in Docker, or in Kubernetes

* **Local CLI:** `python3 matrix_benchmark.py --mode commit_reg_low` (optional: `--repeats`, `--size`, `--seed`).
* **Docker Daemon (default entrypoint, port `9000`):**

  ```bash
  docker build -t matrix-benchmark .
  docker run --rm -p 9000:9000 matrix-benchmark
  printf '1\n' | nc 127.0.0.1 9000
  ```

* **Kubernetes Deployment:** Publish the image, update `spec.template.spec.containers[].image` in `k8s/deployment.yaml`, and apply:

  ```bash
  kubectl apply -f k8s/deployment.yaml
  kubectl apply -f k8s/service.yaml
  kubectl get service matrix-benchmark
  printf '1\n' | nc <EXTERNAL-IP> 9000
  ```

  *(For local testing without an external LB, use `kubectl port-forward service/matrix-benchmark <LOCAL_PORT>:9000`.)*

---

## 6. Operational Gotchas & Known Caveats

* **Port `9000` Collision on the Debian Host:** Both the host `webhook` daemon (Track A) and the `matrix-benchmark` daemon/port-forward instructions (Track B) default to port `9000`. When running `matrix-benchmark` on the Debian SUT host, map it to a different host port (e.g., `9001:9000`) or target its Kubernetes Service ClusterIP/NodePort directly.
* **Pod Regex Naming (`teastore-head-*`):** Helm prefixes candidate StatefulSet pods as `teastore-head-<service>-0`, whereas baseline pods are `teastore-<service>-0`. Always use wildcarded regexes like `".*image.*"` or `".*webui.*"` in `TARGET_POD_REGEX` so both namespaces match. *(Note: in the existing `ert_aa_control.csv`, `kepler_ns_j` and `rapl_host_j` are valid, while `kepler_pod_j` for `head` was missed under the earlier `teastore-webui.*` regex.)*
* **Grafana Sawtooth/Plateau Aliasing:** A ~62s test cycle plotted on Grafana's default 30s grid creates visual beat frequencies (alternating sawtooth and flat plateaus). This is purely visual—`update_and_test.sh` integrates cumulative counters and is unaffected. Set Grafana's **Min interval** to `5s` to view clean square waves.
* **RAPL Counter Wrap-Around:** `intel-rapl:0/energy_uj` wraps around at `max_energy_range_uj` (~262,143 J). `update_and_test.sh` handles this automatically; any new script for `matrix-benchmark` must preserve the same wrap-safe formula.

---

## 7. Recommended Handover Action Plan

1. **Finish the TeaStore `cache-reg` dataset:** Clear `/var/log/ert_results.csv`, trigger a 15-pair sweep (`label=cache-reg`, `warmup_rounds=2`, `repetitions=15`), and archive to `/var/log/ert_cache_reg.csv`.
2. **Run Statistical & Bootstrap Power Analysis:** Write a Python script to process `ert_aa_control.csv` and `ert_cache_reg.csv`:
   * Calculate mean, standard deviation, and Coefficient of Variation ($CV$) per granularity.
   * Run bootstrap resampling across $n = 2 \dots 15$ using Student's t-test ($p < 0.05$) + Cohen's $d \ge 0.8$ to compute A/A FPR and `cache-reg` Detection Power vs. $n$.
   * Convert the minimum reliable $n$ into CI/CD wall-clock duration (~62s per run) to directly answer the research question.
3. **Sweep the Matrix Benchmark (`low` / `med` / `high`):** Deploy `matrix-benchmark` in Kubernetes, trigger modes `1` vs. `2`, `1` vs. `3`, and `1` vs. `4` in interleaved pairs while logging Kepler + RAPL Joules, and plot how minimum $n$ shrinks as regression size grows from 5–10% to 30–50%.
