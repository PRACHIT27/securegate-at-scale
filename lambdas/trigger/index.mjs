import { DynamoDBClient } from "@aws-sdk/client-dynamodb";
import { DynamoDBDocumentClient, GetCommand, PutCommand } from "@aws-sdk/lib-dynamodb";
import { SQSClient, SendMessageCommand } from "@aws-sdk/client-sqs";
import { ECSClient, RunTaskCommand, ListTasksCommand, DescribeTasksCommand } from "@aws-sdk/client-ecs";

const dynamo = DynamoDBDocumentClient.from(new DynamoDBClient({}));
const sqs    = new SQSClient({});
const ecs    = new ECSClient({});

// Duplicate-push fix (Experiment 4), off unless CLAIM_COMMIT=true.
// The cache check below is check-then-act: two pushes of the same commit that
// arrive before the first scan finishes both miss it and both queue a scan.
// With the flag on, the pending record is written with a conditional put, so
// only the first request claims the commit and queues a scan.
const CLAIM_COMMIT        = process.env.CLAIM_COMMIT === 'true';
// A claim this old is treated as abandoned (its scan died), so the commit can be scanned again.
const STALE_CLAIM_SECONDS = parseInt(process.env.STALE_CLAIM_SECONDS || '900');

// Check if a Fargate task family is already running and not about to timeout
// Returns true if we should spawn a new worker, false if existing one is fine
async function shouldSpawnWorker(family, cluster) {
  const running = await ecs.send(new ListTasksCommand({
    cluster,
    family,
    desiredStatus: 'RUNNING'
  }));

  if (running.taskArns.length === 0) {
    console.log(`No running ${family} tasks — will spawn new worker`);
    return true;
  }

  const desc = await ecs.send(new DescribeTasksCommand({
    cluster,
    tasks: running.taskArns
  }));

  const task      = desc.tasks?.[0];
  const startedAt = task?.startedAt ? new Date(task.startedAt).getTime() : 0;
  const ageSeconds = (Date.now() - startedAt) / 1000;

  if (ageSeconds < 540) {
    console.log(`${family} already running (${Math.round(ageSeconds)}s old) — reusing`);
    return false;
  }

  console.log(`${family} running but ${Math.round(ageSeconds)}s old (near timeout) — respawning`);
  return true;
}

export const handler = async (event) => {
  console.log('SecureGate Lambda 1 — trigger fired');

  const path = event.path || event.rawPath || '/scan';

  // ── /warmup route ─────────────────────────────────────────────
  if (path.includes('/warmup')) {
    console.log('Warmup request received');
    try {
      const spawn = await shouldSpawnWorker('securegateway-sast-worker', process.env.ECS_CLUSTER);
      if (spawn) {
        await ecs.send(new RunTaskCommand({
          cluster:        process.env.ECS_CLUSTER,
          launchType:     'FARGATE',
          taskDefinition: process.env.SAST_TASK_DEF,
          networkConfiguration: {
            awsvpcConfiguration: {
              subnets:        [process.env.PRIVATE_SUBNET],
              securityGroups: [process.env.FARGATE_SG],
              assignPublicIp: 'DISABLED'
            }
          }
        }));
        console.log('SAST worker launched');
      }
    } catch (err) {
      console.error('Warmup failed (non-fatal):', err.message);
    }
    return {
      statusCode: 200,
      body: JSON.stringify({ message: 'warmup handled' })
    };
  }

  // ── /scan route ───────────────────────────────────────────────
  let body;
  try {
    if (typeof event.body === 'string') {
      body = JSON.parse(event.body);
    } else if (typeof event.body === 'object' && event.body !== null) {
      body = event.body;
    } else {
      body = event;
    }
  } catch (e) {
    return { statusCode: 400, body: JSON.stringify({ error: 'Invalid JSON' }) };
  }

  const { imageUri, prNumber, commitSha, repo, repoFullName, githubToken } = body;
  const repoValue = repo || repoFullName;

  if (!commitSha || !repoValue) {
    return {
      statusCode: 400,
      body: JSON.stringify({ error: 'Missing commitSha or repo' })
    };
  }

  // ── SHA cache check ──────────────────────────────────────────
  console.log(`Checking SHA cache for commit: ${commitSha}`);
  const existing = await dynamo.send(new GetCommand({
    TableName: process.env.DYNAMODB_TABLE,
    Key: { scanId: commitSha }
  }));

  if (existing.Item && (
    existing.Item.overall_status === 'complete' ||
    existing.Item.status === 'complete'
  )) {
    const config = await dynamo.send(new GetCommand({
      TableName: process.env.CONFIG_TABLE,
      Key: { configKey: 'pentest_skip_threshold' }
    }));
    const currentThreshold = config.Item ? parseInt(config.Item.value) : 3;

    if (existing.Item.threshold === currentThreshold) {
      console.log('Cache hit — returning existing result');
      return {
        statusCode: 200,
        body: JSON.stringify({
          scanId: commitSha,
          status: 'cached',
          message: 'Scan already completed for this commit'
        })
      };
    }
    console.log('Threshold changed — re-running scan');
  }

  // ── Read severity threshold ──────────────────────────────────
  const config = await dynamo.send(new GetCommand({
    TableName: process.env.CONFIG_TABLE,
    Key: { configKey: 'pentest_skip_threshold' }
  }));
  const threshold = config.Item ? parseInt(config.Item.value) : 3;
  console.log(`Severity threshold: ${threshold}`);

  // ── Write pending scan record ────────────────────────────────
  console.log('Writing pending scan record to DynamoDB');
  const pending = {
    TableName: process.env.DYNAMODB_TABLE,
    Item: {
      scanId:      commitSha,
      imageUri:    imageUri || 'unknown',
      prNumber:    String(prNumber || '0'),
      repo:        repoValue,
      githubToken: githubToken || '',
      status:      'pending',
      threshold,
      timestamp:   new Date().toISOString(),
      expiresAt:   Math.floor(Date.now() / 1000) + (30 * 24 * 60 * 60)
    }
  };
  if (CLAIM_COMMIT) {
    // Claim only a new commit, a finished scan whose threshold has changed, or an abandoned claim
    pending.ConditionExpression =
      'attribute_not_exists(scanId) OR ((#s = :complete OR #os = :complete) AND #thr <> :thr) OR #ts < :stale';
    pending.ExpressionAttributeNames  = { '#s': 'status', '#os': 'overall_status', '#thr': 'threshold', '#ts': 'timestamp' };
    pending.ExpressionAttributeValues = {
      ':complete': 'complete',
      ':thr':      threshold,
      ':stale':    new Date(Date.now() - STALE_CLAIM_SECONDS * 1000).toISOString()
    };
  }
  try {
    await dynamo.send(new PutCommand(pending));
  } catch (err) {
    if (err.name !== 'ConditionalCheckFailedException') throw err;
    const current = await dynamo.send(new GetCommand({
      TableName: process.env.DYNAMODB_TABLE,
      Key: { scanId: commitSha }
    }));
    const finished = current.Item?.status === 'complete' || current.Item?.overall_status === 'complete';
    console.log(`Commit ${commitSha} already claimed (${current.Item?.status}) — not queuing another scan`);
    return {
      statusCode: 200,
      body: JSON.stringify({
        scanId:  commitSha,
        status:  finished ? 'cached' : 'in_progress',
        message: finished ? 'Scan already completed for this commit' : 'Scan already in progress for this commit'
      })
    };
  }

  // ── Push to SAST queue only ──────────────────────────────────
  console.log('Queuing SAST job on SQS');
  await sqs.send(new SendMessageCommand({
    QueueUrl: process.env.SAST_QUEUE_URL,
    MessageBody: JSON.stringify({
      scanId:   commitSha,
      imageUri,
      prNumber: String(prNumber || '0'),
      repo:     repoValue
    })
  }));

  console.log(`Scan queued successfully for commit ${commitSha}`);

  return {
    statusCode: 200,
    body: JSON.stringify({
      scanId:  commitSha,
      status:  'queued',
      message: 'Scan queued successfully'
    })
  };
};
