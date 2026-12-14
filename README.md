# SecureGate at Scale

CS6650 final project by **Prachit Tupe** and **Archit Gupta**.

SecureGate scans every pull request for security problems before it gets merged. It reads the code for known mistakes, fast-blocks the PR if the findings are serious enough, and otherwise runs live attack tests against a throwaway copy of the app. The verdict ends up on the PR as a comment and a pass/fail check.

A version of this already worked for one repo at a time. This project asks the question that matters at a real company: **does it hold up when hundreds of PRs land at once, and when parts of it crash in the middle?** If scans get slow, lost or run twice, developers stop trusting the check and start working around it.

## Where to find each graded part

| # | Part | Where |
|---|---|---|
| 1 | Code | This repository. Commit history from Dec 2026 onwards is the final-project work. |
| 2 | Project management | [`docs/project-management.md`](docs/project-management.md) |
| 3 | Experiments report | [`docs/experiments-report.pdf`](docs/experiments-report.pdf). Code in [`experiments/`](experiments), raw results in [`experiments/results/`](experiments/results) |
| 4 | Community engagement | [`docs/piazza-post.md`](docs/piazza-post.md) |
| 5 | Presentation slides | [`docs/slides.pdf`](docs/slides.pdf) |

## Where this started

The pipeline in the first commit (`7af1881`) is a prototype Prachit built in June 2026 with Parishi Shah ([PRACHIT27/SecureGateway](https://github.com/PRACHIT27/SecureGateway)). It had only ever been tested one PR at a time. Its original README is kept in [`docs/prototype-README.md`](docs/prototype-README.md). Everything after that commit was done for this project.

## How it works

```
PR opened → GitHub Action uploads the source and calls POST /scan
  → API Gateway → trigger Lambda
      → DynamoDB: scan record "pending"
      → SQS: SAST job
  → SAST worker (ECS Fargate) pulls the job, scans the code, uploads an HTML report to S3
      → DynamoDB: "sast_complete"
  → DynamoDB stream → severity-check Lambda
      → 3+ HIGH findings: fast block, PR fails right away
      → otherwise: start a throwaway copy of the app + pentest worker
  → DynamoDB stream → results Lambda → PR comment + status check
```

Why it's a distributed system: the parts run on different machines and only talk through queues, a shared table and change events. No single machine runs a whole scan, and any worker can die without the others stopping.

## What we changed for this project

- **Instrumented every scan.** The worker and the severity Lambda now record when each scan started, finished SAST and got its verdict, how many times it was processed, and by which workers.
- **Found and fixed a crash under load.** The first burst test killed the SAST worker. After each scan it handled the next queued job *inside* the one it was finishing, so memory and temp files piled up until ECS killed the 512 MB container after 43 scans, leaving 157 of 200 PRs stuck. The worker now goes back to its main loop after each scan ([`e5d26e5`](../../commit/e5d26e5)).
- **Made it deploy in Learner Lab.** Terraform now refers to the reports bucket by name, because the lab blocks one of the calls it makes when it manages the bucket itself.
- **Built an experiment runner** ([`experiments/run_experiment.py`](experiments/run_experiment.py)) that uploads N source zips, starts W workers, fires N scans at the API, can kill workers mid-run, waits for every verdict and writes per-scan CSVs. [`experiments/make_charts.py`](experiments/make_charts.py) turns those into the charts.

## Results at a glance

Every scan uses the same synthetic 600-file repo with one deliberately vulnerable file, so every PR takes the SAST → fast-block path.

**Experiment 1: does adding workers help?** (200 PRs at once)

| Workers | Backlog cleared | Scans/min | p95 PR wait |
|---|---|---|---|
| 1 | 469 s | 25.6 | 440 s |
| 5 | 99 s | 121.6 | 87 s |
| 10 | 51 s | 235.0 | 41 s |
| 20 | 28 s | 433.6 | 19 s |

Close to linear up to 10 workers. At 20 it reaches 85% of ideal, because the 200 PRs take about 9 s just to arrive through API Gateway and the trigger Lambda.

![Throughput vs workers](experiments/charts/exp1_throughput.png)

**Experiment 2: what happens when workers crash?** (100 PRs, 5 workers, 2 killed mid-run)

| SQS visibility timeout | Lost | Slowest PR | Duplicate verdicts |
|---|---|---|---|
| 600 s (prototype default) | 0 | 648 s | 0 |
| 120 s | 0 | 168 s | 0 |
| 30 s | 0 | 75 s | 0 |
| 5 s | 0 | 49 s | 0 |
| 2 s | 0 | 57 s | 16 |

SQS never lost a scan, but a PR stuck on a dead worker waits out the whole timeout. Set the timeout below the scan time and healthy workers' jobs get handed out again, so PRs get two verdicts.

![Recovery vs duplicates](experiments/charts/exp2_tradeoff.png)

**Experiment 3: few big workers or many small ones?** (200 PRs, 4 vCPU in total)

| Workers | One scan | Backlog cleared | p95 PR wait | Cost per 1,000 scans (burst) |
|---|---|---|---|---|
| 16 × 0.25 vCPU | 2.26 s | 32 s | 24 s | $0.0088 |
| 8 × 0.5 vCPU | 1.27 s | 36 s | 29 s | $0.0099 |
| 4 × 1 vCPU | 0.68 s | 38 s | 31 s | $0.0104 |

Four times the CPU makes a scan only 3.3× faster, because downloading, unzipping and writing results don't speed up. So for the same money, many small workers clear the burst sooner. As billed, all three cost about $0.040 per 1,000 scans, because worker start-up and shutdown are most of the bill.

![Scale up vs. scale out](experiments/charts/exp3_speed.png)

**Experiment 4: what happens when the same commit is pushed more than once?** (100 commits × 3 pushes, 5 workers)

| Gap between pushes | Repeats cached | Repeats scanned again | Extra verdicts |
|---|---|---|---|
| 0 s | 0% | 100% | 200 |
| 5 s | 10.5% | 89.5% | 179 |
| 60 s | 100% | 0% | 0 |
| 0 s, with the optional fix | 0% (100% `in_progress`) | 0% | 0 |

The trigger's commit cache is check-then-act, so it only helps once the first scan has finished. The optional fix (`trigger_claim_commit = true`, off by default) claims the commit with a DynamoDB conditional write, so only the first push queues a scan.

![Repeat pushes](experiments/charts/exp4_cache.png)

**Experiment 5: cold workers vs. a warm pool** (200 PRs). Starting the workers only after the PRs arrive added 30–33 s to both median and p95 PR wait, at 5 and at 10 workers ([chart](experiments/charts/exp5_cold.png)).

Setup, full tables and limitations for Experiments 3–5 are in [`docs/archit-experiments.md`](docs/archit-experiments.md).

The full write-up, with analysis and limitations, is in the [experiments report](docs/experiments-report.pdf).

## Running it

You need an AWS Learner Lab (or any AWS account with a `LabRole`), Terraform 1.3+, Docker Desktop, Python 3.11 and the AWS CLI.

```bash
# 1. the reports bucket is created by hand (Learner Lab blocks Terraform from managing it)
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
aws s3 mb s3://securegateway-reports-$ACCOUNT --region us-east-1

# 2. deploy (builds and pushes the worker images too)
cd terraform && terraform init && terraform apply && cd ..

# 3. run an experiment
python experiments/run_experiment.py --name exp1-w5 --scans 200 --workers 5
python experiments/run_experiment.py --name exp2-vt30 --scans 100 --workers 5 --visibility 30 --kill 2 --kill-after 15
python experiments/run_experiment.py --name exp3-4x1 --scans 200 --workers 4 --cpu 1024 --memory 2048
python experiments/run_experiment.py --name exp4-gap5 --scans 100 --workers 5 --repeat 3 --repeat-gap 5
python experiments/run_experiment.py --name exp5-cold-w5 --scans 200 --workers 5 --cold

# 4. charts
python experiments/make_charts.py

# 5. tear down
cd terraform && terraform destroy
```

`terraform/ecr_push.tf` builds the worker images with Windows PowerShell. On macOS or Linux, add a local `terraform/ecr_push_override.tf` that redefines the two `null_resource` provisioners with `/bin/bash`, and don't commit it. On Apple Silicon, also build with `docker build --platform linux/amd64` so the images run on Fargate's default x86 platform.

To try the duplicate-push fix: `terraform apply -var trigger_claim_commit=true`, then run with `--repeat`.

## Repository layout

```
containers/sast-worker/     code scanner (Fargate)
containers/pentest-worker/  live attack tester (Fargate)
lambdas/                    trigger, severity-check, results
terraform/                  all infrastructure
experiments/                runner, chart script, raw results, charts
docs/                       report, project management, slides, prototype README
.github/workflows/          the reusable scan workflow customer repos call
```

## Team

| | Worked on |
|---|---|
| Prachit Tupe | Original prototype; Learner Lab deployment; scan instrumentation; worker memory fix; experiment runner; Experiments 1 and 2 |
| Archit Gupta | Runner options for worker size, repeat pushes and cold starts; Experiments 3, 4 and 5; optional duplicate-push fix in the trigger |

The full breakdown, timeline and problems we hit are in [`docs/project-management.md`](docs/project-management.md).
