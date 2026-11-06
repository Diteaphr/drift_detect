"""Table 4 of the poster: the warning 2x2 on I2's single-tree (ht) runs, synthetic 40 only.

Same layout and bootstrap as Iris's scripts/plot_warning_2x2_summary.py (warning-buffer-exp),
but the numbers come from I2 (outputs/e1_e2/I2-*), so they match Table 3's ht row.
Accuracy = prequential (1 - mean 0/1 error after the 200-step warm start).

    python scripts/plot_table4_i2_ht.py
"""
from glob import glob
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "outputs" / "e1_e2" / "table4_i2_ht_syn40.png"
ARMS = [("baseT", "凍結 + base"), ("baseTL", "繼續訓練 + base"),
        ("E10bFT", "凍結 + E10bFT"), ("E10bFTL", "繼續訓練 + E10bFT")]
COLOR = {"baseT": "#a3abb5", "baseTL": "#56616e", "E10bFT": "#79b4cc", "E10bFTL": "#1d6a86"}
INK, INK2, GRID = "#0b0b0b", "#52514e", "#e4e3df"


def accuracy(stream_dir: str, arm: str) -> float:
    name = Path(stream_dir).name[3:]   # I2-<stream>
    sig = pd.read_csv(f"{stream_dir}/{arm}/signals/{name}__ht-{arm}_error.csv.gz", usecols=["err"])
    return 1 - sig["err"].mean()


def main() -> None:
    dirs = sorted(glob(str(ROOT / "outputs" / "e1_e2" / "I2-*")))
    acc = pd.DataFrame({a: [accuracy(d, a) for d in dirs] for a, _ in ARMS})
    assert len(acc) == 40
    # Table 3 (ht) and i2_verdict.md "S1 single tree (ht)": baseT 0.6139, E10bFT 0.6248
    assert round(acc.baseT.mean(), 4) == 0.6139 and round(acc.E10bFT.mean(), 4) == 0.6248

    rng = np.random.default_rng(0)
    rows = []
    for arm, label in ARMS:
        d = ((acc[arm] - acc.baseT) * 100).to_numpy()
        b = rng.choice(d, size=(5000, len(d)), replace=True).mean(axis=1) if arm != "baseT" else d
        rows.append((arm, label, d.mean(), np.percentile(b, 2.5), np.percentile(b, 97.5), acc[arm].mean()))
        print(f"{label:16s} {acc[arm].mean():.4f}  {d.mean():+.2f} [{rows[-1][3]:+.2f}, {rows[-1][4]:+.2f}]")

    plt.rcParams.update({"font.family": ["Microsoft JhengHei", "Heiti TC", "Noto Sans TC", "sans-serif"],
                         "font.size": 12})
    mono = ["Consolas", "IBM Plex Mono", "monospace"]
    fig, ax = plt.subplots(figsize=(8, 4.2), dpi=200)
    fig.subplots_adjust(left=0.27, right=0.80, top=0.90, bottom=0.2)
    for i, (arm, label, m, lo, hi, a) in enumerate(rows):
        y = len(rows) - 1 - i
        if arm == "baseT":
            ax.plot(0, y, "o", ms=10, color=COLOR[arm], zorder=3)
            ax.text(0.1, y, "對照組（0）", va="center", color=INK2, fontsize=11)
        else:
            ax.plot([lo, hi], [y, y], color=COLOR[arm], lw=3.5, solid_capstyle="round", zorder=2)
            ax.plot(m, y, "o", ms=11, color=COLOR[arm], markeredgecolor="white", markeredgewidth=1.5, zorder=3)
            ax.text(hi + 0.08, y, f"{m:+.2f}", va="center", color=INK2, fontsize=11, family=mono)
        ax.text(1.06, y, f"{a:.4f}", va="center", ha="left", color=INK, fontsize=12,
                family=mono, transform=ax.get_yaxis_transform())
    ax.text(1.06, len(rows) - 0.4, "準確率", ha="left", color=INK2, fontsize=11, transform=ax.get_yaxis_transform())
    ax.set_yticks(range(len(rows)))
    ax.set_yticklabels([r[1] for r in rows][::-1])
    for t, r in zip(ax.get_yticklabels(), rows[::-1]):
        t.set_fontweight("normal" if r[0] == "baseT" else "bold")
    ax.axvline(0, color=INK2, lw=0.9, ls=(0, (4, 3)))
    ax.set_xlim(-0.3, 2.7)
    ax.set_ylim(-0.6, len(rows) - 0.4)
    ax.set_xticks([0, 1, 2], ["0", "+1.0", "+2.0"], family=mono)
    ax.grid(axis="x", color=GRID, lw=0.8)
    ax.tick_params(length=0, labelcolor=INK)
    for s in ax.spines.values():
        s.set_visible(False)
    ax.set_xlabel("相對於凍結 + base 的準確率差（pp）", color=INK2)
    fig.savefig(OUT, facecolor="white")
    print("->", OUT)


if __name__ == "__main__":
    main()
