Final Project: SecureGate at Scale, a queue-based security scanner for pull requests

SecureGate scans every pull request for security problems before it can merge. A push goes through API Gateway to a Lambda, which records the scan in DynamoDB and puts a job on an SQS queue. Worker containers on ECS Fargate take jobs off the queue, run the scan, and a second Lambda decides whether to block the PR. We built it on AWS with Terraform and tested what happens when 100 to 200 PRs arrive at once, when workers die mid-scan, and when the same commit is pushed many times.

Team Members: Prachit Tupe, Archit Gupta
Proposal: @[PROPOSAL POST NUMBER]
Experiments Report: experiments-report.pdf
Code: https://github.com/PRACHIT27/securegate-at-scale

Main results:
- A bug first: our first 1-worker run finished only 43 of 200 PRs. The worker ran out of memory because it went straight to the next job without cleaning up the last one. After the fix, no run lost a single PR.
- Scaling: 1 to 20 workers took a 200-PR burst from 469 s to 28 s (25.6 to 433.6 scans/min). That is close to straight-line scaling. At 20 workers the part that accepts PRs started to become the bottleneck.
- Worker crashes: we stopped 2 of 5 workers mid-run. SQS gave their jobs to other workers once the visibility timeout ran out, so nothing was lost. A 600 s timeout left the slowest PR waiting 648 s. 30 s brought it to 75 s. 2 s was too short: 18 PRs were scanned more than once and 16 got duplicate verdicts. About 30 s is the safe setting for us.
- Worker size: for the same money, 16 small workers (0.25 vCPU) cleared the queue faster than 4 big ones (1 vCPU), 32 s vs 38 s. 4 times the CPU made each scan only 3.3 times faster.
- Duplicate pushes: our "already scanned this commit" check had a check-then-act race. Pushes that arrived together all got past it and were all scanned. A DynamoDB conditional write brought the extra scans to 0 and cut p95 wait from 107 s to 41 s.
- Cold start: starting workers only when PRs arrive adds about 30 s to every PR's wait compared with keeping a warm pool.

Three projects most like ours:

1. Distributed Mail Routing & Delivery (Mahaveer, Satwik Girish Vaidya, Sushant Subhash Mudalgi) @1196
Similarities: This is the closest project to ours. Almost the same pipeline: the front door records each job in DynamoDB with a conditional write, puts it on SQS and replies right away, and a pool of workers on ECS Fargate pulls jobs off the queue. Both use Terraform, both scaled out by adding tasks, and both killed a worker mid-run and lost nothing (0 of 500 messages for them, 0 PRs for us).
Differences: Their workers hand the email to an outside mail server that can be slow or down, so most of their failures are on the far side, and they need retries with backoff and a dead-letter queue after 3 tries. Our workers do the work themselves (they scan the code), so our main failure is the worker dying, and recovery is just SQS giving the job to another worker. That made the visibility timeout our most important setting, so we tested five values instead of one.
What we learned: They reported 0 duplicates after the worker kill. We found that duplicates depend almost entirely on the visibility timeout: 0 duplicate verdicts at 5 s and up, but 16 at 2 s, because jobs were handed out again while the first worker was still scanning. Their "ghost deliveries" are the same thing from the sync side, work that still finishes after the system has given up on it. Their sync vs async test also backs up our design: we reply "queued" at once, so a dead worker never shows up as an error to the developer. We'd like to know what visibility timeout they used and whether they tried shorter ones.

2. Reliable Webhook Delivery with Destination Isolation (Siddhi Kore, Shreyash Sawant, John Dowd) [LINK]
Similarities: Same worker pattern. Their workers claim a job with a 5 s lease, and if a worker dies the job is picked up again when the lease runs out. Our SQS visibility timeout does exactly the same thing. Both deliver at least once, both killed workers mid-run and lost nothing, and both found that adding workers stopped helping because something else became the limit: PostgreSQL at about 1,100 deliveries/s for them, the part that accepts PRs at around 20 workers for us.
Differences: They built the queue themselves in one PostgreSQL table, and a worker only records its result if its claim token still matches. We use SQS, which gives us the lease for free but has no claim token, so a worker whose job was already handed to someone else can still write its verdict. That is exactly how our 2 s timeout run ended with 16 duplicate verdicts. Their token check would have stopped those.
What we learned: In both systems the time to recover from a crash is mostly the lease length. Their reclaim took about 5 s (lease plus one poll), and our slowest PR went from 648 s with a 600 s timeout down to 75 s with 30 s. But the lease has to be longer than a normal job. Their jobs are tiny, so 5 s works. Our scans take several seconds, and at 5 s one slow scan was picked up twice with no crash at all. Their claim-token check is the fix we would add next.

3. AI F1 Pit Wall (Dhruv, Karthik, Rohil) [LINK]
Similarities: Same core design. Both put jobs on SQS and have ECS Fargate workers pull them, and both are tested with a burst that arrives all at once. Theirs is a safety car making all 19 cars replan (up to 3,104 queued jobs). Ours is 200 PRs pushed together.
Differences: Their work has a deadline. A plan that is late for the next lap is worthless, so the queue can't just absorb the spike. Our scans have no hard deadline. A late scan still gives the right verdict, the PR just waits longer, so we can let the queue soak up the burst. The other difference is where state lives. Their coordinator kept decisions in memory and lost 38 of 95 when it was replaced. We keep every scan's state in DynamoDB and every job in SQS, so when we killed workers mid-scan we lost 0 PRs.
What we learned: Their autoscaling reacted after 5 minutes to a spike that lasts 1 to 2. Our cold start test (Experiment 5) points the same way from the other end: even launching workers the moment PRs arrive adds about 30 s to every PR, because a Fargate task takes 25 to 31 s to start. For short bursts, adding capacity on demand is too slow in both systems, and a warm pool is what actually helps. We'd like to know what visibility timeout they used, since a too-short one gave us 18 PRs scanned more than once.

A tip for anyone testing worker crashes on ECS: `aws ecs stop-task` does not stop the container right away. Our worker runs as PID 1 in the container and ignores the shutdown signal, so ECS waited about 40 s and then force-killed it. If your "kill at 15 s" test looks too good, check when the task actually died.

Happy to answer questions or compare notes.
