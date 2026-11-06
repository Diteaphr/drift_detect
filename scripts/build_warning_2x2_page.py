"""Build the interactive results page for the warning 2x2 experiment.

Reads the runs written by validate_learn_during_warning.py, the ground-truth
drift intervals and dataset metadata, and writes one self-contained HTML file
(template: scripts/warning_2x2_page.html, data embedded as JSON).

Per-event times (warning start, confirmation, label) only exist for runs made
after the script started saving them; rows from --events take precedence over
rows from --runs for the same (stream, learner, arm).

    python scripts/build_warning_2x2_page.py \
        --runs outputs/warning_learning_2x2 --events outputs/warning_learning_2x2_events
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "dataset_0921"
TEMPLATE = Path(__file__).with_name("warning_2x2_page.html")
# The final experiment set: every INSECTS stream and every multi-class synthetic
# stream (sudden / gradual / incremental / recurring_sudden / _gradual / _incremental).
SCOPES = [
    ("all", "全部", lambda s: True),
    ("final", "最終實驗集", lambda s: s.startswith("insects_dataset/")
        or s.startswith("synthetic_dataset/multi_classification/")),
]
NUM = ["n", "n_gt", "n_scored_gt", "tp", "fp", "echo", "orphan", "echo_inwin", "chance_hits",
       "excess_hits", "pre_drift_fp", "median_delay", "mean_roll_acc", "preq_acc",
       "roll_acc_in_warning", "roll_acc_outside_warning", "frac_in_warning", "n_warnings",
       "n_events", "leader_swaps", "delta"]


def _num(v):
    if v in ("", None):
        return None
    f = float(v)
    return int(f) if f.is_integer() and abs(f) < 1e12 else round(f, 5)


def read_runs(d: Path):
    p = d / "runs.csv"
    if not p.exists():
        return {}
    out = {}
    with p.open() as f:
        for r in csv.DictReader(f):
            out[(r["stream"], r["learner"], r["arm"])] = r
    return out


def describe(stream: str, group: str) -> dict:
    """What the stream is and how its drift was made, from the dataset's own files."""
    p = DATA / stream
    name = p.stem
    info = {"source": "", "how": ""}
    if group == "synthetic":
        gen = "SEA" if "sea" in name else "Hyperplane" if "hyperplane" in name else "RBF（4 類）" if "rbf" in name else ""
        kind = name.split("_")[0]
        if kind == "recurring":
            kind = "recurring_" + name.split("_")[1]
        info.update(source=f"{gen} 生成器", how=kind)
    else:
        meta = next((m for m in (p.with_suffix(".json"), p.with_name(name + "_meta.json")) if m.exists()), None)
        m = json.loads(meta.read_text()) if meta else {}
        if group == "injected":
            info.update(source=m.get("source_dataset", ""),
                        how=f"{m.get('method', '')} · {m.get('abruptness', '')} · 寬 {m.get('drift_width', '')} 步")
        elif group == "insects":
            info.update(source="INSECTS（Souza et al. 2020）",
                        how=m.get("temperature_drift_description", m.get("paper_name", "")))
        else:
            info.update(source=m.get("source", ""), how="真實資料，沒有標準答案")
    with p.open() as f:
        header = f.readline().strip().split(",")
    info["n_features"] = len([c for c in header if c != "y"])
    return info


def intervals(stream: str):
    gt = (DATA / stream).with_name(Path(stream).stem + "_drift_times.txt")
    if not gt.exists():
        return []
    return [[int(a), int(b)] for a, b in json.loads(gt.read_text())]


def figure_data(runs_dir: Path, keep=lambda s: True) -> dict:
    """The numbers behind plot_warning_2x2_summary.py's two panels, computed the
    same way (same bootstrap seed), for the page to draw itself. ``keep`` limits
    the streams counted."""
    import sys

    import pandas as pd

    sys.path.insert(0, str(Path(__file__).parent))
    import plot_warning_2x2_summary as P

    new = pd.read_csv(runs_dir / "runs.csv")
    new = new[new.stream.map(keep)]
    old = pd.concat([pd.read_csv(ROOT / "outputs" / f"warning_learning_validation_{s}" / "runs.csv")
                     for s in ("b", "injected", "real")])
    # each arm against the original ECPF (freeze + base) on the same stream
    left = []
    for arm, label in P.ARMS:
        p = P.paired(new, "freeze_base", arm)
        m, lo, hi = (0.0, 0.0, 0.0) if arm == "freeze_base" else P.boot_ci(p.d.to_numpy())
        # every pair's own difference, for the strip of dots behind the mean
        pts = [[round(float(v), 3), Path(st).stem, lr] for (st, lr), v in p.d.items()]
        left.append(dict(arm=arm, label=label.split("（")[0], mean=m, lo=lo, hi=hi, n=len(p),
                         acc=float(new[new.arm == arm].mean_roll_acc.mean()),
                         pts=[] if arm == "freeze_base" else pts))
    series = []
    for label, p, style in [("上一輪：沒有逾時", P.paired(old, "freeze", "learn"), "filled"),
                            ("這一輪：1000 步逾時，base", P.paired(new, "freeze_base", "learn_base"), "hollow")]:
        p = p.assign(bin=pd.cut(p.w, P.BINS, labels=P.BIN_LABELS, include_lowest=True))
        pts = []
        for b in P.BIN_LABELS:
            g = p[p.bin == b].d.to_numpy()
            if len(g) == 0:
                pts.append(dict(n=0))
                continue
            m, lo, hi = P.boot_ci(g) if len(g) > 1 else (g[0], g[0], g[0])
            pts.append(dict(n=len(g), mean=m, lo=lo, hi=hi))
        series.append(dict(label=label, style=style, points=pts, max_w=float(p.w.max())))
    # false alarms per run, by data group and learner (streams with ground truth only)
    fp_rows = []
    cells = [("synthetic", "binary", "合成 · 二元"), ("synthetic", "multi_classification", "合成 · 多類別"),
             ("injected", None, "injected"), ("insects", None, "INSECTS")]
    for group, task, name in cells:
        g = new[(new.group == group) & ((new.task == task) if task else True)]
        for learner in ("ht", "hf_all"):
            x = g[g.learner == learner]
            if x.empty:
                continue
            row = dict(label=name, learner=learner, runs=int((x.arm == "freeze_base").sum()))
            for arm, _ in P.ARMS:
                row[arm] = float(x[x.arm == arm].fp.mean())
            fp_rows.append(row)
    # learn - freeze near the freeze arm's warnings, from the saved rolling curves
    # (one point per 500 steps, each the accuracy of the last 500 predictions)
    import numpy as np

    rng = np.random.default_rng(0)

    def boot(x):
        b = rng.choice(x, size=(5000, len(x)), replace=True).mean(axis=1)
        return float(x.mean()), float(np.percentile(b, 2.5)), float(np.percentile(b, 97.5))

    # Figure B: the same comparison as A, scored only near the original ECPF's
    # (freeze + base) warnings -- the roll-curve points (one per 500 steps, each the
    # accuracy of the last 500 predictions) whose window overlaps one of its spans
    per_arm = {arm: [] for arm, _ in P.ARMS}
    acc_arm = {arm: [] for arm, _ in P.ARMS}
    skipped = 0
    pair_pts = {arm: [] for arm, _ in P.ARMS}
    for (stream, learner), g in new.groupby(["stream", "learner"]):
        curves = {}
        for arm, _ in P.ARMS:
            r = g[g.arm == arm]
            if r.empty:
                break
            curves[arm] = np.array(json.loads(r.roll_curve.iloc[0]), dtype=float)
        else:
            # the arms' curves are sampled at slightly different steps (events add
            # samples), so read every arm at freeze + base's sample steps
            spans = json.loads(g[g.arm == "freeze_base"].warning_spans.iloc[0])
            ref = curves["freeze_base"]
            pts = np.array([t for t in ref[:, 0] if t >= 500 and any(a < t and t - 500 < b for a, b in spans)])
            if not len(pts):
                skipped += 1
                continue
            at = {arm: np.interp(pts, c[:, 0], c[:, 1]) for arm, c in curves.items()}
            base = at["freeze_base"].mean()
            for arm, _ in P.ARMS:
                v = at[arm].mean()
                per_arm[arm].append((v - base) * 100)
                acc_arm[arm].append(v)
                pair_pts[arm].append([round(float((v - base) * 100), 3), Path(stream).stem, learner])
    warn_rows = []
    for arm, label in P.ARMS:
        d = np.array(per_arm[arm])
        m, lo, hi = (0.0, 0.0, 0.0) if arm == "freeze_base" else boot(d)
        warn_rows.append(dict(arm=arm, label=label.split("（")[0], mean=m, lo=lo, hi=hi, n=len(d),
                              acc=float(np.mean(acc_arm[arm])), skipped=skipped,
                              pts=[] if arm == "freeze_base" else pair_pts[arm]))
    rnd = lambda v: round(float(v), 4) if isinstance(v, float) or hasattr(v, "item") else v
    clean = lambda d: {k: rnd(v) for k, v in d.items()}
    return dict(left=[clean(d) for d in left], bins=P.BIN_LABELS, fp=[clean(d) for d in fp_rows], warn=[clean(d) for d in warn_rows],
                series=[dict(s, points=[clean(q) for q in s["points"]], max_w=round(s["max_w"], 1)) for s in series])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", default=str(ROOT / "outputs" / "warning_learning_2x2"))
    ap.add_argument("--events", default=str(ROOT / "outputs" / "warning_learning_2x2_events"))
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    rows = read_runs(Path(args.runs))
    rows.update(read_runs(Path(args.events)))

    runs, streams = [], {}
    for (stream, learner, arm), r in sorted(rows.items()):
        rec = {"stream": stream, "learner": learner, "arm": arm}
        rec.update({k: _num(r.get(k)) for k in NUM if k in r})
        rec["roll"] = json.loads(r["roll_curve"])
        rec["spans"] = json.loads(r["warning_spans"])
        rec["events"] = json.loads(r["events"]) if r.get("events") else None
        runs.append(rec)
        if stream not in streams:
            streams[stream] = dict(
                id=stream, group=r["group"], task=r["task"], drift_type=r["drift_type"],
                name=Path(stream).stem, n=_num(r["n"]), intervals=intervals(stream),
                **describe(stream, r["group"]))
        streams[stream].setdefault("learners", set()).add(learner)
    for s in streams.values():
        s["learners"] = sorted(s["learners"], key=["ht", "hf_all"].index)

    scopes = [dict(id=k, label=label, streams=[s for s in streams if keep(s)]) for k, label, keep in SCOPES]
    data = {"streams": list(streams.values()), "runs": runs, "scopes": scopes,
            "figure": {k: figure_data(Path(args.runs), keep) for k, _, keep in SCOPES},
            "settings": {"delta": sorted({r["delta"] for r in runs if r.get("delta") is not None}),
                         "warning_timeout": 1000, "score_ext": 3000, "warm_start": 200}}
    blob = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html = TEMPLATE.read_text(encoding="utf-8").replace("/*__DATA__*/null", blob)
    out = Path(args.out) if args.out else Path(args.runs) / "warning_2x2.html"
    out.write_text(html, encoding="utf-8")
    n_ev = sum(r["events"] is not None for r in runs)
    print(f"wrote {out} ({out.stat().st_size / 1e6:.1f} MB): {len(streams)} streams, "
          f"{len(runs)} runs, {n_ev} with per-event times")


if __name__ == "__main__":
    main()
