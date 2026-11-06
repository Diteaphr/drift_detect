"""One-figure summary of the warning 2x2 experiment.

Left: the four paired effects on mean rolling accuracy under the current
setting (1000-step warning timeout, delta 0.05). Right: learn - freeze against
how long the freeze arm spent inside a warning, for the earlier round without a
timeout and for this round's base detector.

    python scripts/plot_warning_2x2_summary.py
"""

from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "outputs" / "warning_learning_2x2"
KEY = ["stream", "learner"]
BINS = [0, 5, 15, 40, 100]
BIN_LABELS = ["< 5%", "5–15%", "15–40%", "> 40%"]

SURFACE, INK, INK2, GRID = "#fcfcfb", "#0b0b0b", "#52514e", "#e4e3df"
E10 = "#2a78d6"      # categorical slot 1: E10bFT
LEARN = "#eb6834"    # categorical slot 2: learning during a warning
RNG = np.random.default_rng(0)
ARMS = [("freeze_base", "凍結 + base（原本的 ECPF）"), ("learn_base", "繼續訓練 + base"),
        ("freeze_e10bft", "凍結 + E10bFT"), ("learn_e10bft", "繼續訓練 + E10bFT")]
ARM_COLOR = {"freeze_base": "#a3abb5", "learn_base": "#56616e", "freeze_e10bft": "#79b4cc", "learn_e10bft": "#1d6a86"}


def boot_ci(d: np.ndarray) -> tuple:
    b = RNG.choice(d, size=(5000, len(d)), replace=True).mean(axis=1)
    return d.mean(), np.percentile(b, 2.5), np.percentile(b, 97.5)


def paired(df: pd.DataFrame, a: str, b: str) -> pd.DataFrame:
    x = df[df.arm == a].set_index(KEY)
    y = df[df.arm == b].set_index(KEY)
    j = x.join(y, lsuffix="_a", rsuffix="_b", how="inner")
    return pd.DataFrame({"d": (j.mean_roll_acc_b - j.mean_roll_acc_a) * 100,
                         "w": j.frac_in_warning_a * 100})


def main() -> None:
    new = pd.read_csv(OUT / "runs.csv")
    old = pd.concat([pd.read_csv(ROOT / "outputs" / f"warning_learning_validation_{s}" / "runs.csv")
                     for s in ("b", "injected", "real")])

    left = [(label, paired(new, "freeze_base", arm), ARM_COLOR[arm], arm) for arm, label in ARMS]
    right = [("上一輪：沒有逾時", paired(old, "freeze", "learn"), "filled"),
             ("這一輪：1000 步逾時（base）", paired(new, "freeze_base", "learn_base"), "hollow")]

    plt.rcParams.update({"font.family": ["Heiti TC", "Arial Unicode MS", "sans-serif"],
                         "font.size": 10.5, "axes.edgecolor": GRID, "axes.labelcolor": INK2,
                         "xtick.color": INK2, "ytick.color": INK2, "text.color": INK,
                         "axes.unicode_minus": False})
    fig = plt.figure(figsize=(13, 5.6), facecolor=SURFACE)
    gs = fig.add_gridspec(1, 2, width_ratios=[1, 1.05], wspace=0.42, left=0.17, right=0.97, top=0.74, bottom=0.22)
    ax1, ax2 = fig.add_subplot(gs[0]), fig.add_subplot(gs[1])
    for ax in (ax1, ax2):
        ax.set_facecolor(SURFACE)
        for s in ("top", "right"):
            ax.spines[s].set_visible(False)

    # ---- left: effects under the current setting ----
    ys = np.arange(len(left))[::-1]
    for y, (label, p, c, arm) in zip(ys, left):
        acc = new[new.arm == arm].mean_roll_acc.mean()
        if arm == "freeze_base":
            ax1.plot(0, y, "o", ms=9, color=c, mec=SURFACE, mew=2)
            ax1.text(0.08, y, f"對照組　平均準確率 {acc:.4f}", va="center", fontsize=9.5, color=INK2)
            continue
        m, lo, hi = boot_ci(p.d.to_numpy())
        ax1.plot([lo, hi], [y, y], color=c, lw=2.4, solid_capstyle="round")
        ax1.plot(m, y, "o", ms=9, color=c, mec=SURFACE, mew=2)
        ax1.text(hi + 0.04, y, f"{m:+.2f}  [{lo:+.2f}, {hi:+.2f}]　準確率 {acc:.4f}", va="center", fontsize=9.5, color=INK2)
    ax1.axvline(0, color=INK2, lw=0.9, ls=(0, (4, 3)))
    ax1.set_yticks(ys, [l for l, _, _, _ in left])
    ax1.tick_params(axis="y", length=0, labelsize=10.5, labelcolor=INK)
    ax1.set_xlim(-0.35, 1.9)
    ax1.set_xlabel("相對於凍結 + base 的準確率差（百分點）")
    ax1.grid(axis="x", color=GRID, lw=0.8)
    ax1.set_axisbelow(True)
    ax1.set_title("A　四種組合：開 E10bFT 才明顯變好", loc="left", fontsize=12, fontweight="bold", pad=30)
    ax1.text(0, 1.03, f"每點 = 與凍結 + base 在同一串流上相比的平均差，線 = 95% CI；{len(left[0][1])} 組配對",
             transform=ax1.transAxes, fontsize=9.5, color=INK2)

    # ---- right: learning effect vs time spent in a warning ----
    xs = np.arange(len(BIN_LABELS))
    counts = {b: [] for b in BIN_LABELS}
    for k, (label, p, style) in enumerate(right):
        p = p.assign(bin=pd.cut(p.w, BINS, labels=BIN_LABELS, include_lowest=True))
        off = -0.12 if k == 0 else 0.12
        for i, b in enumerate(BIN_LABELS):
            g = p[p.bin == b].d.to_numpy()
            counts[b].append(str(len(g)) if len(g) else "–")
            if len(g) == 0:
                continue
            m, lo, hi = boot_ci(g) if len(g) > 1 else (g[0], g[0], g[0])
            x = xs[i] + off
            ax2.plot([x, x], [lo, hi], color=LEARN, lw=2.2, solid_capstyle="round")
            ax2.plot(x, m, "o", ms=9, color=LEARN if style == "filled" else SURFACE, mec=LEARN, mew=2)
    ax2.axhline(0, color=INK2, lw=0.9, ls=(0, (4, 3)))
    ax2.set_xticks(xs, [f"{b}\nn = {' / '.join(counts[b])}" for b in BIN_LABELS])
    ax2.set_xlim(-0.6, len(BIN_LABELS) - 0.4)
    ax2.set_xlabel("凍結組待在 warning 的時間比例")
    ax2.set_ylabel("繼續訓練 − 凍結（百分點）")
    ax2.grid(axis="y", color=GRID, lw=0.8)
    ax2.set_axisbelow(True)
    ax2.axvspan(1.5, len(BIN_LABELS) - 0.4, color=LEARN, alpha=0.06, lw=0)
    max_new = right[1][1].w.max()
    ax2.text(len(BIN_LABELS) - 0.45, -0.55, f"加了逾時後沒有串流落在這裡（這一輪最高 {max_new:.1f}%）",
             ha="right", va="bottom", fontsize=9, color=INK2)
    from matplotlib.lines import Line2D
    ax2.legend([Line2D([], [], marker="o", ls="", ms=9, color=LEARN, mec=LEARN, mew=2),
                Line2D([], [], marker="o", ls="", ms=9, color=SURFACE, mec=LEARN, mew=2)],
               [f"上一輪：沒有逾時（n 左）", f"這一輪：1000 步逾時，base（n 右）"],
               loc="upper left", frameon=False, fontsize=9.5)
    ax2.set_title("B　繼續訓練只在 warning 開很久時有幫助", loc="left", fontsize=12, fontweight="bold", pad=30)
    ax2.text(0, 1.03, "每點 = 該區間配對的平均，線 = 95% CI", transform=ax2.transAxes, fontsize=9.5, color=INK2)

    fig.suptitle("PAN 的 E10bFT 穩定提升準確率；warning 期間繼續訓練的好處，被 1000 步逾時吃掉了",
                 x=0.03, y=0.96, ha="left", fontsize=14, fontweight="bold")
    fig.text(0.03, 0.04, "注意：上一輪除了沒有逾時，δ 也不同（0.01 vs 0.05），且 B 圖是觀察到的相關，不是操控 warning 長度得到的結果。"
             "資料：dataset_0921，synthetic / injected / INSECTS / real。",
             fontsize=8.8, color=INK2)
    out = OUT / "summary_figure.png"
    fig.savefig(out, dpi=200, facecolor=SURFACE)
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
