import csv
import json
import re
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
CHARTS = HERE / "charts"

INK = "#191919"
INK2 = "#666666"
GRID = "#e6e6e6"
BLUE = "#257de0"
ORANGE = "#f47230"
AQUA = "#00b894"
YELLOW = "#f2a600"
GRAY = "#9c9c9c"
BLUE_RAMP = ["#84b9f3", "#338ced", "#1b64be", "#0e3d7e"]

plt.rcParams.update({
    "font.family": "DejaVu Sans",
    "font.size": 10,
    "axes.edgecolor": GRID,
    "axes.labelcolor": INK2,
    "axes.titlecolor": INK,
    "axes.titlesize": 11,
    "axes.titleweight": "bold",
    "axes.titlelocation": "left",
    "axes.spines.top": False,
    "axes.spines.right": False,
    "axes.grid": True,
    "axes.axisbelow": True,
    "grid.color": GRID,
    "grid.linewidth": 0.8,
    "xtick.color": INK2,
    "ytick.color": INK2,
    "lines.linewidth": 2,
    "figure.dpi": 150,
    "savefig.bbox": "tight",
})


def latest(prefix):
    # exact name plus the runner's 10-digit timestamp, so "exp4-gap0" doesn't pick up "exp4-gap0-fixed"
    runs = sorted(p for p in RESULTS.glob(f"{prefix}-*")
                  if re.fullmatch(rf"{re.escape(prefix)}-\d{{10}}", p.name) and (p / "summary.json").exists())
    return runs[-1] if runs else None


def load(run):
    summary = json.loads((run / "summary.json").read_text())
    with open(run / "scans.csv") as f:
        scans = list(csv.DictReader(f))
    with open(run / "queue.csv") as f:
        queue = list(csv.DictReader(f))
    return summary, scans, queue


def label_end(ax, x, y, text, color=INK, dx=6, dy=0):
    ax.annotate(text, (x, y), xytext=(dx, dy), textcoords="offset points",
                va="center", fontsize=9, color=color)


def exp1():
    rows = []
    for w in (1, 5, 10, 20):
        run = latest(f"exp1-w{w}")
        if run:
            rows.append((w, *load(run)))
    if not rows:
        return
    ws = [r[0] for r in rows]
    tput = [r[1]["throughput_per_min"] for r in rows]
    base = tput[0] / ws[0]

    fig, ax = plt.subplots(figsize=(6.4, 3.6))
    ax.plot(ws, [base * w for w in ws], color=GRAY, linestyle=(0, (4, 3)), linewidth=1.5)
    ax.plot(ws, tput, color=BLUE, marker="o", markersize=7, markeredgecolor="white", markeredgewidth=2)
    for w, t in zip(ws, tput):
        ax.annotate(f"{t:.0f}", (w, t), xytext=(-14, 8) if w == ws[0] else (0, -16), textcoords="offset points",
                    ha="center", fontsize=9, color=INK)
    label_end(ax, ws[-1], base * ws[-1], "perfect scaling", INK2)
    label_end(ax, ws[-1], tput[-1], "measured", INK)
    ax.set_xticks(ws)
    ax.set_xlabel("SAST workers")
    ax.set_ylabel("scans completed per minute")
    ax.set_title("Throughput grows with workers, but less than linearly")
    ax.set_ylim(bottom=0)
    ax.set_xlim(0, ws[-1] * 1.35)
    fig.savefig(CHARTS / "exp1_throughput.png")
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(6.4, 3.6))
    for key, color, name in (("p50_s", BLUE, "median"), ("p95_s", ORANGE, "p95")):
        vals = [r[1][key] for r in rows]
        ax.plot(ws, vals, color=color, marker="o", markersize=7, markeredgecolor="white", markeredgewidth=2)
        label_end(ax, ws[-1], vals[-1], name, INK)
    ax.set_xticks(ws)
    ax.set_yscale("log")
    ax.set_xlabel("SAST workers")
    ax.set_ylabel("PR wait, submit to verdict (s, log)")
    ax.set_title("How long a developer waits for the verdict (200-PR burst)")
    ax.set_xlim(0, ws[-1] * 1.2)
    fig.savefig(CHARTS / "exp1_latency.png")
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(6.4, 3.6))
    for (w, s, scans, queue), color in zip(rows, BLUE_RAMP):
        spans = [(float(r["submit_s"]), float(r["complete_s"]) if r["complete_s"] else float("inf")) for r in scans]
        end = max(c for _, c in spans if c != float("inf"))
        t = [i * 0.5 for i in range(int(end * 2) + 4)]
        depth = [sum(1 for a, c in spans if a <= x < c) for x in t]
        ax.plot(t, depth, color=color, label=f"{w} worker{'s' if w > 1 else ''}: cleared in {end:.0f}s")
    ax.set_xlabel("seconds since the burst started")
    ax.set_ylabel("scans waiting or in progress")
    ax.set_title("Queue backlog drains faster with more workers")
    ax.legend(frameon=False, fontsize=9, loc="upper right")
    ax.set_ylim(bottom=0)
    ax.set_xlim(left=0)
    fig.savefig(CHARTS / "exp1_queue.png")
    plt.close(fig)

    with open(CHARTS / "exp1_table.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["workers", "makespan_s", "throughput_per_min", "p50_s", "p95_s", "lost", "cold_start_s"])
        for r in rows:
            s = r[1]
            w.writerow([r[0], s["makespan_s"], s["throughput_per_min"], s["p50_s"], s["p95_s"], s["lost"], s["cold_start_s"]])


def exp2():
    runs = []
    for v in (600, 120, 30, 5, 2):
        run = latest(f"exp2-vt{v}")
        if run:
            runs.append((v, *load(run)))
    if not runs:
        return

    fig, axes = plt.subplots(1, len(runs), figsize=(9.6, 3.2), sharey=True)
    if len(runs) == 1:
        axes = [axes]
    for ax, (v, s, scans, _) in zip(axes, runs):
        ok = [r for r in scans if r["end_to_end_s"] and int(r["attempts"]) <= 1]
        retried = [r for r in scans if r["end_to_end_s"] and int(r["attempts"]) > 1]
        ax.scatter([float(r["submit_s"]) for r in ok], [float(r["end_to_end_s"]) for r in ok],
                   s=14, color=BLUE, edgecolors="white", linewidths=0.6)
        ax.scatter([float(r["submit_s"]) for r in retried], [float(r["end_to_end_s"]) for r in retried],
                   s=40, color=ORANGE, edgecolors="white", linewidths=1, marker="D")
        ax.set_title(f"timeout {v}s", fontsize=10)
        ax.set_xlabel("submitted at (s)")
        ax.set_yscale("log")
    axes[0].set_ylabel("submit to verdict (s, log)")
    fig.suptitle("Scans held by a killed worker wait out the visibility timeout",
                 x=0.01, ha="left", fontsize=11, fontweight="bold", color=INK)
    from matplotlib.lines import Line2D
    fig.legend(handles=[
        Line2D([], [], marker="o", linestyle="", color=BLUE, label="processed once"),
        Line2D([], [], marker="D", linestyle="", color=ORANGE, label="processed more than once"),
    ], loc="upper right", frameon=False, fontsize=9, ncol=2)
    fig.tight_layout(rect=(0, 0, 1, 0.86))
    fig.savefig(CHARTS / "exp2_recovery.png")
    plt.close(fig)

    vts = [str(r[0]) for r in runs]
    recovery = [max((float(x["end_to_end_s"]) for x in r[2] if x["end_to_end_s"] and int(x["attempts"]) > 1), default=0)
                for r in runs]
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(9.6, 3.2))
    bars = a1.bar(vts, recovery, color=BLUE, width=0.6)
    a1.bar_label(bars, labels=[f"{x:.0f}s" for x in recovery], fontsize=9, color=INK, padding=2)
    a1.set_title("Slowest PR (a scan held by a killed worker)", fontsize=10, pad=14)
    a1.set_ylim(0, max(recovery) * 1.15)
    a1.set_xlabel("visibility timeout (s)")
    a1.set_ylabel("submit to verdict (s)")
    dupes = [r[1]["duplicate_completions"] for r in runs]
    bars = a2.bar(vts, dupes, color=ORANGE, width=0.6)
    a2.bar_label(bars, labels=[str(x) for x in dupes], fontsize=9, color=INK, padding=2)
    a2.set_title("Duplicate verdicts (a PR told twice)", fontsize=10, pad=14)
    a2.set_ylim(0, max(max(dupes), 1) * 1.2)
    a2.set_xlabel("visibility timeout (s)")
    a2.set_ylabel("scans")
    for a in (a1, a2):
        a.grid(axis="x", visible=False)
    fig.suptitle("Short timeouts recover fast but re-run work",
                 x=0.01, ha="left", fontsize=11, fontweight="bold", color=INK)
    fig.tight_layout(rect=(0, 0, 1, 0.9))
    fig.savefig(CHARTS / "exp2_tradeoff.png")
    plt.close(fig)

    with open(CHARTS / "exp2_table.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["visibility_s", "killed", "completed", "lost", "retried_scans", "duplicate_completions", "slowest_recovery_s", "p50_s"])
        for (v, s, scans, _), rec in zip(runs, recovery):
            w.writerow([v, s["killed"], s["completed"], s["lost"], s["retried_scans"], s["duplicate_completions"], round(rec, 1), s["p50_s"]])


EXP3 = (("exp3-16x025", "16 × 0.25 vCPU"), ("exp3-8x05", "8 × 0.5 vCPU"), ("exp3-4x1", "4 × 1 vCPU"))


def exp3():
    rows = []
    for name, label in EXP3:
        run = latest(name)
        if run:
            rows.append((label, *load(run)))
    if not rows:
        return
    labels = [r[0] for r in rows]
    s = [r[1] for r in rows]

    fig, (a1, a2, a3) = plt.subplots(1, 3, figsize=(9.6, 3.4))
    svc = [x["service_p50_s"] for x in s]
    cpus = [x["cpu"] / 1024 for x in s]
    ideal = [svc[0] * cpus[0] / c for c in cpus]
    bars = a1.bar(labels, svc, color=BLUE, width=0.6)
    a1.bar_label(bars, labels=[f"{v:.2f}s" for v in svc], fontsize=9, color=INK, padding=2)
    a1.scatter(labels, ideal, marker="_", s=900, linewidths=2, color=INK2, zorder=3,
               label="if it fell in step with CPU")
    a1.set_title("One scan on one worker (median)", fontsize=10, pad=14)
    a1.set_ylabel("seconds")
    a1.legend(frameon=False, fontsize=8, loc="upper right")
    a1.set_ylim(0, max(svc) * 1.3)
    for ax, key, color, title in ((a2, "makespan_s", BLUE, "Time to clear 200 PRs"),
                                  (a3, "p95_s", ORANGE, "p95 PR wait, submit to verdict")):
        vals = [x[key] for x in s]
        bars = ax.bar(labels, vals, color=color, width=0.6)
        ax.bar_label(bars, labels=[f"{v:.0f}s" for v in vals], fontsize=9, color=INK, padding=2)
        ax.set_title(title, fontsize=10, pad=14)
        ax.set_ylim(0, max(vals) * 1.2)
    for ax in (a1, a2, a3):
        ax.grid(axis="x", visible=False)
        ax.tick_params(axis="x", labelsize=8)
    fig.suptitle("Same 4 vCPU in total, split into fewer, bigger workers",
                 x=0.01, ha="left", fontsize=11, fontweight="bold", color=INK)
    fig.tight_layout(rect=(0, 0, 1, 0.9))
    fig.savefig(CHARTS / "exp3_speed.png")
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(6.4, 3.6))
    busy = [x["busy_cost_per_1000_scans_usd"] for x in s]
    billed = [x["cost_per_1000_scans_usd"] for x in s]
    xs = range(len(labels))
    w = 0.38
    b1 = ax.bar([i - w / 2 for i in xs], busy, w, color=BLUE, label="pool kept only for the burst")
    b2 = ax.bar([i + w / 2 for i in xs], billed, w, color=GRAY, label="as billed, incl. start-up and shutdown")
    ax.bar_label(b1, labels=[f"${v:.4f}" for v in busy], fontsize=8, color=INK, padding=2)
    ax.bar_label(b2, labels=[f"${v:.4f}" for v in billed], fontsize=8, color=INK, padding=2)
    ax.set_xticks(list(xs), labels)
    ax.set_ylabel("USD per 1,000 scans")
    ax.set_title("Fargate cost per 1,000 scans (each pool costs the same per hour)")
    ax.legend(frameon=False, fontsize=9, loc="upper left")
    ax.set_ylim(0, max(billed) * 1.3)
    ax.grid(axis="x", visible=False)
    fig.savefig(CHARTS / "exp3_cost.png")
    plt.close(fig)

    with open(CHARTS / "exp3_table.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["config", "workers", "cpu", "memory", "total_vcpu", "service_p50_s", "makespan_s",
                    "throughput_per_min", "p50_s", "p95_s", "lost", "cold_start_s", "worker_seconds",
                    "billed_worker_seconds", "cost_usd", "cost_per_1000_scans_usd", "busy_cost_per_1000_scans_usd"])
        for (label, x, _, _) in rows:
            w.writerow([label, x["workers"], x["cpu"], x["memory"], x["workers"] * x["cpu"] / 1024,
                        x["service_p50_s"], x["makespan_s"], x["throughput_per_min"], x["p50_s"], x["p95_s"],
                        x["lost"], x["cold_start_s"], x["worker_seconds"], x["billed_worker_seconds"],
                        x["cost_usd"], x["cost_per_1000_scans_usd"], x["busy_cost_per_1000_scans_usd"]])


EXP4 = (("exp4-gap0", "0 s"), ("exp4-gap5", "5 s"), ("exp4-gap60", "60 s"), ("exp4-gap0-fixed", "0 s, with fix"))


def exp4():
    rows = []
    for name, label in EXP4:
        run = latest(name)
        if run:
            rows.append((name, label, *load(run)))
    if not rows:
        return
    labels = [r[1] for r in rows]
    s = [r[2] for r in rows]

    fig, (a1, a2) = plt.subplots(1, 2, figsize=(9.6, 3.4))
    dup = [x["duplicate_copies"] for x in s]
    parts = (("cached", AQUA, "cached (already finished)"),
             ("in_progress", YELLOW, "skipped (scan already running)"),
             ("extra_queued", ORANGE, "scanned again"))
    bottom = [0.0] * len(s)
    for key, color, name in parts:
        share = [100 * x[key] / d if d else 0 for x, d in zip(s, dup)]
        if not any(share):
            continue
        bars = a1.bar(labels, share, 0.6, bottom=bottom, color=color, label=name)
        a1.bar_label(bars, labels=[f"{v:.0f}%" if v >= 6 else "" for v in share],
                     label_type="center", fontsize=9, color="white")
        bottom = [b + v for b, v in zip(bottom, share)]
    a1.set_title("What happened to the repeat pushes", fontsize=10, pad=14)
    a1.set_ylabel("% of repeat pushes")
    a1.set_xlabel("gap between pushes of the same commit")
    a1.set_ylim(0, 100)
    fig.legend(*a1.get_legend_handles_labels(), loc="lower center", frameon=False, fontsize=8, ncol=3)
    extra = [x["extra_scans"] for x in s]
    bars = a2.bar(labels, extra, 0.6, color=ORANGE)
    a2.bar_label(bars, labels=[str(v) for v in extra], fontsize=9, color=INK, padding=2)
    a2.set_title(f"Extra scans run ({s[0]['scans']} commits × {s[0]['repeat']} pushes)", fontsize=10, pad=14)
    a2.set_ylabel("scans beyond one per commit")
    a2.set_xlabel("gap between pushes of the same commit")
    a2.set_ylim(0, max(max(extra), 1) * 1.2)
    for ax in (a1, a2):
        ax.grid(axis="x", visible=False)
        ax.tick_params(axis="x", labelsize=8)
    fig.suptitle("The commit cache only helps once the first scan has finished",
                 x=0.01, ha="left", fontsize=11, fontweight="bold", color=INK)
    fig.tight_layout(rect=(0, 0.07, 1, 0.9))
    fig.savefig(CHARTS / "exp4_cache.png")
    plt.close(fig)

    with open(CHARTS / "exp4_table.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["run", "gap_s", "commits", "pushes_per_commit", "submissions", "repeat_pushes", "cached",
                    "skipped_in_progress", "scanned_again", "cache_hit_pct", "repeats_avoided_pct", "scans_logged", "extra_scans",
                    "verdicts_logged", "extra_verdicts", "db_attempts", "db_completions", "lost"])
        for name, _, x, _, _ in rows:
            w.writerow([name, x["repeat_gap_s"], x["scans"], x["repeat"], x["submissions"], x["duplicate_copies"],
                        x["cached"], x["in_progress"], x["extra_queued"],
                        round(100 * x["cached"] / x["duplicate_copies"], 1),
                        round(100 * (x["cached"] + x["in_progress"]) / x["duplicate_copies"], 1),
                        x["scans_logged"], x["extra_scans"],
                        x["verdicts_logged"], x["extra_verdicts"], x["db_attempts"], x["db_completions"], x["lost"]])


def exp5():
    setups = (("exp1-w{}", "warm (Exp 1)", GRAY), ("exp5-warm-w{}", "warm (rerun)", BLUE),
              ("exp5-cold-w{}", "cold start", ORANGE))
    found = {}
    for w in (5, 10):
        for pattern, label, _ in setups:
            run = latest(pattern.format(w))
            if run:
                found[(w, label)] = load(run)[0]
    if not any(label == "cold start" for _, label in found):
        return
    ws = (5, 10)
    present = [(label, color) for _, label, color in setups if any((w, label) in found for w in ws)]
    fig, axes = plt.subplots(1, 2, figsize=(9.6, 3.4), sharey=True)
    width = 0.8 / len(present)
    for ax, key, title in zip(axes, ("p50_s", "p95_s"), ("Median PR wait", "p95 PR wait")):
        for j, (label, color) in enumerate(present):
            xs = [i + (j - (len(present) - 1) / 2) * width for i in range(len(ws))]
            vals = [found.get((w, label), {}).get(key, 0) for w in ws]
            bars = ax.bar(xs, vals, width * 0.95, color=color, label=label)
            ax.bar_label(bars, labels=[f"{v:.0f}s" if v else "" for v in vals], fontsize=8, color=INK, padding=2)
        ax.set_xticks(range(len(ws)), [f"{w} workers" for w in ws])
        ax.set_title(title + ", submit to verdict (200-PR burst)", fontsize=10, pad=14)
        ax.grid(axis="x", visible=False)
    axes[0].set_ylabel("seconds")
    axes[0].legend(frameon=False, fontsize=8, loc="upper right")
    top = max(v.get("p95_s", 0) for v in found.values())
    axes[0].set_ylim(0, top * 1.2)
    fig.suptitle("Starting workers only when PRs arrive adds their start-up time to every wait",
                 x=0.01, ha="left", fontsize=11, fontweight="bold", color=INK)
    fig.tight_layout(rect=(0, 0, 1, 0.9))
    fig.savefig(CHARTS / "exp5_cold.png")
    plt.close(fig)

    with open(CHARTS / "exp5_table.csv", "w", newline="") as f:
        out = csv.writer(f)
        out.writerow(["workers", "setup", "p50_s", "p95_s", "makespan_s", "worker_startup_s", "lost"])
        for w in ws:
            for _, label, _ in setups:
                x = found.get((w, label))
                if x:
                    out.writerow([w, label, x["p50_s"], x["p95_s"], x["makespan_s"], x["cold_start_s"], x["lost"]])


if __name__ == "__main__":
    CHARTS.mkdir(exist_ok=True)
    which = sys.argv[1:] or ["exp1", "exp2", "exp3", "exp4", "exp5"]
    for name, fn in (("exp1", exp1), ("exp2", exp2), ("exp3", exp3), ("exp4", exp4), ("exp5", exp5)):
        if name in which:
            fn()
    print("charts in", CHARTS)
