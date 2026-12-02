"""
analyze_results.py - Statisztikai validáció és szürkeárnyalat-biztos ábrák.

Páros összehasonlítás (azonos seed = azonos időjárás, foglaltság és zaj mindkét
stratégiánál): átlag, szórás, 95%-os konfidenciaintervallum, páros t-próba,
Wilcoxon előjeles rangpróba, valamint Welch-féle kétmintás t-próba.

Kimenet: results/summary.json, docs/figures/*.png
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from scipy import stats  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
RES = ROOT / "results"
FIG = ROOT / "docs" / "figures"
FIG.mkdir(parents=True, exist_ok=True)

plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 9, "axes.grid": True, "grid.alpha": 0.3,
                     "savefig.dpi": 200, "figure.dpi": 100, "axes.spines.top": False, "axes.spines.right": False})
K_A = dict(color="0.55", ls="-", lw=1.6)          # baseline: szürke, folytonos
K_B = dict(color="black", ls="--", lw=1.6)        # prediktív: fekete, szaggatott
METRICS = ["E_tot_kWh", "E_heat_kWh", "E_fan_kWh", "oos_T_min", "oos_C_min", "degmin_T", "sw_heat", "sw_vent",
           "travel", "C_max_occ", "T_min_occ", "failsafe_min", "cmd_loss_pct", "rtt_p50", "rtt_p99", "rtt_max"]


def ci95(x):
    x = np.asarray(x, float)
    if len(x) < 2:
        return (float("nan"), float("nan"))
    h = stats.t.ppf(0.975, len(x) - 1) * x.std(ddof=1) / np.sqrt(len(x))
    return (float(x.mean() - h), float(x.mean() + h))


def paired(df: pd.DataFrame, metric: str) -> dict:
    a = df[df.strategy == "baseline"].set_index("seed")[metric]
    b = df[df.strategy == "predictive"].set_index("seed")[metric]
    a, b = a.align(b, join="inner")
    d = b - a
    out = {"A_mean": float(a.mean()), "A_std": float(a.std(ddof=1)), "A_ci": ci95(a),
           "B_mean": float(b.mean()), "B_std": float(b.std(ddof=1)), "B_ci": ci95(b),
           "diff_mean": float(d.mean()), "diff_ci": ci95(d), "n": int(len(d)),
           "rel_pct": float(100 * d.mean() / a.mean()) if a.mean() else float("nan")}
    if d.std(ddof=1) > 0:
        out["p_paired_t"] = float(stats.ttest_rel(b, a).pvalue)
        out["p_welch"] = float(stats.ttest_ind(b, a, equal_var=False).pvalue)
        try:
            out["p_wilcoxon"] = float(stats.wilcoxon(b, a).pvalue)
        except ValueError:
            out["p_wilcoxon"] = float("nan")
    else:
        out["p_paired_t"] = out["p_welch"] = out["p_wilcoxon"] = float("nan")
    return out


def load(name):
    p = RES / name
    return pd.read_csv(p) if p.exists() else None


def trace(tag, strat, seed=1):
    p = RES / "traces" / f"{tag}_{strat}_s{seed}.csv"
    return pd.read_csv(p) if p.exists() else None


def hours(m):
    return np.asarray(m) / 60.0


def fmt_h(ax, lo=0, hi=24, step=3):
    ax.set_xlim(lo, hi)
    ax.set_xticks(range(int(lo), int(hi) + 1, step))
    ax.set_xticklabels([f"{h:02d}:00" for h in range(int(lo), int(hi) + 1, step)])


# ------------------------------------------------------------------ ábrák
def fig_timeseries(tag, fname, lo=0, hi=24, title_suffix="", window_band=None):
    A, B = trace(tag, "baseline"), trace(tag, "predictive")
    if A is None or B is None:
        return
    fig, ax = plt.subplots(4, 1, figsize=(7.2, 7.4), sharex=True, gridspec_kw={"height_ratios": [3, 2.4, 1.4, 1.4]})
    occ = A.N > 0
    for a in ax:
        a.fill_between(hours(A["min"]), 0, 1, where=occ, transform=a.get_xaxis_transform(), color="0.92", lw=0,
                       label="_nolegend_")
        if window_band:
            a.axvspan(*window_band, facecolor="none", hatch="///", edgecolor="0.5", lw=0)
    ax[0].axhspan(20.5, 22.5, color="0.80", alpha=0.5, lw=0, label="komfortsáv 20,5–22,5 °C")
    ax[0].plot(hours(A["min"]), A.T_true, **K_A, label="A: hiszterézises (baseline)")
    ax[0].plot(hours(B["min"]), B.T_true, **K_B, label="B: prediktív")
    ax[0].set_ylabel("T [°C]")
    ax[0].set_ylim(np.floor(min(A.T_true.min(), B.T_true.min())) - 0.5, 23.5)
    ax[0].legend(loc="lower center", ncol=2, fontsize=7.5, framealpha=0.9)
    ax[1].axhline(1000, color="0.2", ls="-.", lw=1, label="határ 1000 ppm")
    ax[1].plot(hours(A["min"]), A.C_true, **K_A)
    ax[1].plot(hours(B["min"]), B.C_true, **K_B)
    ax[1].set_ylabel("CO₂ [ppm]")
    axn = ax[1].twinx()
    axn.step(hours(A["min"]), A.N, where="post", color="0.4", lw=0.8, ls=(0, (1, 1)))
    axn.set_ylabel("létszám [fő]", fontsize=8)
    axn.set_ylim(0, 30)
    ax[1].legend(loc="upper left", fontsize=7.5)
    ax[2].step(hours(A["min"]), A.u_heat, where="post", **{**K_A, "lw": 1.0})
    ax[2].step(hours(B["min"]), B.u_heat, where="post", **{**K_B, "lw": 1.0})
    ax[2].set_ylabel("u_h [–]")
    ax[3].step(hours(A["min"]), A.u_vent, where="post", **{**K_A, "lw": 1.0})
    ax[3].step(hours(B["min"]), B.u_vent, where="post", **{**K_B, "lw": 1.0})
    ax[3].set_ylabel("u_v [–]")
    for a in ax[2:]:
        a.set_ylim(-0.05, 1.08)
    fmt_h(ax[3], lo, hi, 3 if hi - lo > 8 else 1)
    ax[3].set_xlabel("szimulált idő" + title_suffix)
    fig.tight_layout()
    fig.savefig(FIG / fname)
    plt.close(fig)


def fig_pareto(t1, t2, summ):
    """Páros Pareto-ábra: energia-különbség a baseline-hoz képest (azonos seed) vs. komfortsértő percek."""
    if t2 is None or t1 is None:
        return
    base = t1[t1.strategy == "baseline"].set_index("seed")
    rows = []
    for w, d in t2.groupby("w_E"):
        d = d.set_index("seed")
        dE = (d.E_tot_kWh - base.E_tot_kWh).dropna()
        oos = d.oos_T_min + d.oos_C_min
        rows.append((w, d.E_tot_kWh.mean(), dE.mean(), *ci95(dE), oos.mean(), *ci95(oos), d.degmin_T.mean(),
                     d.oos_T_min.mean(), d.oos_C_min.mean()))
    P = pd.DataFrame(rows, columns=["w", "E", "dE", "dElo", "dEhi", "O", "Olo", "Ohi", "D", "oosT", "oosC"])
    summ["pareto"] = P.to_dict(orient="records")
    bO = base.oos_T_min + base.oos_C_min
    summ["pareto_baseline"] = {"E": float(base.E_tot_kWh.mean()), "O": float(bO.mean()), "O_ci": ci95(bO),
                               "D": float(base.degmin_T.mean())}
    fig, ax = plt.subplots(figsize=(6.6, 4.0))
    ax.errorbar(P.dE, P.O, xerr=[P.dE - P.dElo, P.dEhi - P.dE],
                yerr=[np.maximum(0, P.O - P.Olo), P.Ohi - P.O], fmt="o-", color="black", ms=5, capsize=3, lw=1.2,
                label="B: prediktív, w_E-söprés (átlag, páros 95% CI)")
    offs = {1: (6, 6), 3: (6, -12), 10: (-24, -15), 30: (2, 9), 100: (-58, 6), 300: (6, 2), 1000: (6, -4)}
    for _, r in P.iterrows():
        ax.annotate(f"w_E={r.w:g}", (r.dE, r.O), textcoords="offset points", xytext=offs.get(int(r.w), (6, 4)),
                    fontsize=7.5)
    ax.errorbar([0], [bO.mean()], yerr=[[bO.mean() - max(0, ci95(bO)[0])], [ci95(bO)[1] - bO.mean()]], fmt="s",
                color="0.45", ms=8, capsize=3, label="A: hiszterézises baseline (referencia)")
    ax.axvline(0, color="0.5", lw=0.8, ls=":")
    ax.set_xlabel("energia-különbség a baseline-hoz képest, ΔE_tot [kWh/nap] (azonos napok)")
    ax.set_ylabel("komfortsávon kívüli foglalt percek\n(T + CO₂) [perc/nap]")
    ax.set_yscale("symlog", linthresh=10)
    ax.set_ylim(-0.5, 800)
    ax.legend(fontsize=8, loc="upper right")
    fig.tight_layout()
    fig.savefig(FIG / "fig_pareto.png")
    plt.close(fig)


def fig_box(t1, summ):
    if t1 is None:
        return
    fig, axs = plt.subplots(1, 3, figsize=(7.2, 2.9))
    for ax, m, lab in zip(axs, ["E_tot_kWh", "E_fan_kWh", "sw_heat"],
                          ["E_tot [kWh/nap]", "E_fan [kWh/nap]", "fűtés állapotváltás [db/nap]"]):
        a = t1[t1.strategy == "baseline"].sort_values("seed")[m].values
        b = t1[t1.strategy == "predictive"].sort_values("seed")[m].values
        bp = ax.boxplot([a, b], widths=0.5, patch_artist=True, medianprops=dict(color="black"))
        bp["boxes"][0].set(facecolor="0.85", hatch="")
        bp["boxes"][1].set(facecolor="white", hatch="///")
        for i in range(len(a)):
            ax.plot([1, 2], [a[i], b[i]], color="0.6", lw=0.4, alpha=0.6)
        ax.set_xticks([1, 2])
        ax.set_xticklabels(["A", "B"])
        ax.set_title(lab, fontsize=8.5)
    fig.tight_layout()
    fig.savefig(FIG / "fig_t1_box.png")
    plt.close(fig)


def fig_network(t5b, summ):
    if t5b is None:
        return
    t5b = t5b.copy()
    t5b["kind"] = t5b.tag.str.split("_").str[1]
    t5b["loss"] = t5b.tag.str.split("_").str[2].astype(float)
    t5b["delay"] = t5b.tag.str.split("_").str[3].astype(float)
    agg = t5b.groupby(["kind", "loss", "delay"]).agg(
        miss=("cmd_loss_pct", "mean"), miss_sd=("cmd_loss_pct", "std"), fs=("failsafe_min", "mean"),
        oos=("oos_T_min", "mean"), degmin=("degmin_T", "mean"), E=("E_tot_kWh", "mean"), p50=("rtt_p50", "mean"),
        p99=("rtt_p99", "mean"), mx=("rtt_max", "max"), n=("seed", "count")).reset_index()
    summ["network"] = agg.to_dict(orient="records")
    L = agg[agg.kind == "loss"]
    D = agg[agg.kind == "delay"]
    fig, axs = plt.subplots(1, 2, figsize=(7.2, 3.0))
    ax = axs[0]
    ax.plot(L.loss * 100, L.miss, "o-", color="black", label="kimaradt parancs [%]")
    ax.plot(L.loss * 100, L.fs / 6.0, "s--", color="0.45", label="COMM_FAILSAFE idő [%]")
    ax.set_xlabel("injektált csomagvesztés irányonként [%]")
    ax.set_ylabel("arány [%]")
    ax.set_title("(a) csomagvesztés", fontsize=9)
    ax.legend(fontsize=7.5)
    ax = axs[1]
    ax.plot(D.delay, D.miss, "o-", color="black", label="határidőt túllépő parancs [%]")
    ax.plot(D.delay, D.p99, "^:", color="0.3", label="hurok p99 [ms]")
    ax.axhline(100, color="0.5", lw=0.8, ls="-.")
    ax.text(D.delay.min(), 103, "ciklusidő = 100 ms", fontsize=7)
    ax.set_xlabel("injektált átlagos többletkésleltetés oda-vissza [ms]")
    ax.set_title("(b) késleltetés + ingadozás", fontsize=9)
    ax.set_ylabel("arány [%]  ·  p99 [ms]")
    ax.legend(fontsize=7.5, loc="center right")
    fig.tight_layout()
    fig.savefig(FIG / "fig_network.png")
    plt.close(fig)


def fig_latency_hist(t1):
    """Hurok-fordulóidő eloszlása a T1 nyomvonalakból (lockstep, terheletlen hálózat)."""
    A, B = trace("T1", "baseline"), trace("T1", "predictive")
    if A is None:
        return
    fig, ax = plt.subplots(figsize=(6.4, 2.8))
    for d, k, lab in ((A, K_A, "A: hiszterézises"), (B, K_B, "B: prediktív")):
        x = np.sort(d.rtt_ms.dropna().values)
        ax.plot(x, np.arange(1, len(x) + 1) / len(x), **k, label=lab)
    ax.axvline(50, color="0.3", ls="-.", lw=1)
    ax.text(52, 0.5, "követelmény:\np99 < 50 ms", fontsize=7.5)
    ax.set_xscale("log")
    ax.set_xlabel("szabályozási hurok fordulóideje (telemetria publikálás → parancs fogadás) [ms]")
    ax.set_ylabel("tapasztalati eloszlásfv.")
    ax.legend(fontsize=8, loc="upper left")
    fig.tight_layout()
    fig.savefig(FIG / "fig_latency_ecdf.png")
    plt.close(fig)


def fig_outage():
    B = trace("T5a", "predictive")
    if B is None:
        return
    B = B[(B["min"] >= 540) & (B["min"] < 720)]
    fig, ax = plt.subplots(2, 1, figsize=(7.0, 3.8), sharex=True, gridspec_kw={"height_ratios": [2, 1.2]})
    fs = B.node_mode == "COMM_FAILSAFE"
    lost = ~B.cmd_ok.astype(bool)
    for a in ax:
        a.fill_between(hours(B["min"]), 0, 1, where=lost, transform=a.get_xaxis_transform(), color="0.9", lw=0,
                       step="post")
        a.fill_between(hours(B["min"]), 0, 1, where=fs, transform=a.get_xaxis_transform(), facecolor="none",
                       hatch="xx", edgecolor="0.55", lw=0, step="post")
    ax[0].axhspan(20.5, 22.5, color="0.8", alpha=0.4, lw=0)
    ax[0].plot(hours(B["min"]), B.T_true, color="black", lw=1.5, label="T valós")
    ax[0].plot(hours(B["min"]), B.T_meas, ".", color="0.5", ms=2, label="T mért")
    ax[0].set_ylabel("T [°C]")
    ax[0].legend(fontsize=7.5, loc="lower left")
    ax[1].step(hours(B["min"]), B.u_heat, where="post", color="black", lw=1.2, label="u_h alkalmazott")
    ax[1].axhline(0.4, color="0.4", ls=":", lw=1)
    ax[1].text(9.05, 0.45, "fail-safe korlát u_h ≤ 0,4", fontsize=7)
    ax[1].set_ylabel("u_h [–]")
    ax[1].set_ylim(-0.05, 1.05)
    fmt_h(ax[1], 9, 12, 1)
    ax[1].set_xlabel("szimulált idő (szürke: parancs nem érkezett; sraffozott: COMM_FAILSAFE)")
    fig.tight_layout()
    fig.savefig(FIG / "fig_outage.png")
    plt.close(fig)


def main():
    summ = {}
    sets = {"T1": "T1_normal.csv", "T3": "T3_disturbance.csv", "T4a": "T4a_early.csv", "T4b": "T4b_co2offset.csv",
            "T5a": "T5a_outage.csv"}
    dfs = {k: load(v) for k, v in sets.items()}
    for k, df in dfs.items():
        if df is not None:
            summ[k] = {m: paired(df, m) for m in METRICS if m in df}
    t1, t2 = dfs["T1"], load("T2_pareto.csv")
    if t1 is not None and dfs["T4b"] is not None:   # T4b: offset okozta többletenergia az azonos seedű T1-hez képest
        x = {}
        for s in ("baseline", "predictive"):
            a = t1[t1.strategy == s].set_index("seed").E_tot_kWh
            b = dfs["T4b"][dfs["T4b"].strategy == s].set_index("seed").E_tot_kWh
            a, b = a.align(b, join="inner")
            x[s] = {"extra_kWh": float((b - a).mean()), "extra_ci": ci95(b - a), "extra_pct": float(100 * (b - a).mean() / a.mean()),
                    "extra_fan_kWh": float((dfs["T4b"][dfs["T4b"].strategy == s].set_index("seed").E_fan_kWh
                                            - t1[t1.strategy == s].set_index("seed").E_fan_kWh).mean())}
        summ["T4b_vs_T1"] = x
    fig_timeseries("T1", "fig_t1_timeseries.png")
    fig_timeseries("T3", "fig_t3_disturbance.png", 10, 17, window_band=(15.5, 15.75))
    fig_timeseries("T4a", "fig_t4a_early.png", 5, 11)
    fig_pareto(t1, t2, summ)
    fig_box(t1, summ)
    fig_network(load("T5b_network.csv"), summ)
    fig_latency_hist(t1)
    fig_outage()
    (RES / "summary.json").write_text(json.dumps(summ, indent=1, ensure_ascii=False))
    print(json.dumps({k: {m: {kk: (round(vv, 3) if isinstance(vv, float) else vv) for kk, vv in v.items()
                              if kk in ("A_mean", "B_mean", "diff_mean", "rel_pct", "p_paired_t")}
                          for m, v in d.items() if m in ("E_tot_kWh", "E_fan_kWh", "oos_T_min", "oos_C_min", "degmin_T", "sw_heat", "sw_vent", "C_max_occ", "rtt_p99", "failsafe_min")}
                      for k, d in summ.items() if k.startswith("T") and k != "T4b_vs_T1"}, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
