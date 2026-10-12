"""Paired statistics + plots for validate_learn_during_warning.py output.

Every difference is learn - freeze on the same (stream, learner), so each
stream is its own control. Per cell: wins / losses, mean and median delta,
a 95% bootstrap CI of the mean, and a Wilcoxon signed-rank p-value;
p-values are Holm-corrected across the cells of each table.

    python scripts/analyze_learn_during_warning.py [--dir outputs/warning_learning_validation]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from scipy.stats import wilcoxon

ROOT = Path(__file__).resolve().parents[1]
KEY = ["stream", "group", "task", "drift_type", "learner"]
LEARNER_ORDER = ["ht", "hf", "hf_all"]
RNG = np.random.default_rng(0)


def paired(df: pd.DataFrame, metric: str, key=KEY) -> pd.DataFrame:
    w = df.pivot_table(index=key, columns="arm", values=metric, aggfunc="first", observed=True).dropna()
    w["delta"] = w["learn"] - w["freeze"]
    return w.reset_index()


def cell_stats(d: np.ndarray, eps: float = 1e-9) -> dict:
    n = len(d)
    if n == 0:
        return {}
    boots = RNG.choice(d, size=(5000, n), replace=True).mean(axis=1)
    nz = d[np.abs(d) > eps]
    p = wilcoxon(nz).pvalue if len(nz) >= 5 else np.nan
    return dict(n=n, wins=int((d > eps).sum()), losses=int((d < -eps).sum()),
                mean=d.mean(), median=np.median(d),
                ci_lo=np.percentile(boots, 2.5), ci_hi=np.percentile(boots, 97.5), p=p)


def holm(p: pd.Series) -> pd.Series:
    order = p.fillna(1).sort_values().index
    m = len(order)
    adj, running = {}, 0.0
    for i, idx in enumerate(order):
        running = max(running, min(1.0, (m - i) * (p[idx] if pd.notna(p[idx]) else 1)))
        adj[idx] = running
    return pd.Series(adj).reindex(p.index)


def table(w: pd.DataFrame, by: list, scale: float = 1.0) -> pd.DataFrame:
    rows = []
    for k, g in w.groupby(by, sort=False, observed=True):
        k = k if isinstance(k, tuple) else (k,)
        rows.append(dict(zip(by, k), **cell_stats(g["delta"].to_numpy() * scale)))
    t = pd.DataFrame(rows)
    if "p" in t:
        t["p_holm"] = holm(t["p"])
    return t


def fmt(t: pd.DataFrame, unit: str) -> str:
    cols = [c for c in t.columns if c not in ("mean", "median", "ci_lo", "ci_hi", "p", "p_holm", "n", "wins", "losses")]
    lines = ["| " + " | ".join(cols) + " | n | 勝/負 | 平均 Δ" + unit + " | 95% CI | 中位數 | p (Holm) |",
             "|" + "---|" * (len(cols) + 6)]
    for _, r in t.iterrows():
        sig = "**" if r["p_holm"] < 0.05 else ""
        lines.append("| " + " | ".join(str(r[c]) for c in cols)
                     + f" | {r['n']} | {r['wins']}/{r['losses']} | {sig}{r['mean']:+.2f}{sig}"
                     + f" | [{r['ci_lo']:+.2f}, {r['ci_hi']:+.2f}] | {r['median']:+.2f}"
                     + f" | {r['p_holm']:.3g} |")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(ROOT / "outputs" / "warning_learning_validation"))
    args = ap.parse_args()
    d = Path(args.dir)
    runs = pd.read_csv(d / "runs.csv")
    gt = pd.read_csv(d / "gt_drifts.csv") if (d / "gt_drifts.csv").exists() else pd.DataFrame()
    runs["cell"] = np.where(runs["group"] == "synthetic",
                            runs["task"].str.replace("multi_classification", "multi") + "/" + runs["drift_type"],
                            runs["group"])
    runs["learner"] = pd.Categorical(runs["learner"], LEARNER_ORDER, ordered=True)
    runs = runs.sort_values(["learner", "cell", "stream"])

    md = [f"# 警告期學習 vs 凍結：配對驗證結果\n",
          f"資料：{runs['stream'].nunique()} 條資料流 × {runs['learner'].nunique()} 種 learner，"
          f"共 {len(runs)} 次執行（{len(runs) // 2} 組配對）。Δ = 不凍結 − 凍結（論文原版）。"
          f"粗體 = Holm 校正後 p < 0.05。\n"]

    roll = paired(runs, "mean_roll_acc")
    roll["cell"] = np.where(roll["group"] == "synthetic",
                            roll["task"].str.replace("multi_classification", "multi") + "/" + roll["drift_type"],
                            roll["group"])
    md += ["## 1. 滾動準確率（主要指標，單位：百分點）\n",
           "### 依 learner\n", fmt(table(roll, ["learner"], 100), " (pp)"), "",
           "### 依 learner × 資料類型\n", fmt(table(roll, ["learner", "cell"], 100), " (pp)"), ""]

    md += ["## 2. 其他執行層級指標（依 learner）\n"]
    for m, label, s in [("preq_acc", "累積 prequential 準確率 (pp)", 100),
                        ("roll_acc_in_warning", "警告期內的滾動準確率 (pp)", 100),
                        ("roll_acc_outside_warning", "警告期外的滾動準確率 (pp)", 100),
                        ("frac_in_warning", "處於警告期的比例 (pp)", 100),
                        ("n_warnings", "警告次數", 1), ("fp", "誤報數", 1), ("tp", "正確偵測數", 1),
                        ("mean_delay", "偵測延遲（樣本數）", 1), ("reused_older", "reuse 舊模型次數", 1),
                        ("leader_swaps", "leader 被 shadow 取代次數", 1)]:
        w = paired(runs, m)
        if len(w):
            md += [f"### {label}\n", fmt(table(w, ["learner"], s), ""), ""]

    if len(gt):
        gt["learner"] = pd.Categorical(gt["learner"], LEARNER_ORDER, ordered=True)
        gk = KEY + ["gt_index"]
        md += ["## 3. 以真實 drift 時間點對齊的恢復表現（每個 drift 一組配對）\n"]
        for m, label, s in [("drop", "準確率下降幅度 (pp，負值 = 掉得比較少)", 100),
                            ("recovery_steps", "恢復到 95% 所需樣本數（負值 = 較快）", 1),
                            ("acc_post_1000", "drift 後 1,000 樣本平均準確率 (pp)", 100),
                            ("acc_post_5000", "drift 後 5,000 樣本平均準確率 (pp)", 100)]:
            w = paired(gt, m, gk)
            if len(w):
                md += [f"### {label}\n", fmt(table(w, ["learner", "drift_type"], s), ""), ""]
        rec = gt.groupby(["learner", "arm"], observed=True)["recovered"].mean().unstack()
        md += ["### 恢復成功率（10,000 樣本內回到 95%）\n", rec.to_markdown(floatfmt=".3f"), ""]

    # --- mechanism: does learning change how long warnings stay open? ---
    fw = paired(runs, "frac_in_warning")
    mech = roll.merge(fw[KEY + ["delta"]], on=KEY, suffixes=("", "_warn"))
    r = np.corrcoef(mech["delta"], mech["delta_warn"])[0, 1] if len(mech) > 2 else np.nan
    md += ["## 4. 機制檢查\n",
           f"Δ滾動準確率 與 Δ警告期比例 的相關係數 r = {r:.3f}（n = {len(mech)}）。"
           "r < 0：警告期縮短越多的資料流，準確率改善越多。\n",
           "| learner | 凍結：警告期比例 | 不凍結：警告期比例 |", "|---|---|---|"]
    fr = runs.groupby(["learner", "arm"], observed=True)["frac_in_warning"].mean().unstack()
    md += [f"| {lr} | {fr.loc[lr, 'freeze']:.1%} | {fr.loc[lr, 'learn']:.1%} |" for lr in fr.index] + [""]

    worst = roll.nsmallest(5, "delta")[["stream", "learner", "freeze", "learn", "delta"]]
    best = roll.nlargest(5, "delta")[["stream", "learner", "freeze", "learn", "delta"]]
    md += ["### 改善最多的 5 組\n", best.to_markdown(index=False, floatfmt=".4f"), "",
           "### 變差最多的 5 組\n", worst.to_markdown(index=False, floatfmt=".4f"), ""]

    err = d / "errors.log"
    if err.exists():
        md += [f"⚠️ 有執行失敗，詳見 `{err.relative_to(ROOT)}`。\n"]

    # --- plots ---
    t = table(roll, ["learner", "cell"], 100)
    fig, ax = plt.subplots(figsize=(8, 0.32 * len(t) + 1))
    ys = np.arange(len(t))[::-1]
    colors = {"ht": "#4C78A8", "hf": "#F58518", "hf_all": "#54A24B"}
    for y, (_, rr) in zip(ys, t.iterrows()):
        c = colors[str(rr["learner"])]
        ax.plot([rr["ci_lo"], rr["ci_hi"]], [y, y], color=c, lw=2)
        ax.plot(rr["mean"], y, "o", color=c, mfc="white" if rr["p_holm"] >= 0.05 else c)
    ax.set_yticks(ys, [f"{r_['learner']}  {r_['cell']}" for _, r_ in t.iterrows()], fontsize=8)
    ax.axvline(0, color="gray", lw=0.8)
    ax.set_xlabel("Δ mean rolling accuracy, learn − freeze (pp), 95% bootstrap CI")
    ax.set_title("Filled = Holm p < 0.05")
    fig.tight_layout()
    fig.savefig(d / "forest_roll_acc.png", dpi=150)

    fig, ax = plt.subplots(figsize=(5.5, 5.5))
    for lr, g in roll.groupby("learner", observed=True):
        ax.scatter(g["freeze"], g["learn"], s=14, label=lr, color=colors[str(lr)], alpha=0.75)
    lo, hi = roll[["freeze", "learn"]].min().min(), roll[["freeze", "learn"]].max().max()
    ax.plot([lo, hi], [lo, hi], color="gray", lw=0.8)
    ax.set_xlabel("freeze (paper)")
    ax.set_ylabel("learn during warning")
    ax.set_title("Mean rolling accuracy per stream")
    ax.legend()
    fig.tight_layout()
    fig.savefig(d / "scatter_roll_acc.png", dpi=150)

    fig, ax = plt.subplots(figsize=(6, 4.5))
    for lr, g in mech.groupby("learner", observed=True):
        ax.scatter(g["delta_warn"] * 100, g["delta"] * 100, s=14, label=lr, color=colors[str(lr)], alpha=0.75)
    ax.axhline(0, color="gray", lw=0.8)
    ax.axvline(0, color="gray", lw=0.8)
    ax.set_xlabel("Δ time in warning (pp of stream)")
    ax.set_ylabel("Δ mean rolling accuracy (pp)")
    ax.legend()
    fig.tight_layout()
    fig.savefig(d / "mechanism_warning_time.png", dpi=150)

    # rolling curves for the biggest gain and biggest loss
    fig, axes = plt.subplots(2, 1, figsize=(10, 6), sharex=False)
    for ax, (_, row) in zip(axes, [roll.nlargest(1, "delta").iloc[0:1].iterrows().__next__(),
                                   roll.nsmallest(1, "delta").iloc[0:1].iterrows().__next__()]):
        sel = runs[(runs["stream"] == row["stream"]) & (runs["learner"] == row["learner"])]
        for _, rr in sel.iterrows():
            c = np.array(json.loads(rr["roll_curve"]))
            ax.plot(c[:, 0], c[:, 1], lw=0.9, label=rr["arm"])
        ax.set_title(f"{row['learner']}  {row['stream']}  Δ={row['delta'] * 100:+.2f} pp", fontsize=9)
        ax.legend(fontsize=8)
        ax.set_ylabel("rolling acc")
    fig.tight_layout()
    fig.savefig(d / "curves_extremes.png", dpi=150)

    md += ["## 圖\n", "- `forest_roll_acc.png`：各 learner × 資料類型的 Δ 與信賴區間",
           "- `scatter_roll_acc.png`：每條資料流凍結 vs 不凍結",
           "- `mechanism_warning_time.png`：Δ警告期比例 vs Δ準確率",
           "- `curves_extremes.png`：改善最多 / 變差最多的滾動準確率曲線", ""]
    (d / "summary.md").write_text("\n".join(md), encoding="utf-8")
    print(f"wrote {d / 'summary.md'}")


if __name__ == "__main__":
    main()
