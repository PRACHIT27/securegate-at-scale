import argparse
import csv
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

REGION = "us-east-1"
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
RESULTS = HERE / "results"

SAST_LOG_GROUP = "/ecs/securegateway/sast-worker"
SEVERITY_LOG_GROUP = "/aws/lambda/securegateway-severity-check"

# Fargate on-demand prices, Linux/X86, us-east-1. Billed per second with a
# 1-minute minimum, from the start of the image pull until the task stops.
FARGATE_PRICES = {
    "vcpu_hour_usd": 0.04048,
    "gb_hour_usd": 0.004445,
    "source": "https://aws.amazon.com/fargate/pricing/ (Linux/X86, us-east-1, checked 2026-12-14)",
}


def aws(*args, parse=True):
    out = subprocess.run(
        ["aws", "--region", REGION, "--output", "json", *args],
        capture_output=True, text=True,
    )
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip())
    return json.loads(out.stdout) if parse and out.stdout.strip() else out.stdout


def tf_outputs():
    out = subprocess.run(
        ["terraform", f"-chdir={ROOT / 'terraform'}", "output", "-json"],
        capture_output=True, text=True, check=True,
    )
    return {k: v["value"] for k, v in json.loads(out.stdout).items()}


def build_repo_zip(path):
    sources = [
        ROOT / "lambdas/results/index.mjs",
        ROOT / "lambdas/severity-check/index.mjs",
        ROOT / "lambdas/trigger/index.mjs",
    ]
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for i in range(1, 601):
            z.write(sources[i % 3], f"src/mod{i % 30}/f{i}.js")
        z.write(ROOT / "containers/sast-worker/test-vulnerable.js", "src/legacy.js")


def upload_sources(run_id, n, bucket):
    tmp = Path(tempfile.mkdtemp(prefix="sg-"))
    try:
        base = tmp / "base.zip"
        build_repo_zip(base)
        out = tmp / "out"
        out.mkdir()
        shas = [f"{run_id}-{i:04d}" for i in range(n)]
        for sha in shas:
            shutil.copyfile(base, out / f"{sha}.zip")
        aws("s3", "cp", str(out), f"s3://{bucket}/source/", "--recursive", "--quiet", parse=False)
        return shas
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def start_workers(cfg, count, visibility, max_wait, cpu=None, memory=None):
    overrides: dict = {"containerOverrides": [{
        "name": "sast-worker",
        "environment": [
            {"name": "VISIBILITY_TIMEOUT", "value": str(visibility)},
            {"name": "MAX_WAIT_SECONDS", "value": str(max_wait)},
        ]}]}
    if cpu:
        # task-level size; without it the task definition's 256 / 512 is used
        overrides["cpu"], overrides["memory"] = str(cpu), str(memory)
    arns = []
    left = count
    while left > 0:
        batch = min(10, left)
        res = aws(
            "ecs", "run-task",
            "--cluster", cfg["ecs_cluster_name"],
            "--launch-type", "FARGATE",
            "--task-definition", "securegateway-sast-worker",
            "--count", str(batch),
            "--network-configuration", json.dumps({"awsvpcConfiguration": {
                "subnets": [cfg["private_subnet_id"]],
                "securityGroups": [cfg["fargate_security_group_id"]],
                "assignPublicIp": "DISABLED"}}),
            "--overrides", json.dumps(overrides),
        )
        if res.get("failures"):
            raise RuntimeError(res["failures"])
        arns += [t["taskArn"] for t in res["tasks"]]
        left -= batch
    return arns


def task_states(cluster, arns):
    states = {}
    for i in range(0, len(arns), 100):
        res = aws("ecs", "describe-tasks", "--cluster", cluster, "--tasks", *arns[i:i + 100])
        for t in res["tasks"]:
            states[t["taskArn"]] = t
    return states


def wait_running(cluster, arns, timeout=300):
    t0 = time.time()
    while time.time() - t0 < timeout:
        states = task_states(cluster, arns)
        running = [a for a, t in states.items() if t["lastStatus"] == "RUNNING"]
        if len(running) == len(arns):
            return time.time() - t0
        time.sleep(3)
    raise TimeoutError("workers did not reach RUNNING")


def stop_tasks(cluster, arns, reason):
    for a in arns:
        try:
            aws("ecs", "stop-task", "--cluster", cluster, "--task", a, "--reason", reason)
        except RuntimeError as e:
            print("stop failed:", e, file=sys.stderr)


def wait_stopped(cluster, arns, timeout=180):
    t0 = time.time()
    while True:
        states = task_states(cluster, arns)
        if all(t.get("stoppedAt") for t in states.values()) or time.time() - t0 > timeout:
            return states
        time.sleep(5)


def epoch(ts):
    return datetime.fromisoformat(ts).timestamp() if ts else None


def task_usage(states, makespan):
    """Worker-seconds and estimated Fargate cost of the run's tasks."""
    run_s = billed_s = vcpu_s = gb_s = pool_rate = 0.0
    sizes = set()
    for t in states.values():
        start, stop = epoch(t.get("startedAt")), epoch(t.get("stoppedAt"))
        if not (start and stop):
            continue
        pull = epoch(t.get("pullStartedAt")) or start
        vcpu, gb = int(t["cpu"]) / 1024, int(t["memory"]) / 1024
        sizes.add((int(t["cpu"]), int(t["memory"])))
        billed = max(60, math.ceil(stop - pull))
        run_s += stop - start
        billed_s += billed
        vcpu_s += billed * vcpu
        gb_s += billed * gb
        pool_rate += vcpu * FARGATE_PRICES["vcpu_hour_usd"] + gb * FARGATE_PRICES["gb_hour_usd"]
    cost = vcpu_s / 3600 * FARGATE_PRICES["vcpu_hour_usd"] + gb_s / 3600 * FARGATE_PRICES["gb_hour_usd"]
    cpu, memory = sizes.pop() if len(sizes) == 1 else (None, None)
    return {
        "cpu": cpu, "memory": memory,
        "worker_seconds": round(run_s, 1),
        "billed_worker_seconds": round(billed_s, 1),
        "cost_usd": round(cost, 5),
        # the same pool kept only for the burst (first submit to last verdict), without start-up and shutdown
        "busy_cost_usd": round(pool_rate * makespan / 3600, 5) if makespan else None,
    }


def submit(api_url, api_key, sha, start_at=None):
    if start_at:
        time.sleep(max(0, start_at - time.time()))
    body = json.dumps({"commitSha": sha, "repo": "loadtest/repo", "prNumber": 1}).encode()
    req = urllib.request.Request(f"{api_url}/scan", data=body, method="POST", headers={
        "x-api-key": api_key, "Content-Type": "application/json"})
    t = time.time()
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                try:
                    api_status = json.loads(r.read()).get("status", "")
                except ValueError:
                    api_status = ""
                return sha, t, r.status, api_status
        except Exception as e:
            err = e
            time.sleep(1 + attempt)
    return sha, t, f"error: {err}", ""


def queue_depth(url):
    a = aws("sqs", "get-queue-attributes", "--queue-url", url, "--attribute-names",
            "ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible")["Attributes"]
    return int(a["ApproximateNumberOfMessages"]) + int(a["ApproximateNumberOfMessagesNotVisible"])


def log_counts(group, phrase, run_id, since_ms):
    """Per-commit count of log lines containing `phrase` for this run."""
    res = aws("logs", "filter-log-events", "--log-group-name", group, "--start-time", str(since_ms),
              "--filter-pattern", f'"{phrase}" "{run_id}"')
    found = Counter()
    for e in res.get("events", []):
        m = re.search(rf"scanId: ({re.escape(run_id)}-\d{{4}})", e["message"])
        if m:
            found[m.group(1)] += 1
    return found


def scan_and_verdict_logs(run_id, since_ms, expected_scans):
    """Scans started (worker log) and verdicts written (severity Lambda log) per commit.
    Unlike sastAttempts/completions on the scan record, these survive the trigger
    overwriting the record when a duplicate push arrives mid-scan."""
    prev = None
    for _ in range(12):
        scans = log_counts(SAST_LOG_GROUP, "Processing SAST scan", run_id, since_ms)
        verdicts = log_counts(SEVERITY_LOG_GROUP, "HIGH:", run_id, since_ms)
        totals = (sum(scans.values()), sum(verdicts.values()))
        if totals == prev and totals[0] >= expected_scans:
            break
        prev = totals
        time.sleep(10)
    return scans, verdicts


def scan_items(table, prefix):
    items, start = [], None
    while True:
        args = ["dynamodb", "scan", "--table-name", table,
                "--filter-expression", "begins_with(scanId, :p)",
                "--expression-attribute-values", json.dumps({":p": {"S": prefix}})]
        if start:
            args += ["--exclusive-start-key", json.dumps(start)]
        res = aws(*args)
        items += res.get("Items", [])
        start = res.get("LastEvaluatedKey")
        if not start:
            return items


def num(item, key):
    v = item.get(key, {})
    return float(v["N"]) if "N" in v else None


class QueueSampler(threading.Thread):
    def __init__(self, queue_url, t0, path):
        super().__init__(daemon=True)
        self.queue_url, self.t0, self.path = queue_url, t0, path
        self.stop_flag = threading.Event()

    def run(self):
        with open(self.path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["t_s", "visible", "in_flight"])
            while not self.stop_flag.is_set():
                try:
                    a = aws("sqs", "get-queue-attributes", "--queue-url", self.queue_url,
                            "--attribute-names", "ApproximateNumberOfMessages",
                            "ApproximateNumberOfMessagesNotVisible")["Attributes"]
                    w.writerow([round(time.time() - self.t0, 1),
                                a["ApproximateNumberOfMessages"],
                                a["ApproximateNumberOfMessagesNotVisible"]])
                    f.flush()
                except RuntimeError:
                    pass
                self.stop_flag.wait(2)


def purge_queue(url):
    try:
        aws("sqs", "purge-queue", "--queue-url", url, parse=False)
        time.sleep(5)
    except RuntimeError as e:
        print("purge skipped:", e, file=sys.stderr)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--name", required=True)
    p.add_argument("--scans", type=int, default=200, help="unique commits")
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--visibility", type=int, default=600)
    p.add_argument("--kill", type=int, default=0)
    p.add_argument("--kill-after", type=float, default=30)
    p.add_argument("--timeout", type=int, default=1800)
    p.add_argument("--submit-threads", type=int, default=20)
    p.add_argument("--cpu", type=int, help="CPU units per worker (256, 512, 1024); default: task definition")
    p.add_argument("--memory", type=int, help="memory MB per worker (512, 1024, 2048); goes with --cpu")
    p.add_argument("--repeat", type=int, default=1, help="submit each commit this many times")
    p.add_argument("--repeat-gap", type=float, default=0, help="seconds between copies of a commit; 0 = all at once")
    p.add_argument("--cold", action="store_true", help="send the burst first and start the workers right after")
    a = p.parse_args()
    if (a.cpu is None) != (a.memory is None):
        p.error("--cpu and --memory go together")

    cfg = tf_outputs()
    api_key = aws("apigateway", "get-api-key", "--api-key", cfg["api_key_id"], "--include-value")["value"]
    run_id = f"{a.name}-{datetime.now().strftime('%m%d%H%M%S')}"
    out_dir = RESULTS / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    cluster = cfg["ecs_cluster_name"]
    size = f", {a.cpu} CPU / {a.memory} MB" if a.cpu else ""

    leftover = aws("ecs", "list-tasks", "--cluster", cluster)["taskArns"]
    if leftover:
        print(f"[{run_id}] stopping {len(leftover)} leftover tasks")
        stop_tasks(cluster, leftover, "experiment: clean start")
        time.sleep(10)
    purge_queue(cfg["sast_queue_url"])
    print(f"[{run_id}] uploading {a.scans} source zips")
    shas = upload_sources(run_id, a.scans, cfg["s3_reports_bucket"])

    def launch():
        print(f"[{run_id}] starting {a.workers} workers (visibility {a.visibility}s{size})")
        arns = start_workers(cfg, a.workers, a.visibility, a.timeout + 600, a.cpu, a.memory)
        return arns, wait_running(cluster, arns)

    if not a.cold:
        arns, cold_start = launch()
        print(f"[{run_id}] workers running after {cold_start:.1f}s")

    t0 = time.time()
    sampler = QueueSampler(cfg["sast_queue_url"], t0, out_dir / "queue.csv")
    sampler.start()

    # One POST per (commit, copy). Copy k is due k * repeat_gap seconds into the burst. With a
    # gap of 0 the copies of each commit sit next to each other, so they go out together.
    plan = sorted(((sha, k) for sha in shas for k in range(a.repeat)), key=lambda e: e[1] * a.repeat_gap)
    def send(entry):
        sha, k = entry
        return (k, *submit(cfg["api_gateway_url"], api_key, sha, t0 + k * a.repeat_gap))
    with ThreadPoolExecutor(a.submit_threads) as ex:
        submits = list(ex.map(send, plan))  # (copy, sha, sent_at, http_status, api_status)
    submit_done = time.time() - t0
    bad = [s for s in submits if s[3] != 200]
    print(f"[{run_id}] submitted {len(submits)} in {submit_done:.1f}s, {len(bad)} submit errors")

    if a.cold:
        started_at = time.time() - t0
        arns, cold_start = launch()
        print(f"[{run_id}] workers running after {cold_start:.1f}s (t={time.time() - t0:.1f}s)")

    killed = []
    if a.kill:
        wait = a.kill_after - (time.time() - t0)
        if wait > 0:
            time.sleep(wait)
        killed = arns[:a.kill]
        kill_t = time.time() - t0
        print(f"[{run_id}] killing {len(killed)} workers at t={kill_t:.1f}s")
        stop_tasks(cluster, killed, "experiment: simulated crash")

    queued_total = sum(1 for s in submits if s[4] == "queued")
    done = {}
    settled = 0
    while time.time() - t0 < a.timeout:
        items = scan_items(cfg["dynamodb_scans_table"], run_id)
        done = {i["scanId"]["S"]: i for i in items if "completedAt" in i}
        print(f"[{run_id}] t={time.time() - t0:6.0f}s  complete {len(done)}/{a.scans}", flush=True)
        if len(done) >= a.scans:
            if a.repeat == 1:
                break
            # duplicate copies can still be queued or mid-scan after every commit has a verdict
            try:
                busy = queue_depth(cfg["sast_queue_url"]) > 0
            except RuntimeError:
                busy = True
            busy = busy or any(i.get("status", {}).get("S") != "complete" for i in done.values())
            settled = 0 if busy else settled + 1
            if settled >= 2:
                break
        time.sleep(10)
    time.sleep(15)
    sampler.stop_flag.set()

    scans_log = verdicts_log = None
    if a.repeat > 1:
        print(f"[{run_id}] counting scans and verdicts in CloudWatch logs")
        scans_log, verdicts_log = scan_and_verdict_logs(run_id, int((t0 - 60) * 1000), queued_total)

    items = {i["scanId"]["S"]: i for i in scan_items(cfg["dynamodb_scans_table"], run_id)}
    submit_at, answers = {}, {sha: Counter() for sha in shas}
    for _, sha, t, _, api_status in submits:
        submit_at[sha] = min(t, submit_at.get(sha, t))
        answers[sha][api_status or "error"] += 1
    rows = []
    for sha in shas:
        it = items.get(sha, {})
        sub = submit_at[sha]
        started = num(it, "sastStartedAt")
        sast_done = num(it, "sastDoneAt")
        completed = num(it, "completedAt")
        rows.append({
            "scan_id": sha,
            "submit_s": round(sub - t0, 3),
            "start_s": round(started / 1000 - t0, 3) if started else "",
            "sast_done_s": round(sast_done / 1000 - t0, 3) if sast_done else "",
            "complete_s": round(completed / 1000 - t0, 3) if completed else "",
            "wait_s": round(started / 1000 - sub, 3) if started else "",
            "end_to_end_s": round(completed / 1000 - sub, 3) if completed else "",
            "attempts": int(num(it, "sastAttempts") or 0),
            "completions": int(num(it, "completions") or 0),
            "workers_seen": len(it.get("workers", {}).get("SS", [])),
            "status": it.get("status", {}).get("S", "missing"),
            "queued": answers[sha]["queued"],
            "cached": answers[sha]["cached"],
            "in_progress": answers[sha]["in_progress"],
        })
        if scans_log is not None:
            rows[-1].update(scans_logged=scans_log[sha], verdicts_logged=verdicts_log[sha])
    with open(out_dir / "scans.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    with open(out_dir / "submits.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["scan_id", "copy", "planned_s", "submit_s", "http_status", "api_status"])
        for k, sha, t, http, api_status in sorted(submits, key=lambda s: s[2]):
            w.writerow([sha, k, round(k * a.repeat_gap, 3), round(t - t0, 3), http, api_status])

    def pct(vals, q):
        return round(vals[min(len(vals) - 1, int(q * len(vals)))], 2) if vals else None
    e2e = sorted(r["end_to_end_s"] for r in rows if r["end_to_end_s"] != "")
    service = sorted(r["sast_done_s"] - r["start_s"] for r in rows
                     if r["start_s"] != "" and r["sast_done_s"] != "" and r["sast_done_s"] > r["start_s"])
    makespan = max((r["complete_s"] for r in rows if r["complete_s"] != ""), default=None)
    summary = {
        "run_id": run_id, "scans": a.scans, "workers": a.workers,
        "visibility_s": a.visibility, "killed": len(killed), "kill_after_s": a.kill_after if a.kill else None,
        "cold_start_s": round(cold_start, 1), "submit_s": round(submit_done, 1),
        "submit_errors": len(bad), "completed": len(e2e), "lost": a.scans - len(e2e),
        "makespan_s": makespan, "throughput_per_min": round(len(e2e) / makespan * 60, 1) if makespan else None,
        "p50_s": pct(e2e, 0.5), "p95_s": pct(e2e, 0.95), "p99_s": pct(e2e, 0.99),
        "retried_scans": sum(1 for r in rows if r["attempts"] > 1),
        "duplicate_completions": sum(r["completions"] - 1 for r in rows if r["completions"] > 1),
        "cold": a.cold, "repeat": a.repeat, "repeat_gap_s": a.repeat_gap,
        # time one worker spends on one scan, from sastStartedAt to sastDoneAt
        "service_p50_s": pct(service, 0.5), "service_p95_s": pct(service, 0.95),
    }
    if a.cold:
        summary["workers_started_at_s"] = round(started_at, 1)
    if scans_log is not None:
        answered = Counter(s[4] or "error" for s in submits)
        scans_total, verdicts_total = sum(scans_log.values()), sum(verdicts_log.values())
        summary.update({
            "submissions": len(submits), "duplicate_copies": a.scans * (a.repeat - 1),
            "queued": answered["queued"], "cached": answered["cached"], "in_progress": answered["in_progress"],
            "extra_queued": answered["queued"] - a.scans,
            "scans_logged": scans_total, "extra_scans": scans_total - a.scans,
            "verdicts_logged": verdicts_total, "extra_verdicts": verdicts_total - a.scans,
            # the same counts as the scan record keeps them; lower when a duplicate push resets the record
            "db_attempts": sum(r["attempts"] for r in rows),
            "db_completions": sum(r["completions"] for r in rows),
        })

    stop_tasks(cluster, [x for x in arns if x not in killed], "experiment finished")
    usage = task_usage(wait_stopped(cluster, arns), makespan)
    n = len(e2e)
    summary.update(usage)
    summary["cost_per_1000_scans_usd"] = round(usage["cost_usd"] / n * 1000, 4) if n else None
    summary["busy_cost_per_1000_scans_usd"] = (
        round(usage["busy_cost_usd"] / n * 1000, 4) if n and usage["busy_cost_usd"] else None)
    summary["prices"] = FARGATE_PRICES
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
