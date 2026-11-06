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
import math
import os
import re
import statistics
import sys
import time
import traceback
from multiprocessing import Pool

import numpy as np
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.ecpf import load_drift_intervals_file  # noqa: E402

DATA = ROOT / "data" / "dataset_0921"
OUT = ROOT / "outputs" / "warning_learning_2x2"

LEARNERS: Dict[str, Tuple[str, Dict[str, Any]]] = {
    "ht": ("ht", {}),
    "hf": ("hf", {}),
    "hf_all": ("hf", {"max_features": None}),
    # Main learner of the I1/I2 ablation (scripts/run_e1_e2.py on
    # feat/ecpf-dataflow-lifecycle), which the poster's Table 3 comes from.
    "hf10sqrt": ("hf", {"n_trees": 10, "max_features": "sqrt"}),
}
# Rough per-100k-sample cost, used only to start the longest jobs first.
COST = {"ht": 1, "hf": 7, "hf_all": 11, "hf10sqrt": 14}

# E10bFT as documented in docs/實驗脈絡總覽.md, minus the regression-only
# ecpf_guard_frozen_scale (every stream here is classification).
WARNING_TIMEOUT = 1000
E10BFT = dict(ecpf_reference_signal=True, ecpf_reference_warmup=500,
              ecpf_leader_guard=True)
ARMS = [f"{w}_{d}" for d in ("base", "e10bft") for w in ("freeze", "learn")]

WARM_START = 200
STRIDE = 50
# Detection scoring follows docs/ECPF_改善誤讀解法_研究報告.md §1.2 (E11 on),
# ported from scripts/run_e1_e2.py and diagnose_regression_fp.classify() on the
# tag archive/ecpf-misread-2026-10.
SCORE_EXT = 3000         # scoring window = GT interval + this many steps
ECHO_GAP = 3000          # out-of-window event this soon after a hit GT start = echo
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


def score_events(events: List[Dict[str, Any]], intervals: List[Tuple[int, int]],
                 n: int) -> Dict[str, Any]:
    """Label each event by its warning time: hit (first in an unclaimed window),
    echo_inwin (in a claimed window, not an FP), echo (outside, within ECHO_GAP
    of a hit GT start), orphan (the rest). FP = echo + orphan. Excess hits = hits
    minus those a drift-blind Poisson detector at this run's out-of-window
    false-alarm rate would score by chance."""
    windows = [(s, e + SCORE_EXT) for s, e in intervals]
    starts = [s for s, _ in intervals]
    claimed, hit_starts, delays = set(), set(), []
    count = {"hit": 0, "echo_inwin": 0, "echo": 0, "orphan": 0}
    labelled = []
    for wt, ct in sorted((int(e["warning_t"]), int(e["confirmation_t"])) for e in events):
        win = next((k for k, (s, e) in enumerate(windows) if s <= wt <= e), None)
        prev_gt = max((s for s in starts if s <= wt), default=None)
        if win is not None and win not in claimed:
            claimed.add(win)
            hit_starts.add(starts[win])
            delays.append(wt - starts[win])
            label = "hit"
        elif win is not None:
            label = "echo_inwin"
        elif prev_gt is not None and prev_gt in hit_starts and wt - prev_gt <= ECHO_GAP:
            label = "echo"
        else:
            label = "orphan"
        count[label] += 1
        labelled.append([wt, ct, label])
    fp = count["echo"] + count["orphan"]

    clipped = sorted((s, min(e, n)) for s, e in windows)
    cover, end = 0, WARM_START
    for s, e in clipped:  # length of the union of the windows
        cover += max(0, e - max(s, end))
        end = max(end, e)
    outside = n - WARM_START - cover
    lam = fp / outside if outside > 0 else 0.0
    chance = float(sum(1 - math.exp(-lam * (e - s)) for s, e in clipped))
    first = starts[0] if starts else None
    return dict(
        tp=count["hit"], fp=fp, echo=count["echo"], orphan=count["orphan"],
        echo_inwin=count["echo_inwin"], chance_hits=chance, excess_hits=count["hit"] - chance,
        pre_drift_fp=sum(1 for e in events if first is not None and e["warning_t"] < first),
        median_delay=statistics.median(delays) if delays else None,
        events=json.dumps(labelled),
    )


def timing_fields(log: List[Dict[str, float]]) -> Dict[str, Any]:
    if not log:
        return dict(n_drift_handled=0)
    med = lambda k: statistics.median(d[k] for d in log)
    return dict(
        n_drift_handled=len(log),
        buffer_median=med("buffer"), fit_ms_median=med("fit_ms"), drift_ms_median=med("drift_ms"),
        fit_ms_max=max(d["fit_ms"] for d in log), drift_ms_total=sum(d["drift_ms"] for d in log),
        drift_timing=json.dumps([[d["buffer"], round(d["fit_ms"], 2), round(d["drift_ms"], 2), d["pool"]]
                                 for d in log]),
    )


def _time_drift_handling(log: List[Dict[str, float]]) -> None:
    """Time each ECPF drift: the whole on_drift() call, and inside it the fit of
    the fresh model on the warning buffer. One dict per drift goes to ``log``."""
    from src import ecpf as E

    if getattr(E.ECPFMetaLearner, "_timed", False):
        return
    orig_drift, orig_fit = E.ECPFMetaLearner.on_drift, E.ECPFMetaLearner._fit_on_buffer
    fit_s: List[float] = []

    def timed_fit(self, model, buffer):
        t0 = time.perf_counter()
        orig_fit(self, model, buffer)
        fit_s.append(time.perf_counter() - t0)

    def timed_drift(self, prediction_model, buffer):
        fit_s.clear()
        t0 = time.perf_counter()
        out = orig_drift(self, prediction_model, buffer)
        log.append({"buffer": len(buffer), "fit_ms": 1000 * sum(fit_s),
                    "drift_ms": 1000 * (time.perf_counter() - t0),
                    "pool": sum(1 for m in self.slots if m is not None)})
        return out

    E.ECPFMetaLearner._fit_on_buffer = timed_fit
    E.ECPFMetaLearner.on_drift = timed_drift
    E.ECPFMetaLearner._timed = True


DRIFT_LOG: List[Dict[str, float]] = []
STEP_LOG: List[Tuple[int, int]] = []


def _record_steps(log: List[Tuple[int, int]]) -> None:
    """Record (t, correct) for every prediction the pipeline makes."""
    from src.pipeline import ConceptDriftPipeline as CP

    if getattr(CP, "_steps_recorded", False):
        return
    orig = CP.run_stream

    def run_stream(self, *a, **kw):
        for out in orig(self, *a, **kw):
            t, y_true, y_pred = out[0], out[1], out[2]
            log.append((int(t), int(y_pred == y_true)))
            yield out

    CP.run_stream = run_stream
    CP._steps_recorded = True


def correct_path(out: Path, stream: str, learner: str, arm: str) -> Path:
    return out / "correct" / (re.sub(r"[^A-Za-z0-9_.-]+", "__", stream) + f"__{learner}__{arm}.npz")


def run_one(job: Dict[str, Any]) -> Dict[str, Any]:
    import core.run as cr
    from src.pipeline import load_recurring_stream_pair as _load

    _time_drift_handling(DRIFT_LOG)
    DRIFT_LOG.clear()
    if job.get("correct_dir"):
        _record_steps(STEP_LOG)
        STEP_LOG.clear()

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

    gts = sorted(res.gt_times)
    # GT intervals that start inside the warm-up are not scored (E11 rule).
    gt_file = Path(job["path"]).with_name(Path(job["path"]).stem + "_drift_times.txt")
    ivs = load_drift_intervals_file(str(gt_file)) if gt_file.exists() else []
    ivs = sorted((int(a), int(b)) for a, b in ivs if WARM_START <= a < n)
    if not ivs:
        # Streams without interval files (real data) have no ground truth.
        ivs = [(g, g) for g in gts if WARM_START <= g < n]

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
        n_events=len(res.events), n_scored_gt=len(ivs),
        **score_events(res.events, ivs, n),
        **timing_fields(DRIFT_LOG),
        reused_older=reused_older, reuse_beats_new=reuse_beats_new,
        leader_swaps=res.leader_swaps,
        roll_curve=json.dumps([[t, round(v, 4)] for t, v in rolls[::10]]),
        warning_spans=json.dumps([[int(a), int(b)] for a, b in spans]),
    )
    if job.get("correct_dir") and STEP_LOG:
        # 1 = correct, 0 = wrong, 2 = no prediction recorded at that step
        arr = np.full(n, 2, dtype=np.uint8)
        ts, cs = zip(*STEP_LOG)
        arr[np.asarray(ts)] = np.asarray(cs, dtype=np.uint8)
        dest = correct_path(Path(job["correct_dir"]), job["stream"], job["learner"], job["arm"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(dest, correct=arr)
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
              "n_scored_gt", "tp", "fp", "echo", "orphan", "echo_inwin", "chance_hits",
              "excess_hits", "pre_drift_fp", "median_delay", "reused_older", "reuse_beats_new",
              "leader_swaps", "n_drift_handled", "buffer_median", "fit_ms_median", "drift_ms_median",
              "fit_ms_max", "drift_ms_total", "roll_curve", "warning_spans", "events", "drift_timing"]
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
    ap.add_argument("--streams-from", default="",
                    help="comma list of earlier runs.csv files; keep only the streams they ran")
    ap.add_argument("--save-correct", action="store_true",
                    help="also save every step's correct/wrong to <out>/correct/*.npz")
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
    if args.streams_from:
        keep = set()
        for f in args.streams_from.split(","):
            with open(f) as fh:
                keep |= {r["stream"] for r in csv.DictReader(fh)}
        streams = [s for s in streams if str(Path(s["path"]).relative_to(DATA)) in keep]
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
                                 delta=args.delta, correct_dir=str(out) if args.save_correct else ""))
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
