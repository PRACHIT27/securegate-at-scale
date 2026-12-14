# Project management

How we got from the October proposal to the final system: how we split the work, who did what, and what went wrong along the way.

## 1. Timeline

| When | What happened |
|---|---|
| 26 Oct | **Brainstorm submitted.** Idea: take SecureGate, a PR security scanner Prachit had built as a one-repo prototype in June, and find out whether it survives company-scale load and crashes. Planned experiments: load ramp, worker scaling, killing workers mid-scan, a 500-PR burst, and dashboards. |
| Early Nov | **Team changed from three to two.** Kunal moved to another team. We asked the professor whether a pair could continue and offered to cut the experiment list to fit two people. Posted the proposal on Piazza. |
| 23 Nov | **Project Liftoff:** proposal and team charter. |
| 13 Dec | **Build and run.** New repo from the prototype; deployment fixed for Learner Lab; every scan instrumented; experiment runner built; Experiments 1 and 2 run; memory bug found and fixed; README and report drafted. |
| 14 Dec | **Archit's experiments** in his own Learner Lab: runner options for worker size, repeat pushes and cold starts; Experiments 3, 4 and the optional 5; the conditional-write fix for duplicate pushes. Merged through PR #1. Report and slides updated with all five experiments. |

## 2. How we broke the problem down

We cut the problem along the pipeline, so each piece could be tested on its own:

1. **Get the prototype running where we can measure it.** Deploy from Terraform into Learner Lab, and confirm one PR goes all the way through.
2. **Make every scan measurable.** We didn't want to rely on CloudWatch averages, so the worker and severity Lambda write timestamps (started, SAST done, verdict) and counters (attempts, which workers, how many verdicts) onto each scan's DynamoDB record. Every number in the report comes from those per-scan rows.
3. **One runner for every experiment.** `experiments/run_experiment.py` sets up a clean run (stop old workers, purge the queue), uploads N source zips, starts W workers, fires N PRs, can kill workers mid-run, waits for all verdicts and writes CSVs. Each experiment is then just a set of flags, and both of us produce results in the same format.
4. **Experiments, each with one trade-off.**

| # | Question | Trade-off | Owner |
|---|---|---|---|
| 1 | Does adding workers keep up with a burst? | Cost of more workers vs. developer wait; where the shared front end becomes the bottleneck | Prachit |
| 2 | What happens to a PR when its worker crashes? | Fast recovery vs. duplicate scans, through the SQS visibility timeout | Prachit |
| 3 | Few big workers or many small ones? | Cost per scan vs. speed for the same total CPU | Archit |
| 4 | What happens when the same commit is pushed several times? | Cache savings vs. the check-then-act race in the trigger | Archit |
| 5 | Start workers when PRs arrive, or keep them warm? | Idle cost vs. start-up delay on every PR | Archit |

5. **Write-up:** charts from a script (`experiments/make_charts.py`) so they can be regenerated from the raw CSVs, then the report, slides and Piazza post.

### What we cut from the proposal

With two people instead of three or four, we dropped three items:
- **The 1 → 1,000 load ramp.** Experiment 1's 200-PR burst at four pool sizes answers the same question.
- **The live dashboards.** Per-scan CSVs and charts gave us exact numbers, which CloudWatch's one-minute metrics couldn't.
- **Loading the pentest stage.** It starts a container for every PR, which would have used most of our Learner Lab credits. It's listed as future work.

## 3. Who did what

| Area | Prachit Tupe | Archit Gupta |
|---|---|---|
| Original June prototype | Built with Parishi Shah (not part of this project's grade) | |
| Repo setup, Learner Lab deployment fixes | ✔ | |
| Scan instrumentation (timestamps, attempts, verdict count) | ✔ | |
| Finding and fixing the worker memory crash | ✔ | |
| Experiment runner and chart script | ✔ (built) | ✔ (added worker size, repeat-push and cold-start options, cost estimates) |
| Experiments 1 and 2 | ✔ | |
| Experiments 3, 4 and 5 | | ✔ |
| Duplicate-push fix (conditional write in the trigger, behind a flag) | | ✔ |
| Finding the SIGTERM stop delay | | ✔ |
| README, report, slides | ✔ | README and notes for Experiments 3–5 (`docs/archit-experiments.md`) |

In the commit history, Prachit's work is on `main` and Archit's is on the `archit/experiments` branch, merged through a pull request.

## 4. Problems we hit and what we did

| Problem | What happened | What we did |
|---|---|---|
| **Team shrank to two** | Kunal moved teams before Liftoff. | Checked with the professor, cut the experiment list (section 2), and made the runner shared so each of us could run experiments independently. |
| **The scanner crashed under load** | First 200-PR burst: the SAST worker handled each next job *inside* the previous one, so memory and temp files piled up until ECS killed it after 43 scans (`OutOfMemoryError`). 157 PRs were stuck. | Read the worker logs and the task's stop reason, found the nested call, and made the worker return to its main loop after every scan. Kept the failed run in `experiments/results-bug/` as evidence. This turned into the opening finding of the report. |
| **Learner Lab blocks part of Terraform's S3 setup** | `terraform apply` created the reports bucket but then failed with `AccessDenied` reading its object-lock setting. | The bucket is created once by hand, and Terraform refers to it by name. Documented in the README. |
| **Learner Lab credits and sessions** | Earlier in the week the lab session expired and blocked every AWS call. | Got the credits sorted, refreshed credentials, and designed runs to be short (minutes each) and torn down afterwards. |
| **Docker wouldn't start** | Docker Desktop on Windows failed at startup because of leftover socket files from a bad shutdown, so the worker images couldn't be built. | Stopped Docker, moved the two stale socket folders aside, and restarted it. |
| **New API key returned 403** | The first scans after deploying were rejected with `Forbidden`. | The key takes about a minute to become active after Terraform creates it. Added a retry, and a note in the setup steps. |
| **Noisy queue metrics** | SQS's queue-length numbers are approximate and jumped around, which made the backlog chart unreadable. | Rebuilt the chart from our own per-scan timestamps (submitted but not yet finished at each moment), which is exact. |
| **The laptop went to sleep mid-experiment** | One run of Experiment 2 paused for about 10 minutes. | Its data was unaffected (timestamps come from AWS), but we kept the machine awake for the remaining runs. |
| **"Killing" a worker took ~40 s** | Archit noticed every stopped worker exited with code 137 about 42 s after `ecs stop-task`. The worker runs as PID 1 and ignores SIGTERM, so ECS waits out its 30 s stop timeout and then force-kills it. That changed when the kills in Experiment 2 actually happened. | We re-checked Experiment 2 against it: the 600/120/30 s conclusions hold, but the 5 s run finished before its workers died, so we corrected the report. Handling SIGTERM is now on the next-steps list; it would also cut ~40 s of billed time from every worker stop. |
| **Building on a Mac** | `ecr_push.tf` builds the worker images with Windows PowerShell, which Archit's Mac doesn't have. | He used a local, uncommitted Terraform override with bash and built for `linux/amd64`, and documented it in the README. |
| **A Terraform state backup almost got committed** | A backup file with an unusual name slipped past `.gitignore`. | Caught it before pushing, rewrote the two local commits without it, and widened the ignore rule. State files can contain account details and are never committed. |

## 5. What we'd do differently

- **Start load testing in week one, not at the end.** The memory crash was invisible with one PR at a time. A 50-PR smoke test on day one would have found it weeks earlier.
- **Split the work by experiment from the start**, with the shared runner as the first thing built, so both of us are committing throughout instead of in bursts.
- **Budget the cloud credits** per experiment before running anything.
