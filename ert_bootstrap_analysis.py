#!/usr/bin/env python3
"""
Statistical & Bootstrap Power Analysis for TeaStore Energy Regression Testing (ERT).

Processes A/A control (`ert_aa_control.csv`) and regression (`ert_cache_reg.csv`)
datasets logged by `/usr/local/bin/update_and_test.sh` to:
  1. Compute mean, standard deviation, and Coefficient of Variation (CV) per metric.
  2. Run bootstrap resampling across n = 2..15 using a two-step oracle
     (Student's t-test p < 0.05 and Cohen's d >= 0.8) to estimate A/A False Positive
     Rate (FPR) and regression Detection Power vs. n.
  3. Convert the minimum reliable n (Power >= 80%) into CI/CD wall-clock duration
     (~62s per measured run, plus optional warm-up overhead).

Usage:
    python3 ert_bootstrap_analysis.py \
        --aa /var/log/ert_aa_control.csv \
        --reg /var/log/ert_cache_reg.csv \
        --out-csv ert_power_summary.csv \
        --out-plot ert_power_vs_n.png
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd
from scipy import stats

METRICS: List[str] = ["kepler_pod_j", "kepler_ns_j", "rapl_host_j"]
METRIC_LABELS: Dict[str, str] = {
    "kepler_pod_j": "Kepler Pod (J)",
    "kepler_ns_j": "Kepler Namespace (J)",
    "rapl_host_j": "Host RAPL (J)",
}


def load_dataset(path: Path, base_label: str = "base") -> Tuple[pd.DataFrame, str]:
    """Load an ERT CSV and identify the candidate label alongside `base`."""
    df = pd.read_csv(path, na_values=["NaN", "nan", "", "null"])
    for col in METRICS:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    labels = [lbl for lbl in df["label"].dropna().unique().tolist() if lbl != base_label]
    if not labels:
        raise ValueError(f"No candidate label (non-'{base_label}') found in {path}")
    if len(labels) > 1:
        raise ValueError(
            f"Multiple candidate labels found in {path}: {labels}. "
            "Keep one scenario per CSV or pass a filtered file."
        )
    return df, labels[0]


def cohens_d_and_ttest(base: np.ndarray, cand: np.ndarray) -> Tuple[float, float]:
    """Return two-sided Student's t-test p-value and pooled Cohen's d (cand - base)."""
    n1, n2 = len(base), len(cand)
    if n1 < 2 or n2 < 2:
        return np.nan, np.nan

    t_res = stats.ttest_ind(cand, base, equal_var=True)
    s1_sq = np.var(base, ddof=1)
    s2_sq = np.var(cand, ddof=1)
    pooled_var = ((n1 - 1) * s1_sq + (n2 - 1) * s2_sq) / (n1 + n2 - 2)
    if pooled_var <= 0:
        return float(t_res.pvalue), 0.0
    d = (np.mean(cand) - np.mean(base)) / np.sqrt(pooled_var)
    return float(t_res.pvalue), float(d)


def descriptive_summary(
    df: pd.DataFrame,
    scenario: str,
    base_label: str,
    cand_label: str,
) -> pd.DataFrame:
    """Compute N, mean, std, CV (%), relative delta (%), full-sample p, and Cohen's d."""
    rows = []
    for metric in METRICS:
        b = df.loc[df["label"] == base_label, metric].dropna().to_numpy(dtype=float)
        c = df.loc[df["label"] == cand_label, metric].dropna().to_numpy(dtype=float)

        b_mean = float(np.mean(b)) if len(b) > 0 else np.nan
        b_std = float(np.std(b, ddof=1)) if len(b) > 1 else np.nan
        b_cv = (b_std / b_mean * 100.0) if (len(b) > 1 and b_mean > 0) else np.nan

        c_mean = float(np.mean(c)) if len(c) > 0 else np.nan
        c_std = float(np.std(c, ddof=1)) if len(c) > 1 else np.nan
        c_cv = (c_std / c_mean * 100.0) if (len(c) > 1 and c_mean > 0) else np.nan

        delta_pct = (
            ((c_mean - b_mean) / b_mean * 100.0)
            if (np.isfinite(b_mean) and np.isfinite(c_mean) and b_mean > 0)
            else np.nan
        )
        p_val, d_val = cohens_d_and_ttest(b, c)

        rows.append(
            {
                "scenario": scenario,
                "metric": metric,
                "n_base": len(b),
                "base_mean_j": b_mean,
                "base_std_j": b_std,
                "base_cv_pct": b_cv,
                "n_cand": len(c),
                "cand_mean_j": c_mean,
                "cand_std_j": c_std,
                "cand_cv_pct": c_cv,
                "delta_pct": delta_pct,
                "full_p_value": p_val,
                "full_cohens_d": d_val,
            }
        )
    return pd.DataFrame(rows)


def bootstrap_detection_rate(
    base: np.ndarray,
    cand: np.ndarray,
    n_values: range,
    iterations: int,
    alpha: float,
    d_threshold: float,
    directional: bool,
    rng: np.random.Generator,
) -> Dict[int, float]:
    """
    Vectorized bootstrap resampling across sample sizes n in `n_values`.

    Draws `iterations` independent resamples of size n (with replacement) from
    `base` and `cand`, then evaluates the two-step oracle:
      - Student's t-test (equal variance, two-sided): p < alpha
      - Cohen's d: d >= d_threshold (if directional=True, for regression power)
                   or |d| >= d_threshold (if directional=False, for A/A FPR)
    """
    if len(base) < 2 or len(cand) < 2:
        return {n: np.nan for n in n_values}

    rates: Dict[int, float] = {}
    for n in n_values:
        b_samples = rng.choice(base, size=(iterations, n), replace=True)
        c_samples = rng.choice(cand, size=(iterations, n), replace=True)

        b_mean = b_samples.mean(axis=1)
        c_mean = c_samples.mean(axis=1)
        b_var = b_samples.var(axis=1, ddof=1)
        c_var = c_samples.var(axis=1, ddof=1)

        # Equal-size pooled variance simplifies to (s1^2 + s2^2) / 2
        pooled_var = 0.5 * (b_var + c_var)
        pooled_sd = np.sqrt(pooled_var)

        diff = c_mean - b_mean
        with np.errstate(divide="ignore", invalid="ignore"):
            d_vals = np.where(pooled_sd > 0, diff / pooled_sd, 0.0)
            se = pooled_sd * np.sqrt(2.0 / n)
            t_stats = np.where(se > 0, diff / se, 0.0)

        df_t = 2 * n - 2
        p_vals = 2.0 * stats.t.sf(np.abs(t_stats), df=df_t)

        if directional:
            flagged = (p_vals < alpha) & (d_vals >= d_threshold)
        else:
            flagged = (p_vals < alpha) & (np.abs(d_vals) >= d_threshold)

        rates[n] = float(np.mean(flagged))
    return rates


def format_duration(seconds: float) -> str:
    """Format seconds as 'Xm Ys'."""
    mins = int(seconds // 60)
    secs = int(round(seconds % 60))
    return f"{mins}m {secs:02d}s"


def build_power_table(
    aa_df: pd.DataFrame,
    aa_cand: str,
    reg_df: pd.DataFrame,
    reg_cand: str,
    n_min: int,
    n_max: int,
    iterations: int,
    alpha: float,
    d_threshold: float,
    sec_per_run: float,
    warmup_rounds: int,
    sec_per_warmup: float,
    seed: int,
    base_label: str = "base",
) -> pd.DataFrame:
    """Run bootstrap for A/A FPR and regression Power across all metrics and n."""
    rng = np.random.default_rng(seed)
    n_values = range(n_min, n_max + 1)
    records = []

    for metric in METRICS:
        aa_b = aa_df.loc[aa_df["label"] == base_label, metric].dropna().to_numpy(dtype=float)
        aa_c = aa_df.loc[aa_df["label"] == aa_cand, metric].dropna().to_numpy(dtype=float)
        reg_b = reg_df.loc[reg_df["label"] == base_label, metric].dropna().to_numpy(dtype=float)
        reg_c = reg_df.loc[reg_df["label"] == reg_cand, metric].dropna().to_numpy(dtype=float)

        fpr_by_n = bootstrap_detection_rate(
            aa_b, aa_c, n_values, iterations, alpha, d_threshold, directional=False, rng=rng
        )
        pwr_by_n = bootstrap_detection_rate(
            reg_b, reg_c, n_values, iterations, alpha, d_threshold, directional=True, rng=rng
        )

        for n in n_values:
            measured_s = 2 * n * sec_per_run
            total_s = measured_s + (2 * warmup_rounds * sec_per_warmup)
            records.append(
                {
                    "metric": metric,
                    "n_pairs": n,
                    "total_runs": 2 * n,
                    "aa_fpr": fpr_by_n[n],
                    "reg_power": pwr_by_n[n],
                    "measured_time_s": measured_s,
                    "total_ci_time_s": total_s,
                }
            )
    return pd.DataFrame(records)


def summarize_min_n(
    power_df: pd.DataFrame,
    power_target: float,
) -> pd.DataFrame:
    """Find the smallest n achieving >= power_target per metric and convert to CI/CD duration."""
    rows = []
    for metric in METRICS:
        sub = power_df[power_df["metric"] == metric].sort_values("n_pairs")
        passing = sub[sub["reg_power"] >= power_target]
        if passing.empty:
            max_row = sub.iloc[-1]
            rows.append(
                {
                    "metric": metric,
                    "min_n": None,
                    "power_at_min_n": np.nan,
                    "fpr_at_min_n": np.nan,
                    "measured_ci_time": f">{format_duration(max_row['measured_time_s'])}",
                    "total_ci_time_with_warmup": f">{format_duration(max_row['total_ci_time_s'])}",
                    "note": f"Max power reached: {max_row['reg_power']*100:.1f}% at n={int(max_row['n_pairs'])}",
                }
            )
        else:
            best = passing.iloc[0]
            rows.append(
                {
                    "metric": metric,
                    "min_n": int(best["n_pairs"]),
                    "power_at_min_n": float(best["reg_power"]),
                    "fpr_at_min_n": float(best["aa_fpr"]),
                    "measured_ci_time": format_duration(best["measured_time_s"]),
                    "total_ci_time_with_warmup": format_duration(best["total_ci_time_s"]),
                    "note": "Meets target",
                }
            )
    return pd.DataFrame(rows)


def plot_curves(
    power_df: pd.DataFrame,
    out_plot: Path,
    power_target: float,
    alpha: float,
    sec_per_run: float,
) -> None:
    """Save a two-panel Power vs. n and FPR vs. n plot (headless-safe Agg backend)."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 4.8), sharex=True)

    colors = {
        "kepler_pod_j": "#1f77b4",
        "kepler_ns_j": "#2ca02c",
        "rapl_host_j": "#d62728",
    }

    for metric in METRICS:
        sub = power_df[power_df["metric"] == metric]
        label = METRIC_LABELS.get(metric, metric)
        color = colors.get(metric)

        ax1.plot(
            sub["n_pairs"],
            sub["reg_power"] * 100.0,
            marker="o",
            linewidth=2,
            label=label,
            color=color,
        )
        if sub["aa_fpr"].notna().any():
            ax2.plot(
                sub["n_pairs"],
                sub["aa_fpr"] * 100.0,
                marker="s",
                linewidth=2,
                label=label,
                color=color,
            )

    ax1.axhline(
        power_target * 100.0,
        color="gray",
        linestyle="--",
        linewidth=1.2,
        label=f"Target ({power_target*100:.0f}%)",
    )
    ax1.set_title("Detection Power vs. Sample Size (n)")
    ax1.set_xlabel("Pairs per Commit (n)")
    ax1.set_ylabel("Detection Power (%)")
    ax1.set_ylim(-5, 105)
    ax1.grid(True, alpha=0.3)
    ax1.legend(loc="lower right", fontsize=9)

    ax2.axhline(
        alpha * 100.0,
        color="gray",
        linestyle="--",
        linewidth=1.2,
        label=f"Nominal alpha ({alpha*100:.0f}%)",
    )
    ax2.set_title("A/A Control False Positive Rate vs. n")
    ax2.set_xlabel("Pairs per Commit (n)")
    ax2.set_ylabel("False Positive Rate (%)")
    max_fpr = power_df["aa_fpr"].max(skipna=True)
    ax2.set_ylim(-2, max(20.0, float(max_fpr if pd.notna(max_fpr) else 0.1) * 120.0))
    ax2.grid(True, alpha=0.3)
    ax2.legend(loc="upper right", fontsize=9)

    for ax in (ax1, ax2):
        sec_ax = ax.secondary_xaxis(
            "top",
            functions=(
                lambda n: 2.0 * n * sec_per_run / 60.0,
                lambda mins: mins * 60.0 / (2.0 * sec_per_run),
            ),
        )
        sec_ax.set_xlabel("Measured CI/CD Time (min)")

    fig.tight_layout()
    fig.savefig(out_plot, dpi=150)
    plt.close(fig)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Statistical & Bootstrap Power Analysis for TeaStore ERT CSV logs."
    )
    parser.add_argument("--aa", type=Path, default=Path("/var/log/ert_aa_control.csv"), help="Path to A/A control CSV")
    parser.add_argument("--reg", type=Path, default=Path("/var/log/ert_cache_reg.csv"), help="Path to regression CSV")
    parser.add_argument("--base-label", type=str, default="base", help="Label for baseline runs (default: base)")
    parser.add_argument("--n-min", type=int, default=2, help="Minimum pairs n to evaluate (default: 2)")
    parser.add_argument("--n-max", type=int, default=15, help="Maximum pairs n to evaluate (default: 15)")
    parser.add_argument("--iterations", type=int, default=5000, help="Bootstrap resamples per n (default: 5000)")
    parser.add_argument("--alpha", type=float, default=0.05, help="Student's t-test alpha threshold (default: 0.05)")
    parser.add_argument("--cohens-d", type=float, default=0.8, help="Cohen's d threshold (default: 0.8)")
    parser.add_argument("--power-target", type=float, default=0.80, help="Target detection power (default: 0.80)")
    parser.add_argument("--sec-per-run", type=float, default=62.0, help="Wall-clock seconds per measured run (default: 62)")
    parser.add_argument("--warmup-rounds", type=int, default=2, help="Unmeasured alternating warm-up rounds (default: 2)")
    parser.add_argument("--sec-per-warmup", type=float, default=55.0, help="Seconds per warm-up burst incl. cooldown (default: 55)")
    parser.add_argument("--seed", type=int, default=42, help="Random seed for reproducibility (default: 42)")
    parser.add_argument("--out-csv", type=Path, default=None, help="Optional path to save full Power/FPR vs. n CSV")
    parser.add_argument("--out-plot", type=Path, default=None, help="Optional path to save Power/FPR vs. n PNG plot")
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    aa_df, aa_cand = load_dataset(args.aa, base_label=args.base_label)
    reg_df, reg_cand = load_dataset(args.reg, base_label=args.base_label)

    desc_aa = descriptive_summary(aa_df, f"A/A ({args.base_label} vs {aa_cand})", args.base_label, aa_cand)
    desc_reg = descriptive_summary(reg_df, f"REG ({args.base_label} vs {reg_cand})", args.base_label, reg_cand)
    desc_all = pd.concat([desc_aa, desc_reg], ignore_index=True)

    print("\n=== 1. DESCRIPTIVE STATISTICS (MEAN, STD, CV%) ===")
    pd.set_option("display.max_columns", 20)
    pd.set_option("display.width", 160)
    print(
        desc_all.to_string(
            index=False,
            float_format=lambda x: f"{x:.3f}" if pd.notna(x) else "NaN",
        )
    )

    power_df = build_power_table(
        aa_df=aa_df,
        aa_cand=aa_cand,
        reg_df=reg_df,
        reg_cand=reg_cand,
        n_min=args.n_min,
        n_max=args.n_max,
        iterations=args.iterations,
        alpha=args.alpha,
        d_threshold=args.cohens_d,
        sec_per_run=args.sec_per_run,
        warmup_rounds=args.warmup_rounds,
        sec_per_warmup=args.sec_per_warmup,
        seed=args.seed,
        base_label=args.base_label,
    )

    print(
        f"\n=== 2. BOOTSTRAP POWER & FPR vs. n "
        f"(B={args.iterations}, p<{args.alpha}, d>={args.cohens_d}) ==="
    )
    pivot_pwr = power_df.pivot(index="n_pairs", columns="metric", values="reg_power") * 100.0
    pivot_fpr = power_df.pivot(index="n_pairs", columns="metric", values="aa_fpr") * 100.0
    combined = pd.DataFrame(index=pivot_pwr.index)
    for m in METRICS:
        combined[f"{m}_pwr%"] = pivot_pwr[m]
        combined[f"{m}_fpr%"] = pivot_fpr[m]
    combined["meas_min"] = (2 * combined.index * args.sec_per_run) / 60.0
    print(combined.to_string(float_format=lambda x: f"{x:.1f}" if pd.notna(x) else "NaN"))

    min_n_df = summarize_min_n(power_df, power_target=args.power_target)
    print(
        f"\n=== 3. MINIMUM RELIABLE n (Power >= {args.power_target*100:.0f}%) "
        f"& CI/CD WALL-CLOCK DURATION ==="
    )
    print(
        min_n_df.to_string(
            index=False,
            float_format=lambda x: f"{x*100:.1f}%" if pd.notna(x) else "NaN",
        )
    )

    if args.out_csv is not None:
        power_df.to_csv(args.out_csv, index=False)
        print(f"\nSaved bootstrap table to: {args.out_csv}")

    if args.out_plot is not None:
        plot_curves(power_df, args.out_plot, args.power_target, args.alpha, args.sec_per_run)
        print(f"Saved Power/FPR plot to: {args.out_plot}")


if __name__ == "__main__":
    main()
