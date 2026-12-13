import csv
import json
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
    runs = sorted(p for p in RESULTS.glob(f"{prefix}-*") if (p / "summary.json").exists())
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


if __name__ == "__main__":
    CHARTS.mkdir(exist_ok=True)
    which = sys.argv[1:] or ["exp1", "exp2"]
    if "exp1" in which:
        exp1()
    if "exp2" in which:
        exp2()
    print("charts in", CHARTS)
