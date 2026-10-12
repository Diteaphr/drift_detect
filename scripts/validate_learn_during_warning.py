"""Paired validation: does training through an open ECPF warning help?

The paper (Anderson et al., ESWA 2019, §3 / Algorithm 1 line 6) and the MOA
reference ``ECPF.java`` both *stop* training while a warning is open; commit
f34933e made that optional (``ecpf_learn_during_warning``). This script runs
every stream under a 2x2 design with everything else identical:

    warning  freeze | learn        (ecpf_learn_during_warning)
    detector base   | e10bft       (docs/實驗脈絡總覽.md, "主方法 E10bFT")

Both detector levels close a warning left open longer than WARNING_TIMEOUT
steps, as E10bFT and its baseline baseT do, so "base" here is baseT. Arm
names are "<warning>_<detector>", e.g. learn_e10bft. One row per run goes to
``runs.csv`` plus one row per ground-truth drift to ``gt_drifts.csv``.
Rerunning resumes: finished (stream, learner, arm) triples are skipped.

    python scripts/validate_learn_during_warning.py --smoke        # 2 streams, 5k
    python scripts/validate_learn_during_warning.py --workers 6    # everything
    python scripts/analyze_learn_during_warning.py                 # stats + plots
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
import traceback
from multiprocessing import Pool
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DATA = ROOT / "data" / "dataset_0921"
OUT = ROOT / "outputs" / "warning_learning_2x2"

LEARNERS: Dict[str, Tuple[str, Dict[str, Any]]] = {
    "ht": ("ht", {}),
    "hf": ("hf", {}),
    "hf_all": ("hf", {"max_features": None}),
}
# Rough per-100k-sample cost, used only to start the longest jobs first.
COST = {"ht": 1, "hf": 7, "hf_all": 11}

# E10bFT as documented in docs/實驗脈絡總覽.md, minus the regression-only
# ecpf_guard_frozen_scale (every stream here is classification).
WARNING_TIMEOUT = 1000
E10BFT = dict(ecpf_reference_signal=True, ecpf_reference_warmup=500,
              ecpf_leader_guard=True)
ARMS = [f"{w}_{d}" for d in ("base", "e10bft") for w in ("freeze", "learn")]

WARM_START = 200
STRIDE = 50
GT_TOLERANCE = 1500      # same as core.run.GT_TOLERANCE
POST_WINDOWS = (1000, 5000)
RECOVERY_HORIZON = 10_000
RECOVERY_RATIO = 0.95    # same as core.metrics.RECOVERY_RATIO


def discover_streams() -> List[Dict[str, str]]:
    out = []
    syn = DATA / "synthetic_dataset"
    for task in ("binary", "multi_classification"):
        for dtype in ("sudden", "gradual", "incremental", "recurring"):
            for f in sorted((syn / task / dtype).glob("*.csv")):
                out.append({"path": str(f), "group": "synthetic", "task": task, "drift_type": dtype})
    for f in sorted((DATA / "insects_dataset" / "multi_classification").glob("*/*.csv")):
        out.append({"path": str(f), "group": "insects", "task": "multi_classification",
                    "drift_type": f.parent.name})
    # Real features with a drift injected at a known point:
    # injected_real_dataset/<task>/<abrupt|gradual>/<method>/<base>_<method>_<mode>_gNN.csv
    for task in ("binary", "multi_classification"):
        for f in sorted((DATA / "injected_real_dataset" / task).glob("*/*/*.csv")):
            mode, method = f.parent.parent.name, f.parent.name
            base = f.stem.split("_" + method)[0]
            out.append({"path": str(f), "group": "injected", "task": task,
                        "drift_type": f"{base}/{mode}/{method}"})
    for task in ("binary", "multi_classification"):
        for f in sorted((DATA / "real_dataset" / task).glob("*/*.csv")):
            out.append({"path": str(f), "group": "real", "task": task, "drift_type": "unknown"})
    return out


def _roll_at(series: List[Tuple[int, float]], t: int) -> Optional[float]:
    val = None
    for ts, v in series:
        if ts > t:
            break
        val = v
    return val


def gt_drift_rows(res: Any, key: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Recovery anchored on the *true* drift, so both arms share the anchor
    (detections differ between arms, so detection-anchored recovery would not
    be paired)."""
    series = [(int(r["t"]), float(r["roll"])) for r in res.preq_hist]
    gts = sorted(res.gt_times)
    rows = []
    for i, g in enumerate(gts):
        nxt = gts[i + 1] if i + 1 < len(gts) else res.n_total
        end = min(g + RECOVERY_HORIZON, nxt)
        pre = _roll_at(series, g)
        after = [(ts, v) for ts, v in series if g < ts <= end]
        row = dict(key, gt_index=i, gt_t=g, acc_pre=pre)
        if not after or pre is None:
            rows.append(row)
            continue
        trough_t, trough = min(after, key=lambda p: p[1])
        rec = next((ts for ts, v in after if ts > trough_t and v >= pre * RECOVERY_RATIO), None)
        row.update(acc_trough=trough, drop=pre - trough,
                   recovery_steps=None if rec is None else rec - g,
                   recovered=rec is not None)
        for w in POST_WINDOWS:
            vals = [v for ts, v in after if ts <= g + w]
            row[f"acc_post_{w}"] = sum(vals) / len(vals) if vals else None
        rows.append(row)
    return rows


def run_one(job: Dict[str, Any]) -> Dict[str, Any]:
    import core.run as cr
    from src.pipeline import load_recurring_stream_pair as _load

    # Real streams ship without a *_drift_times.txt; the batch loader insists
    # on one, so fall back to "no known drifts" instead of crashing.
    def _load_tolerant(path, drift_times_path=None):
        p = Path(path)
        if not p.with_name(p.stem + "_drift_times.txt").exists():
            import numpy as np
            import pandas as pd
            df = pd.read_csv(p)
            return (df.drop(columns=["y"]).to_numpy(dtype=np.float64),
                    df["y"].to_numpy(dtype=float), [])
        return _load(path, drift_times_path)

    cr.load_recurring_stream_pair = _load_tolerant

    mt, kw = LEARNERS[job["learner"]]
    warning, detector = job["arm"].split("_")
    overrides = dict(ecpf_detector_warning_timeout=WARNING_TIMEOUT)
    if detector == "e10bft":
        overrides.update(E10BFT)
    opts = dict(cr.DEFAULT_OPTS, model_type=mt, model_kwargs=kw,
                detector_delta=job["delta"],
                learn_during_warning=warning == "learn",
                config_overrides=overrides)
    key = {k: job[k] for k in ("stream", "group", "task", "drift_type", "learner", "arm")}
    t0 = time.perf_counter()
    try:
        res = cr.run_and_collect(job["path"], warm_start=WARM_START,
                                 max_steps=job["max_steps"], opts=opts, stride=STRIDE)
    except Exception:
        return {"key": key, "error": traceback.format_exc()}

    n = res.n_total
    rolls = [(int(r["t"]), float(r["roll"])) for r in res.preq_hist]
    spans = res.warning_spans

    def in_warn(t: int) -> bool:
        return any(a <= t <= b for a, b in spans)

    rw = [v for t, v in rolls if in_warn(t)]
    ro = [v for t, v in rolls if not in_warn(t)]

    # Detection scoring: an event is a TP if its warning start falls within
    # GT_TOLERANCE of a not-yet-matched true drift (either side).
    gts = sorted(res.gt_times)
    matched = set()
    tp, delays = 0, []
    for e in res.events:
        w = e["warning_t"]
        cand = [g for g in gts if g not in matched and abs(w - g) <= GT_TOLERANCE]
        if cand:
            g = min(cand, key=lambda g: abs(w - g))
            matched.add(g)
            tp += 1
            delays.append(e["confirmation_t"] - g)

    det = [e["details"] for e in res.events]
    reused_older = sum(1 for d in det
                       if d.get("acc_best_on_warning", 0) > d.get("acc_current_on_warning", 0))
    reuse_beats_new = sum(1 for d in det
                          if d.get("acc_best_on_warning", 0) >= d.get("acc_new_on_warning", 0))

    run = dict(
        key,
        delta=job["delta"], n=n, n_gt=len(gts), elapsed=round(time.perf_counter() - t0, 1),
        preq_acc=res.preq_acc,
        mean_roll_acc=sum(v for _, v in rolls) / len(rolls) if rolls else None,
        roll_acc_in_warning=sum(rw) / len(rw) if rw else None,
        roll_acc_outside_warning=sum(ro) / len(ro) if ro else None,
        frac_in_warning=sum(b - a for a, b in spans) / n if n else None,
        n_warnings=len(spans),
        n_events=len(res.events), tp=tp, fp=len(res.events) - tp,
        mean_delay=sum(delays) / len(delays) if delays else None,
        reused_older=reused_older, reuse_beats_new=reuse_beats_new,
        leader_swaps=res.leader_swaps,
        roll_curve=json.dumps([[t, round(v, 4)] for t, v in rolls[::10]]),
        warning_spans=json.dumps([[int(a), int(b)] for a, b in spans]),
    )
    return {"key": key, "run": run, "gt": gt_drift_rows(res, key)}


def _append(path: Path, rows: List[Dict[str, Any]], fields: List[str]) -> None:
    new = not path.exists()
    with path.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


RUN_FIELDS = ["stream", "group", "task", "drift_type", "learner", "arm", "delta", "n", "n_gt",
              "elapsed", "preq_acc", "mean_roll_acc", "roll_acc_in_warning",
              "roll_acc_outside_warning", "frac_in_warning", "n_warnings", "n_events",
              "tp", "fp", "mean_delay", "reused_older", "reuse_beats_new",
              "leader_swaps", "roll_curve", "warning_spans"]
GT_FIELDS = ["stream", "group", "task", "drift_type", "learner", "arm", "gt_index", "gt_t",
             "acc_pre", "acc_trough", "drop", "recovery_steps", "recovered"] + \
            [f"acc_post_{w}" for w in POST_WINDOWS]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    ap.add_argument("--max-steps", type=int, default=0, help="0 = whole stream")
    ap.add_argument("--learners", default="ht,hf,hf_all")
    ap.add_argument("--groups", default="synthetic,insects,real")
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--per-type", type=int, default=0,
                    help="keep only the first N streams of each (task, drift_type); 0 = all")
    ap.add_argument("--arms", default=",".join(ARMS),
                    help="comma list from " + ", ".join(ARMS))
    ap.add_argument("--delta", type=float, default=0.05,
                    help="detector_delta; E10bFT was validated at 0.05 (main defaults to 0.01)")
    ap.add_argument("--match", default="",
                    help="regex; keep only streams whose path matches")
    ap.add_argument("--smoke", action="store_true", help="2 streams x ht, 5k samples")
    args = ap.parse_args()

    out = Path(args.out)
    bad = set(args.arms.split(",")) - set(ARMS)
    if bad:
        ap.error(f"unknown arms {sorted(bad)}; choose from {ARMS}")
    streams = [s for s in discover_streams() if s["group"] in args.groups.split(",")]
    learners = args.learners.split(",")
    if args.match:
        import re
        streams = [s for s in streams if re.search(args.match, s["path"])]
    if args.per_type > 0:
        # Round-robin over sub-kinds (recurring_sudden / _gradual / _incremental)
        # so the first N of a folder are not all one variant.
        buckets: Dict[Tuple[str, str, str], Dict[str, List[Dict[str, str]]]] = {}
        for s in streams:
            parts = Path(s["path"]).stem.split("_")
            sub = "_".join(parts[:2]) if parts[0] == "recurring" else parts[0]
            buckets.setdefault((s["group"], s["task"], s["drift_type"]), {}) \
                   .setdefault(sub, []).append(s)
        streams = []
        for subs in buckets.values():
            lanes = list(subs.values())
            picked, i = [], 0
            while len(picked) < args.per_type and any(lanes):
                if lanes[i % len(lanes)]:
                    picked.append(lanes[i % len(lanes)].pop(0))
                i += 1
            streams += picked
    if args.smoke:
        streams, learners, args.max_steps = streams[:1] + streams[-1:], ["ht"], 5000
        out = out / "smoke"
    out.mkdir(parents=True, exist_ok=True)

    done = set()
    runs_csv = out / "runs.csv"
    if runs_csv.exists():
        with runs_csv.open() as f:
            done = {(r["stream"], r["learner"], r["arm"]) for r in csv.DictReader(f)}

    jobs = []
    for s in streams:
        name = str(Path(s["path"]).relative_to(DATA))
        for lr in learners:
            for arm in args.arms.split(","):
                if (name, lr, arm) in done:
                    continue
                jobs.append(dict(s, stream=name, learner=lr, arm=arm, max_steps=args.max_steps,
                                 delta=args.delta))
    jobs.sort(key=lambda j: -COST[j["learner"]])
    print(f"{len(jobs)} runs to do ({len(done)} already done) -> {out}", flush=True)

    t0 = time.time()
    with Pool(args.workers) as pool:
        for i, r in enumerate(pool.imap_unordered(run_one, jobs), 1):
            k = r["key"]
            tag = f"[{i}/{len(jobs)} {time.time() - t0:6.0f}s] {k['learner']:6} {k['arm']:13} {k['stream']}"
            if "error" in r:
                print(tag, "ERROR\n", r["error"], flush=True)
                with (out / "errors.log").open("a") as f:
                    f.write(tag + "\n" + r["error"] + "\n")
                continue
            _append(runs_csv, [r["run"]], RUN_FIELDS)
            _append(out / "gt_drifts.csv", r["gt"], GT_FIELDS)
            print(tag, f"roll={r['run']['mean_roll_acc']:.4f}", flush=True)


if __name__ == "__main__":
    main()
