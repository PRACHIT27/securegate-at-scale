import { DynamoDBClient } from "@aws-sdk/client-dynamodb";
import { DynamoDBDocumentClient, UpdateCommand } from "@aws-sdk/lib-dynamodb";
import { SQSClient, SendMessageCommand } from "@aws-sdk/client-sqs";
import { SNSClient, PublishCommand } from "@aws-sdk/client-sns";
import { ECSClient, RunTaskCommand, ListTasksCommand, DescribeTasksCommand } from "@aws-sdk/client-ecs";

const dynamo = DynamoDBDocumentClient.from(new DynamoDBClient({}));
const sqs    = new SQSClient({});
const sns    = new SNSClient({});
const ecs    = new ECSClient({});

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

  const task       = desc.tasks?.[0];
  const startedAt  = task?.startedAt ? new Date(task.startedAt).getTime() : 0;
  const ageSeconds = (Date.now() - startedAt) / 1000;

  if (ageSeconds < 540) {
    console.log(`${family} already running (${Math.round(ageSeconds)}s old) — reusing`);
    return false;
  }

  console.log(`${family} running but ${Math.round(ageSeconds)}s old (near timeout) — respawning`);
  return true;
}

export const handler = async (event) => {
  console.log('Severity Check Lambda fired');

  for (const record of event.Records) {

    if (record.eventName !== 'MODIFY' && record.eventName !== 'INSERT') continue;

    const newImage = record.dynamodb?.NewImage;
    if (!newImage) continue;

    const status = newImage.status?.S;
    if (status !== 'sast_complete') continue;

    const scanId      = newImage.scanId?.S;
    const highCount   = parseInt(newImage.highCount?.N  || '0');
    const imageUri    = newImage.imageUri?.S;
    const prNumber    = newImage.prNumber?.S;
    const repo        = newImage.repo?.S;
    const githubToken = newImage.githubToken?.S;
    const threshold   = parseInt(newImage.threshold?.N  || '3');

    console.log(`scanId: ${scanId} — HIGH: ${highCount}, threshold: ${threshold}`);

    if (highCount >= threshold) {
      // ── Fast block ───────────────────────────────────────────
      console.log(`Fast block — ${highCount} HIGH >= threshold ${threshold}`);

      await dynamo.send(new UpdateCommand({
        TableName: process.env.DYNAMODB_TABLE,
        Key: { scanId },
        UpdateExpression: 'SET #os = :os, #fb = :fb, #s = :s, completedAt = if_not_exists(completedAt, :t) ADD completions :one',
        ExpressionAttributeNames: {
          '#os': 'overall_status',
          '#fb': 'fastBlock',
          '#s':  'status'
        },
        ExpressionAttributeValues: {
          ':os': 'failed',
          ':fb': true,
          ':s':  'complete',
          ':t':  Date.now(),
          ':one': 1
        }
      }));

      try {
        await sns.send(new PublishCommand({
          TopicArn: process.env.SNS_TOPIC_ARN,
          Subject:  `SecureGate — fast block: ${repo}`,
          Message:  `PR #${prNumber} in ${repo} blocked.\n${highCount} HIGH findings exceed threshold of ${threshold}.\nScan ID: ${scanId}`
        }));
      } catch (err) {
        console.error('SNS publish failed (non-fatal):', err.message);
      }

    } else {
      // ── Launch target + pentest worker ────────────────────────
      console.log(`SAST passed — launching target + pentest worker`);

      // Step 1 — Launch ephemeral target container
      let targetTaskArn = null;
      try {
        const targetResult = await ecs.send(new RunTaskCommand({
          cluster:        process.env.ECS_CLUSTER,
          launchType:     'FARGATE',
          taskDefinition: process.env.TARGET_TASK_DEF,
          overrides: {
            containerOverrides: [{
              name:        'target',
              image:       imageUri,
              environment: [
                { name: 'NODE_ENV', value: 'test' },
                { name: 'PORT',     value: '3000'  }
              ]
            }]
          },
          networkConfiguration: {
            awsvpcConfiguration: {
              subnets:        [process.env.PRIVATE_SUBNET],
              securityGroups: [process.env.FARGATE_SG],
              assignPublicIp: 'DISABLED'
            }
          }
        }));

        targetTaskArn = targetResult.tasks?.[0]?.taskArn;
        console.log(`Target task launched: ${targetTaskArn}`);
      } catch (err) {
        console.error('Failed to launch target (non-fatal):', err.message);
      }

      // Step 2 — Push to pentest SQS queue with targetTaskArn
      await sqs.send(new SendMessageCommand({
        QueueUrl:    process.env.PENTEST_QUEUE_URL,
        MessageBody: JSON.stringify({
          scanId,
          imageUri,
          prNumber,
          repo,
          githubToken,
          targetTaskArn
        })
      }));

      console.log(`Pentest queued for scanId: ${scanId}`);

      // Step 3 — Launch pentest worker only if needed
      try {
        const spawn = await shouldSpawnWorker('securegateway-pentest-worker', process.env.ECS_CLUSTER);
        if (spawn) {
          await ecs.send(new RunTaskCommand({
            cluster:        process.env.ECS_CLUSTER,
            launchType:     'FARGATE',
            taskDefinition: process.env.PENTEST_TASK_DEF,
            networkConfiguration: {
              awsvpcConfiguration: {
                subnets:        [process.env.PRIVATE_SUBNET],
                securityGroups: [process.env.FARGATE_SG],
                assignPublicIp: 'DISABLED'
              }
            }
          }));
          console.log('Pentest Fargate worker launched');
        }
      } catch (err) {
        console.error('Failed to launch pentest worker:', err.message);
      }
    }
  }
};
