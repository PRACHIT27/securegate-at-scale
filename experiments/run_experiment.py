import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

REGION = "us-east-1"
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
RESULTS = HERE / "results"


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


def start_workers(cfg, count, visibility, max_wait):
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
            "--overrides", json.dumps({"containerOverrides": [{
                "name": "sast-worker",
                "environment": [
                    {"name": "VISIBILITY_TIMEOUT", "value": str(visibility)},
                    {"name": "MAX_WAIT_SECONDS", "value": str(max_wait)},
                ]}]}),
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


def submit(api_url, api_key, sha):
    body = json.dumps({"commitSha": sha, "repo": "loadtest/repo", "prNumber": 1}).encode()
    req = urllib.request.Request(f"{api_url}/scan", data=body, method="POST", headers={
        "x-api-key": api_key, "Content-Type": "application/json"})
    t = time.time()
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return sha, t, r.status
        except Exception as e:
            err = e
            time.sleep(1 + attempt)
    return sha, t, f"error: {err}"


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
    p.add_argument("--scans", type=int, default=200)
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--visibility", type=int, default=600)
    p.add_argument("--kill", type=int, default=0)
    p.add_argument("--kill-after", type=float, default=30)
    p.add_argument("--timeout", type=int, default=1800)
    p.add_argument("--submit-threads", type=int, default=20)
    a = p.parse_args()

    cfg = tf_outputs()
    api_key = aws("apigateway", "get-api-key", "--api-key", cfg["api_key_id"], "--include-value")["value"]
    run_id = f"{a.name}-{datetime.now().strftime('%m%d%H%M%S')}"
    out_dir = RESULTS / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    cluster = cfg["ecs_cluster_name"]

    leftover = aws("ecs", "list-tasks", "--cluster", cluster)["taskArns"]
    if leftover:
        print(f"[{run_id}] stopping {len(leftover)} leftover tasks")
        stop_tasks(cluster, leftover, "experiment: clean start")
        time.sleep(10)
    purge_queue(cfg["sast_queue_url"])
    print(f"[{run_id}] uploading {a.scans} source zips")
    shas = upload_sources(run_id, a.scans, cfg["s3_reports_bucket"])

    print(f"[{run_id}] starting {a.workers} workers (visibility {a.visibility}s)")
    arns = start_workers(cfg, a.workers, a.visibility, a.timeout + 600)
    cold_start = wait_running(cluster, arns)
    print(f"[{run_id}] workers running after {cold_start:.1f}s")

    t0 = time.time()
    sampler = QueueSampler(cfg["sast_queue_url"], t0, out_dir / "queue.csv")
    sampler.start()

    with ThreadPoolExecutor(a.submit_threads) as ex:
        submits = list(ex.map(lambda s: submit(cfg["api_gateway_url"], api_key, s), shas))
    submit_done = time.time() - t0
    bad = [s for s in submits if s[2] != 200]
    print(f"[{run_id}] submitted in {submit_done:.1f}s, {len(bad)} submit errors")

    killed = []
    if a.kill:
        wait = a.kill_after - (time.time() - t0)
        if wait > 0:
            time.sleep(wait)
        killed = arns[:a.kill]
        kill_t = time.time() - t0
        print(f"[{run_id}] killing {len(killed)} workers at t={kill_t:.1f}s")
        stop_tasks(cluster, killed, "experiment: simulated crash")

    done = {}
    while time.time() - t0 < a.timeout:
        items = scan_items(cfg["dynamodb_scans_table"], run_id)
        done = {i["scanId"]["S"]: i for i in items if "completedAt" in i}
        print(f"[{run_id}] t={time.time() - t0:6.0f}s  complete {len(done)}/{a.scans}", flush=True)
        if len(done) >= a.scans:
            break
        time.sleep(10)
    time.sleep(15)
    sampler.stop_flag.set()

    items = {i["scanId"]["S"]: i for i in scan_items(cfg["dynamodb_scans_table"], run_id)}
    submit_at = {s[0]: s[1] for s in submits}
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
        })
    with open(out_dir / "scans.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    e2e = sorted(r["end_to_end_s"] for r in rows if r["end_to_end_s"] != "")
    def pct(q):
        return round(e2e[min(len(e2e) - 1, int(q * len(e2e)))], 2) if e2e else None
    makespan = max((r["complete_s"] for r in rows if r["complete_s"] != ""), default=None)
    summary = {
        "run_id": run_id, "scans": a.scans, "workers": a.workers,
        "visibility_s": a.visibility, "killed": len(killed), "kill_after_s": a.kill_after if a.kill else None,
        "cold_start_s": round(cold_start, 1), "submit_s": round(submit_done, 1),
        "submit_errors": len(bad), "completed": len(e2e), "lost": a.scans - len(e2e),
        "makespan_s": makespan, "throughput_per_min": round(len(e2e) / makespan * 60, 1) if makespan else None,
        "p50_s": pct(0.5), "p95_s": pct(0.95), "p99_s": pct(0.99),
        "retried_scans": sum(1 for r in rows if r["attempts"] > 1),
        "duplicate_completions": sum(r["completions"] - 1 for r in rows if r["completions"] > 1),
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))

    stop_tasks(cluster, [x for x in arns if x not in killed], "experiment finished")


if __name__ == "__main__":
    main()
