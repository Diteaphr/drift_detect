"""Paired statistics + plots for validate_learn_during_warning.py output (2x2).

Arms are "<warning>_<detector>": warning in {freeze, learn}, detector in
{base, e10bft}. Every contrast is taken on the same (stream, learner), so each
stream is its own control:

    learn|base      learn_base   - freeze_base     learning during a warning, base detector
    learn|e10bft    learn_e10bft - freeze_e10bft   the same under E10bFT
    interaction     learn|e10bft - learn|base      does E10bFT change that effect?
    e10bft|freeze   freeze_e10bft - freeze_base    E10bFT vs baseT, as in its own report
    e10bft|learn    learn_e10bft - learn_base      E10bFT when the leader keeps learning

Per cell: wins / losses, mean and median, a 95% bootstrap CI of the mean, and
a Wilcoxon signed-rank p-value; p-values are Holm-corrected within each table.

    python scripts/analyze_learn_during_warning.py [--dir outputs/warning_learning_2x2]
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
ARMS = ["freeze_base", "learn_base", "freeze_e10bft", "learn_e10bft"]
CONTRASTS = {
    "learn|base": (("learn_base", 1), ("freeze_base", -1)),
    "learn|e10bft": (("learn_e10bft", 1), ("freeze_e10bft", -1)),
    "interaction": (("learn_e10bft", 1), ("freeze_e10bft", -1), ("learn_base", -1), ("freeze_base", 1)),
    "e10bft|freeze": (("freeze_e10bft", 1), ("freeze_base", -1)),
    "e10bft|learn": (("learn_e10bft", 1), ("learn_base", -1)),
}
CONTRAST_LABEL = {
    "learn|base": "不凍結 − 凍結（base）",
    "learn|e10bft": "不凍結 − 凍結（E10bFT）",
    "interaction": "交互作用（E10bFT 下的效果 − base 下的效果）",
    "e10bft|freeze": "E10bFT − base（凍結）",
    "e10bft|learn": "E10bFT − base（不凍結）",
}
RNG = np.random.default_rng(0)


def cell_name(df: pd.DataFrame) -> pd.Series:
    return pd.Series(np.where(df["group"] == "synthetic",
                              df["task"].str.replace("multi_classification", "multi") + "/" + df["drift_type"],
                              df["group"]), index=df.index)


def wide(df: pd.DataFrame, metric: str, key=KEY) -> pd.DataFrame:
    """One row per key with a column per arm, plus one column per contrast."""
    w = df.pivot_table(index=key, columns="arm", values=metric, aggfunc="first", observed=True)
    w = w.reindex(columns=ARMS).dropna().reset_index()
    for name, terms in CONTRASTS.items():
        w[name] = sum(sign * w[arm] for arm, sign in terms)
    if "group" in w:
        w["cell"] = cell_name(w)
    return w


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


def table(w: pd.DataFrame, contrast: str, by: list, scale: float = 1.0) -> pd.DataFrame:
    rows = []
    groups = w.groupby(by, sort=False, observed=True) if by else [((), w)]
    for k, g in groups:
        k = k if isinstance(k, tuple) else (k,)
        rows.append(dict(zip(by, k), **cell_stats(g[contrast].to_numpy() * scale)))
    t = pd.DataFrame(rows)
    if "p" in t:
        t["p_holm"] = holm(t["p"])
    return t


def fmt(t: pd.DataFrame, unit: str, digits: int = 2) -> str:
    stat = ("mean", "median", "ci_lo", "ci_hi", "p", "p_holm", "n", "wins", "losses")
    cols = [c for c in t.columns if c not in stat]
    lines = ["| " + " | ".join(cols + ["n", "勝/負", f"平均{unit}", "95% CI", "中位數", "p (Holm)"]) + " |",
             "|" + "---|" * (len(cols) + 6)]
    f = f"{{:+.{digits}f}}"
    for _, r in t.iterrows():
        sig = "**" if r["p_holm"] < 0.05 else ""
        cells = [str(r[c]) for c in cols] + [
            str(int(r["n"])), f"{int(r['wins'])}/{int(r['losses'])}", f"{sig}{f.format(r['mean'])}{sig}",
            f"[{f.format(r['ci_lo'])}, {f.format(r['ci_hi'])}]", f.format(r["median"]), f"{r['p_holm']:.3g}"]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def contrast_block(w: pd.DataFrame, by: list, scale: float, unit: str, digits: int = 2,
                   contrasts=tuple(CONTRASTS)) -> list:
    out = []
    for c in contrasts:
        out += [f"#### {CONTRAST_LABEL[c]}\n", fmt(table(w, c, by, scale), unit, digits), ""]
    return out


def totals(runs: pd.DataFrame) -> str:
    """Sums per arm and data group, the way E10bFT's own report states them."""
    g = runs.groupby(["group", "arm"], observed=True).agg(
        runs=("stream", "size"), scored_gt=("n_scored_gt", "sum"), tp=("tp", "sum"), fp=("fp", "sum"),
        excess=("excess_hits", "sum"), pre_fp=("pre_drift_fp", "sum"),
        roll=("mean_roll_acc", "mean"), warn=("frac_in_warning", "mean")).reset_index()
    g["arm"] = pd.Categorical(g["arm"], ARMS, ordered=True)
    g = g.sort_values(["group", "arm"])
    lines = ["| 資料 | 組別 | 執行數 | 計分漂移 | 命中 | 誤報 | 超額命中 | 漂移前誤報 | 平均滾動準確率 | 警告期比例 |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for _, r in g.iterrows():
        lines.append(f"| {r['group']} | {r['arm']} | {r['runs']} | {r['scored_gt']} | {r['tp']} | {r['fp']} "
                     f"| {r['excess']:.1f} | {r['pre_fp']} | {r['roll']:.4f} | {r['warn']:.1%} |")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(ROOT / "outputs" / "warning_learning_2x2"))
    args = ap.parse_args()
    d = Path(args.dir)
    runs = pd.read_csv(d / "runs.csv")
    gt = pd.read_csv(d / "gt_drifts.csv") if (d / "gt_drifts.csv").exists() else pd.DataFrame()
    missing = set(ARMS) - set(runs["arm"])
    if missing:
        raise SystemExit(f"runs.csv lacks arms {sorted(missing)}; this analysis needs all four")
    runs["learner"] = pd.Categorical(runs["learner"], LEARNER_ORDER, ordered=True)
    runs = runs.sort_values(["learner", "stream"])
    roll = wide(runs, "mean_roll_acc")
    deltas = sorted(runs["delta"].unique()) if "delta" in runs else []

    md = ["# 警告期是否繼續訓練 × 偵測方法（2×2）\n",
          f"資料：{runs['stream'].nunique()} 條資料流 × {runs['learner'].nunique()} 種 learner，"
          f"完整四組的配對 {len(roll)} 組。detector_delta = {', '.join(map(str, deltas))}。"
          "四組都開 1000 步 warning 逾時，所以 base 就是 E10bFT 報告裡的 baseT。"
          "粗體 = Holm 校正後 p < 0.05。\n",
          "偵測指標依 `docs/ECPF_改善誤讀解法_研究報告.md` §1.2：計分窗 = GT 區間 + 3000 步，"
          "命中 / 誤報依 warning 開啟時刻判定，超額命中 = 命中 − 依該次執行窗外誤報率的期望機率命中。"
          "real 資料沒有標準答案，所有事件都記為誤報。\n",
          "## 0. 各組總計\n", totals(runs), ""]

    md += ["## 1. 滾動準確率（主要指標，單位：百分點）\n", "### 全部配對\n"]
    md += contrast_block(roll, [], 100, " (pp)")
    md += ["### 依 learner\n"] + contrast_block(roll, ["learner"], 100, " (pp)")
    md += ["### 依 learner × 資料類型（只列警告期效果與交互作用）\n"]
    md += contrast_block(roll, ["learner", "cell"], 100, " (pp)",
                         contrasts=("learn|base", "learn|e10bft", "interaction"))

    md += ["## 2. 偵測（依 learner，只算有標準答案的資料）\n"]
    scored = runs[runs["group"] != "real"]
    for m, label, s, dg in [("excess_hits", "超額命中", 1, 2), ("fp", "誤報數", 1, 2),
                            ("tp", "命中數", 1, 2), ("pre_drift_fp", "漂移前誤報", 1, 2),
                            ("median_delay", "偵測延遲中位數（步）", 1, 0)]:
        w = wide(scored, m)
        if len(w):
            md += [f"### {label}\n"] + contrast_block(w, ["learner"], s, "", dg)

    md += ["## 3. 其他執行層級指標（依 learner）\n"]
    for m, label, s in [("preq_acc", "累積 prequential 準確率 (pp)", 100),
                        ("roll_acc_in_warning", "警告期內的滾動準確率 (pp)", 100),
                        ("frac_in_warning", "處於警告期的比例 (pp)", 100),
                        ("n_warnings", "警告次數", 1), ("reused_older", "reuse 舊模型次數", 1),
                        ("leader_swaps", "leader 被 shadow 取代次數", 1)]:
        w = wide(runs, m)
        if len(w):
            md += [f"### {label}\n"] + contrast_block(
                w, ["learner"], s, "", contrasts=("learn|base", "learn|e10bft", "interaction"))

    if len(gt):
        gt["learner"] = pd.Categorical(gt["learner"], LEARNER_ORDER, ordered=True)
        gk = KEY + ["gt_index"]
        md += ["## 4. 以真實 drift 時間點對齊的恢復表現（每個 drift 一組配對）\n"]
        for m, label, s in [("drop", "準確率下降幅度 (pp，負值 = 掉得比較少)", 100),
                            ("acc_post_1000", "drift 後 1,000 樣本平均準確率 (pp)", 100),
                            ("acc_post_5000", "drift 後 5,000 樣本平均準確率 (pp)", 100)]:
            w = wide(gt, m, gk)
            if len(w):
                md += [f"### {label}\n"] + contrast_block(
                    w, ["learner"], s, "", contrasts=("learn|base", "learn|e10bft", "interaction"))

    best = roll.nlargest(5, "learn|e10bft")[["stream", "learner"] + ARMS + ["learn|e10bft"]]
    worst = roll.nsmallest(5, "learn|e10bft")[["stream", "learner"] + ARMS + ["learn|e10bft"]]
    md += ["## 5. E10bFT 下不凍結改善最多 / 變差最多的 5 組\n",
           best.to_markdown(index=False, floatfmt=".4f"), "", worst.to_markdown(index=False, floatfmt=".4f"), ""]

    err = d / "errors.log"
    if err.exists():
        md += [f"⚠️ 有執行失敗，詳見 `{err.relative_to(ROOT)}`。\n"]

    # --- plots ---
    colors = {"ht": "#4C78A8", "hf": "#F58518", "hf_all": "#54A24B"}

    # forest: learning effect under each detector, per learner x cell
    tb = table(roll, "learn|base", ["learner", "cell"], 100)
    te = table(roll, "learn|e10bft", ["learner", "cell"], 100)
    fig, ax = plt.subplots(figsize=(8.5, 0.36 * len(tb) + 1.2))
    ys = np.arange(len(tb))[::-1]
    for t, off, mk, lab in [(tb, 0.14, "o", "base"), (te, -0.14, "s", "E10bFT")]:
        for y, (_, rr) in zip(ys, t.iterrows()):
            c = colors[str(rr["learner"])]
            ax.plot([rr["ci_lo"], rr["ci_hi"]], [y + off, y + off], color=c, lw=1.8)
            ax.plot(rr["mean"], y + off, mk, color=c, mfc="white" if rr["p_holm"] >= 0.05 else c, ms=5)
        ax.plot([], [], mk, color="gray", mfc="white", label=lab)
    ax.set_yticks(ys, [f"{r_['learner']}  {r_['cell']}" for _, r_ in tb.iterrows()], fontsize=8)
    ax.axvline(0, color="gray", lw=0.8)
    ax.set_xlabel("Δ mean rolling accuracy, learn − freeze (pp), 95% bootstrap CI")
    ax.set_title("Circle = base, square = E10bFT; filled = Holm p < 0.05")
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(d / "forest_learn_effect.png", dpi=150)

    # interaction plot: mean of each arm per learner
    fig, axes = plt.subplots(1, 2, figsize=(10, 4))
    for ax, (metric, label, s, src) in zip(axes, [("mean_roll_acc", "mean rolling accuracy (%)", 100, runs),
                                                  ("excess_hits", "excess hits per run", 1, scored)]):
        for lr in LEARNER_ORDER:
            g = src[src["learner"] == lr]
            if g.empty:
                continue
            for det, ls in (("base", "--"), ("e10bft", "-")):
                ys_ = [g[g["arm"] == f"{w}_{det}"][metric].mean() * s for w in ("freeze", "learn")]
                ax.plot([0, 1], ys_, ls, marker="o", color=colors[lr], label=f"{lr} {det}")
        ax.set_xticks([0, 1], ["freeze", "learn"])
        ax.set_ylabel(label)
        ax.set_title("Parallel lines = no interaction")
    axes[0].legend(fontsize=7)
    fig.tight_layout()
    fig.savefig(d / "interaction.png", dpi=150)

    # rolling curves for the biggest gain and biggest loss of learning under E10bFT
    fig, axes = plt.subplots(2, 1, figsize=(10, 6))
    for ax, row in zip(axes, [roll.nlargest(1, "learn|e10bft").iloc[0],
                              roll.nsmallest(1, "learn|e10bft").iloc[0]]):
        sel = runs[(runs["stream"] == row["stream"]) & (runs["learner"] == row["learner"])]
        for _, rr in sel.iterrows():
            c = np.array(json.loads(rr["roll_curve"]))
            ax.plot(c[:, 0], c[:, 1], lw=0.9, label=rr["arm"])
        ax.set_title(f"{row['learner']}  {row['stream']}  learn|e10bft Δ={row['learn|e10bft'] * 100:+.2f} pp",
                     fontsize=9)
        ax.legend(fontsize=8)
        ax.set_ylabel("rolling acc")
    fig.tight_layout()
    fig.savefig(d / "curves_extremes.png", dpi=150)

    md += ["## 圖\n",
           "- `forest_learn_effect.png`：各 learner × 資料類型，不凍結 − 凍結 在兩種偵測方法下的差異",
           "- `interaction.png`：四組平均（準確率與超額命中），兩條線平行代表沒有交互作用",
           "- `curves_extremes.png`：E10bFT 下不凍結改善最多 / 變差最多的滾動準確率曲線", ""]
    (d / "summary.md").write_text("\n".join(md), encoding="utf-8")
    print(f"wrote {d / 'summary.md'}")


if __name__ == "__main__":
    main()
