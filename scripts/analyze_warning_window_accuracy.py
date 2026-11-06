"""Accuracy inside the warning window: learn vs freeze on the same steps.

Needs a run of validate_learn_during_warning.py with --save-correct. For every
(stream, learner, detector) pair, the comparison window is the FREEZE arm's
warning spans -- the steps where freezing stops the leader learning -- and both
arms are scored on exactly those steps:

    warning          the freeze arm's warning spans
    warning+500      the same spans, each extended 500 steps past its end
    whole stream     every step after warm-up (for reference)

    python scripts/analyze_warning_window_accuracy.py [--dir outputs/warning_learning_2x2_steps]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).parent))
from validate_learn_during_warning import WARM_START, correct_path  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
TAIL = 500
MIN_STEPS = 50
RNG = np.random.default_rng(0)
WINDOWS = {"warning": "warning 期間", "warning+500": f"warning 期間 + 結束後 {TAIL} 步", "whole": "整條串流"}


def mask_from_spans(spans, n: int, tail: int = 0) -> np.ndarray:
    m = np.zeros(n, dtype=bool)
    for a, b in spans:
        m[max(int(a), 0):min(int(b) + tail, n)] = True
    return m


def boot(d: np.ndarray):
    b = RNG.choice(d, size=(5000, len(d)), replace=True).mean(axis=1)
    return d.mean(), np.percentile(b, 2.5), np.percentile(b, 97.5)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(ROOT / "outputs" / "warning_learning_2x2_steps"))
    args = ap.parse_args()
    d = Path(args.dir)
    runs = pd.read_csv(d / "runs.csv")
    rows = []
    for (stream, learner), g in runs.groupby(["stream", "learner"]):
        group = g.group.iloc[0]
        for det in ("base", "e10bft"):
            fr = g[g.arm == f"freeze_{det}"]
            if fr.empty or (g.arm == f"learn_{det}").sum() == 0:
                continue
            fz = np.load(correct_path(d, stream, learner, f"freeze_{det}"))["correct"]
            lr = np.load(correct_path(d, stream, learner, f"learn_{det}"))["correct"]
            n = min(len(fz), len(lr))
            fz, lr = fz[:n], lr[:n]
            seen = (fz < 2) & (lr < 2)
            seen[:WARM_START] = False
            spans = json.loads(fr.warning_spans.iloc[0])
            masks = {"warning": mask_from_spans(spans, n), "warning+500": mask_from_spans(spans, n, TAIL),
                     "whole": np.ones(n, dtype=bool)}
            for w, m in masks.items():
                m = m & seen
                k = int(m.sum())
                rows.append(dict(stream=stream, group=group, learner=learner, detector=det, window=w,
                                 steps=k, acc_freeze=fz[m].mean() if k else np.nan,
                                 acc_learn=lr[m].mean() if k else np.nan))
    df = pd.DataFrame(rows)
    df["delta_pp"] = (df.acc_learn - df.acc_freeze) * 100
    df.to_csv(d / "warning_window_accuracy.csv", index=False)

    out = ["# warning 期間的準確率：繼續訓練 − 凍結\n",
           f"比較區段固定用凍結組的 warning 期間，兩組在完全相同的步數上計分。"
           f"每組配對 = 同一串流、同一 learner、同一偵測器；區段少於 {MIN_STEPS} 步的配對不列入平均。\n"]
    for det, name in (("base", "base"), ("e10bft", "E10bFT")):
        out += [f"## 偵測器：{name}\n",
                "| 區段 | 配對數 | 凍結 | 繼續訓練 | 差（pp）| 95% CI | 勝/負 | 合併所有步數的差（pp）|",
                "|---|---|---|---|---|---|---|---|"]
        for w, label in WINDOWS.items():
            x = df[(df.detector == det) & (df.window == w) & (df.steps >= MIN_STEPS)]
            if x.empty:
                continue
            m, lo, hi = boot(x.delta_pp.to_numpy())
            pooled = ((x.acc_learn - x.acc_freeze) * x.steps).sum() / x.steps.sum() * 100
            out.append(f"| {label} | {len(x)} | {x.acc_freeze.mean():.4f} | {x.acc_learn.mean():.4f} | "
                       f"{m:+.2f} | [{lo:+.2f}, {hi:+.2f}] | {(x.delta_pp > 0).sum()}/{(x.delta_pp < 0).sum()} | {pooled:+.2f} |")
        out.append("")
        x = df[(df.detector == det) & (df.window == "warning") & (df.steps >= MIN_STEPS)]
        out += [f"### 依資料組（warning 期間，{name}）\n", "| 資料組 | 配對數 | 平均步數 | 差（pp）| 95% CI |", "|---|---|---|---|---|"]
        for grp, gx in x.groupby("group"):
            m, lo, hi = boot(gx.delta_pp.to_numpy()) if len(gx) > 1 else (gx.delta_pp.iloc[0],) * 3
            out.append(f"| {grp} | {len(gx)} | {gx.steps.mean():.0f} | {m:+.2f} | [{lo:+.2f}, {hi:+.2f}] |")
        out.append("")
    (d / "warning_window_accuracy.md").write_text("\n".join(out), encoding="utf-8")
    print("\n".join(out))


if __name__ == "__main__":
    main()
