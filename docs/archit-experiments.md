# Experiments 3, 4 and 5 (Archit)

Notes for the experiments report. Everything ran on 14 Dec 2026 in Archit's own Learner Lab (us-east-1), deployed from this repo's Terraform. As in Experiments 1 and 2, every PR is the same synthetic repo (600 files plus one deliberately vulnerable file), so every scan takes the SAST → fast-block path.

Per-scan time on a 0.25 vCPU worker was 2.26 s in this account and 2.29–2.37 s in Prachit's Experiment 1 runs, so numbers from the two accounts are comparable.

**New runner options** (`experiments/run_experiment.py`; existing flags unchanged):

| Flag | What it does |
|---|---|
| `--cpu`, `--memory` | Task-level Fargate size per worker, passed as `ecs run-task` overrides |
| `--repeat K`, `--repeat-gap S` | Submit each commit K times, S seconds apart (0 = all copies at once) |
| `--cold` | Send the burst first, then start the workers |

Every run's `summary.json` now also has per-scan service time (`service_p50_s`), worker-seconds and an estimated Fargate cost. Every run also writes `submits.csv`, one row per POST with the API's answer (`queued` / `cached`).

**Prices used** (Fargate on-demand, Linux/X86, us-east-1, from <https://aws.amazon.com/fargate/pricing/>, checked 14 Dec 2026): $0.04048 per vCPU-hour and $0.004445 per GB-hour. Billing is per second with a 1-minute minimum, from the start of the image pull until the task stops.

---

## Experiment 3: few big workers or many small ones?

**Purpose and trade-off.** For the same total CPU, is it better to run a few big workers or many small ones? Bigger workers finish each scan faster but cost more per hour each. Smaller workers are slower per scan but run more scans in parallel.

**Setup.** 200 PRs at once, 4 vCPU in total, split three ways:

| Run | Workers | CPU / memory per worker |
|---|---|---|
| `exp3-16x025` | 16 | 256 / 512 MB |
| `exp3-8x05` | 8 | 512 / 1024 MB |
| `exp3-4x1` | 4 | 1024 / 2048 MB |

All three pools cost the same per hour: 4 vCPU and 8 GB in total.

**Results** (`experiments/charts/exp3_table.csv`; charts `exp3_speed.png` and `exp3_cost.png`)

| | 16 × 0.25 vCPU | 8 × 0.5 vCPU | 4 × 1 vCPU |
|---|---|---|---|
| One scan on one worker, median (p95) | 2.26 s (2.87) | 1.27 s (1.72) | 0.68 s (0.80) |
| Per-scan speed-up vs. 0.25 vCPU | 1× | 1.78× (ideal 2×) | 3.32× (ideal 4×) |
| Time to clear 200 PRs | **32.0 s** | 36.1 s | 38.1 s |
| Throughput (scans/min) | **375** | 332 | 315 |
| PR wait p50 / p95 | **13.5 s / 23.9 s** | 15.4 s / 29.1 s | 16.6 s / 31.1 s |
| Lost | 0 | 0 | 0 |
| Worker-seconds (task start → stop) | 2,202 | 1,134 | 555 |
| Cost per 1,000 scans, burst only | **$0.0088** | $0.0099 | $0.0104 |
| Cost per 1,000 scans, as billed | $0.0400 | $0.0409 | $0.0404 |

"Burst only" is the pool's hourly price times the time from the first PR to the last verdict. "As billed" uses each task's actual billed time, including start-up (~25–30 s) and shutdown (~40 s).

**What it shows.** Per-scan time doesn't fall in proportion to CPU: four times the CPU made a scan 3.3× faster, not 4×, because the S3 download, unzip and DynamoDB/S3 writes don't speed up with CPU. So for the same total CPU, 16 small workers have about 20% more capacity than 4 big ones (7.1 vs. 5.9 scans/s). They cleared the burst 6 s sooner, with a 7 s lower p95 wait, and the burst cost 15% less per scan ($0.0088 vs. $0.0104 per 1,000). As billed, all three cost the same (~$0.040 per 1,000 scans), because start-up and shutdown are about 4/5 of each worker's billed time in a burst this short. Keeping a warm pool matters more than worker size (see Experiment 5).

**Limitations.**
- One run per size, and the gaps between sizes are a few seconds.
- The ~7 s it takes the 200 PRs to arrive through API Gateway and the trigger is included in every time to clear.
- The billed cost includes a ~40 s stop delay for every worker. The worker runs as PID 1 and doesn't handle SIGTERM, so ECS waits out its 30 s stop timeout and then kills it: every stopped worker exited with code 137, about 42 s after the stop request. In production this happens whenever ECS stops a worker (scale-in, deploys), and a scan in progress is killed rather than finished.
- Only the 0.25, 0.5 and 1 vCPU sizes were tried. Above 1 vCPU the single-threaded scanner, one job at a time, can't make much use of extra cores.

---

## Experiment 4: what happens when the same commit is pushed more than once?

**Purpose and trade-off.** CI re-runs, force-pushes and two workflows firing all submit the same commit more than once. The trigger Lambda caches by commit SHA: if a completed scan of that commit exists, it returns `cached`. That cache saves work, but it is check-then-act: it reads "no result yet", then writes and queues. So it only works once the first scan has finished. The trade-off is how much the cache saves against how often the race lets duplicates through.

**Setup.** 100 unique commits, each submitted 3 times (`--repeat 3`), 5 workers (0.25 vCPU), with 0, 5 or 60 s between copies of the same commit. At 0 s the three copies of a commit go out within milliseconds of each other (median spread 10 ms).

Scans and verdicts per commit are counted from CloudWatch logs: the worker's "Processing SAST scan" line and the severity-check Lambda's verdict line. The scan record's own counters (`sastAttempts`, `completions`) undercount, because a repeat push that misses the cache rewrites the whole record with a `PutItem` and erases the counters of a scan already in progress. Both are reported.

**Results** (`experiments/charts/exp4_table.csv`; chart `exp4_cache.png`)

| | gap 0 s | gap 5 s | gap 60 s |
|---|---|---|---|
| Submissions | 300 | 300 | 300 |
| Repeat pushes (copies 2 and 3) | 200 | 200 | 200 |
| → cached | 0 (0%) | 21 (10.5%) | **200 (100%)** |
| → scanned again | **200 (100%)** | 179 (89.5%) | 0 |
| Scans run (worker logs) | 300 | 279 | 100 |
| Extra scans | **200** | 179 | 0 |
| Verdicts written (severity-check logs) | 300 | 279 | 100 |
| Extra verdicts (a PR told more than once) | **200** | 179 | 0 |
| `sastAttempts` on the scan records | 295 | 270 | 100 |
| `completions` on the scan records | 300 | 279 | 100 |
| Lost | 0 | 0 | 0 |
| First verdict for all 100 commits | 127 s | 72 s | 55 s |
| PR wait p50 / p95 (first verdict) | 55 s / 107 s | 25 s / 56 s | 27 s / 49 s |

At 5 s, the second copies (sent 5–7 s in) got 5 cache hits and the third copies (10–12 s in) got 16. Those are the commits whose first scan had already finished.

**What it shows.** The cache saves every duplicate once the first scan has finished (60 s) and nothing when copies arrive together (0 s). With 5 s between copies it still lets almost 90% through, because 5 workers finish only about 2 scans per second, so most first scans are still queued or running. Every duplicate that gets through costs a full extra scan and posts an extra verdict on the PR. The race also corrupts the scan record: a late duplicate resets an in-progress scan's record to `pending` and erases its counters, which is why the record shows fewer attempts than the logs.

**Limitations.**
- One run per gap; synthetic repo, fast-block path only.
- Where the cut-off between "cached" and "scanned again" falls depends on queue depth and worker count. More workers or fewer PRs would make 5 s look better.
- Verdict counts come from the severity-check Lambda's logs. A Lambda retry after an error would be counted twice, but none happened in these runs.

### Optional fix: claim the commit with a conditional write

**What changed** (`lambdas/trigger/index.mjs`). With the Terraform variable `trigger_claim_commit = true`, the trigger writes the pending record with a DynamoDB conditional put. The put succeeds only if one of these holds:
- the commit has no record yet;
- its finished scan used a different severity threshold;
- its claim is more than 15 minutes old (the scan died).

A request that loses the race gets `in_progress` (or `cached` if the scan finished in the meantime) and queues nothing. **The flag is off by default, so deployments behave exactly as before unless it is turned on.** Prachit should agree before it's turned on for everyone, because it changes how the trigger answers repeat pushes.

**Run.** `exp4-gap0-fixed`: the same setup as `exp4-gap0` (100 commits, 3 pushes each at the same moment, 5 workers), deployed with the flag on.

| | gap 0 s | gap 0 s, with fix |
|---|---|---|
| Repeat pushes scanned again | 200 (100%) | **0** |
| Repeat pushes answered `in_progress` | 0 | 200 |
| Scans run (worker logs) | 300 | **100** |
| Verdicts written | 300 | **100** |
| `sastAttempts` on the scan records | 295 (5 short) | 100 (matches the logs) |
| First verdict for all 100 commits | 127 s | 52 s |
| PR wait p50 / p95 | 55 s / 107 s | **21 s / 41 s** |
| Lost | 0 | 0 |

**What it shows.** The conditional write closes the race: of three simultaneous writes, DynamoDB lets exactly one succeed. So each commit was scanned once and each PR got one verdict. The record is no longer overwritten mid-scan, so its counters match the logs again. Because the workers weren't doing triple work, PRs also got their verdict much sooner: p95 dropped from 107 s to 41 s.

**Limitations.**
- One run.
- A repeat push while a scan is running gets no verdict of its own. That's fine when the repeats come from the same PR. If the same commit is opened in two different PRs, only the first PR's number is on the record. Keying by commit already has this limitation without the fix: there, the last write wins.
- A commit whose scan dies can't be rescanned until its claim is 15 minutes old.

---

## A note for Experiment 2: "killing" a worker takes ~40 s

The SAST worker runs as PID 1 and doesn't handle SIGTERM. So `ecs stop-task`, which the runner's `--kill` uses, doesn't stop it straight away: it keeps polling and scanning until ECS sends SIGKILL after its 30 s stop timeout. In this account every stopped worker exited with code 137, about 42 s after the stop request.

In Experiment 2 the workers therefore died about 40 s after `--kill-after`. The scans stranded by a kill (held until the visibility timeout) were the ones the worker was in the middle of when SIGKILL arrived. The recovery conclusions still hold, because the visibility timeout is what bounds recovery. But the report should describe the kill as "stop-task, ~40 s until the container is killed". Handling SIGTERM in `worker.js` (stop polling, finish or release the current job, exit), or running Node under an init process such as `tini`, would make stops immediate. It would also save the ~40 s of billed time on every worker stop.

---

## Experiment 5 (optional): cold workers vs. a warm pool

**Purpose and trade-off.** Starting workers only when PRs arrive avoids paying for idle workers between bursts, but every PR in the burst then waits for the workers to start. How much does that cost the developer?

**Setup.** 200 PRs at once, 5 or 10 workers (0.25 vCPU / 512 MB). With `--cold` the runner sends the whole burst first (6–8 s) and then starts the workers, which took 23–31 s to reach RUNNING. Cold runs are compared with Experiment 1's warm runs (Prachit's account) and with warm reruns in this account (`exp5-warm-w5`, `exp5-warm-w10`).

**Results** (`experiments/charts/exp5_table.csv`; chart `exp5_cold.png`)

| Workers | Setup | PR wait p50 | PR wait p95 | Time to clear | Worker start-up |
|---|---|---|---|---|---|
| 5 | warm (Exp 1) | 46.0 s | 86.9 s | 98.6 s | 30.7 s, before the burst |
| 5 | warm (rerun) | 49.3 s | 89.2 s | 99.7 s | 26.5 s, before the burst |
| 5 | **cold** | **79.3 s** | **120.7 s** | 132.4 s | 22.9 s, started 8.1 s into the burst |
| 10 | warm (Exp 1) | 21.8 s | 40.9 s | 51.1 s | 30.6 s, before the burst |
| 10 | warm (rerun) | 23.8 s | 44.0 s | 51.7 s | 22.6 s, before the burst |
| 10 | **cold** | **57.0 s** | **77.2 s** | 85.1 s | 31.4 s, started 6.4 s into the burst |

No scans were lost in any run.

**What it shows.** Starting cold added about 30–33 s to both the median and the p95 wait. That is roughly the time from the first PR until the workers were running (launched 6–8 s in, plus 23–31 s of start-up), and every PR in the burst pays it. Because it's a fixed delay, it hurts more as the pool grows: with 10 workers the median wait went from 24 s to 57 s (2.4×). The warm reruns matched Experiment 1 within about 3 s, so Experiment 1's numbers reproduce in a second account.

The billed cost per scan was about the same cold and warm (5 workers: $0.0179 vs. $0.0176 per 1,000 scans), because both runs pay for start-up. The saving from starting cold is the idle time between bursts, which these runs don't include. For scale: a warm 0.25 vCPU / 0.5 GB worker costs $0.01234 an hour, about $8.89 a month if it's never stopped. So a warm pool of 5 costs about $44 a month and saves ~30 s on every PR in a burst.

**Limitations.**
- One run per setting; worker start-up varied from 23 to 31 s between runs.
- The runner starts the cold workers after the whole burst has been sent. A trigger that starts workers on the first PR would cut the delay by about 6–8 s, but not the 23–31 s of start-up.
- Synthetic repo, fast-block path only.
