import { DynamoDBClient } from "@aws-sdk/client-dynamodb";
import { DynamoDBDocumentClient, GetCommand } from "@aws-sdk/lib-dynamodb";
import { S3Client, GetObjectCommand } from "@aws-sdk/client-s3";
import { getSignedUrl } from "@aws-sdk/s3-request-presigner";
import { SNSClient, PublishCommand } from "@aws-sdk/client-sns";

const dynamo = DynamoDBDocumentClient.from(new DynamoDBClient({}));
const s3     = new S3Client({});
const sns    = new SNSClient({});

export const handler = async (event) => {
  console.log('Results Lambda fired');

  for (const record of event.Records) {

    if (record.eventName !== 'MODIFY' && record.eventName !== 'INSERT') continue;

    const newImage = record.dynamodb?.NewImage;
    if (!newImage) continue;

    // Only process when overall_status = "complete" or "failed"
    const overallStatus = newImage.overall_status?.S;
    if (overallStatus !== 'complete' && overallStatus !== 'failed') continue;

    const scanId      = newImage.scanId?.S;
    const highCount   = parseInt(newImage.highCount?.N  || '0');
    const mediumCount = parseInt(newImage.mediumCount?.N || '0');
    const lowCount    = parseInt(newImage.lowCount?.N   || '0');
    const repo        = newImage.repo?.S;
    const prNumber    = newImage.prNumber?.S;
    const githubToken = newImage.githubToken?.S;
    const fastBlock   = newImage.fastBlock?.BOOL || false;

    console.log(`scanId: ${scanId} — overall_status: ${overallStatus}, HIGH: ${highCount}`);

    if (!githubToken || !repo || !prNumber) {
      console.error('Missing githubToken, repo, or prNumber — cannot post to GitHub');
      continue;
    }

    // ── Generate presigned S3 URL ─────────────────────────────
    let reportUrl = null;
    try {
      const command = new GetObjectCommand({
        Bucket: process.env.S3_BUCKET,
        Key:    `reports/${scanId}.html`
      });
      reportUrl = await getSignedUrl(s3, command, { expiresIn: 604800 }); // 7 days
      console.log(`Presigned URL generated for ${scanId}`);
    } catch (err) {
      console.error('Failed to generate presigned URL (non-fatal):', err.message);
    }

    // ── Build PR comment ──────────────────────────────────────
    const passed  = overallStatus === 'complete' && highCount === 0;
    const emoji   = passed ? '✅' : '❌';
    const verdict = passed ? 'PASSED' : 'FAILED';

    let comment = `## ${emoji} SecureGate Security Scan — ${verdict}\n\n`;
    comment += `| Severity | Count |\n|---|---|\n`;
    comment += `| 🔴 HIGH   | ${highCount} |\n`;
    comment += `| 🟡 MEDIUM | ${mediumCount} |\n`;
    comment += `| 🟢 LOW    | ${lowCount} |\n\n`;

    if (fastBlock) {
      comment += `> ⚡ **Fast blocked** — ${highCount} HIGH findings exceeded threshold. Pentest skipped.\n\n`;
    }

    if (reportUrl) {
      comment += `📄 [View full security report](${reportUrl})\n`;
    }

    // ── Post GitHub PR comment ────────────────────────────────
    try {
      const commentRes = await fetch(
        `https://api.github.com/repos/${repo}/issues/${prNumber}/comments`,
        {
          method:  'POST',
          headers: {
            'Authorization': `Bearer ${githubToken}`,
            'Content-Type':  'application/json',
            'Accept':        'application/vnd.github.v3+json'
          },
          body: JSON.stringify({ body: comment })
        }
      );

      if (!commentRes.ok) {
        const err = await commentRes.text();
        console.error('GitHub comment failed:', err);
      } else {
        console.log('PR comment posted successfully');
      }
    } catch (err) {
      console.error('Failed to post PR comment:', err.message);
    }

    // ── Post GitHub status check ──────────────────────────────
    try {
      const state       = highCount > 0 ? 'failure' : 'success';
      const description = highCount > 0
        ? `${highCount} HIGH, ${mediumCount} MEDIUM findings`
        : `No HIGH findings — ${mediumCount} MEDIUM, ${lowCount} LOW`;

      const statusRes = await fetch(
        `https://api.github.com/repos/${repo}/statuses/${scanId}`,
        {
          method:  'POST',
          headers: {
            'Authorization': `Bearer ${githubToken}`,
            'Content-Type':  'application/json',
            'Accept':        'application/vnd.github.v3+json'
          },
          body: JSON.stringify({
            state,
            description,
            context:    'SecureGate Security Scan',
            target_url: reportUrl || ''
          })
        }
      );

      if (!statusRes.ok) {
        const err = await statusRes.text();
        console.error('GitHub status check failed:', err);
      } else {
        console.log(`GitHub status check posted: ${state}`);
      }
    } catch (err) {
      console.error('Failed to post status check:', err.message);
    }

    // ── SNS alert on HIGH findings ────────────────────────────
    if (highCount > 0) {
      try {
        await sns.send(new PublishCommand({
          TopicArn: process.env.SNS_TOPIC_ARN,
          Subject:  `SecureGate — ${highCount} HIGH findings in ${repo}`,
          Message:  `PR #${prNumber} in ${repo} has ${highCount} HIGH severity findings.\nScan ID: ${scanId}\n${reportUrl ? `Report: ${reportUrl}` : ''}`
        }));
        console.log('SNS alert sent');
      } catch (err) {
        console.error('SNS publish failed (non-fatal):', err.message);
      }
    }

    console.log(`Results Lambda complete for scanId: ${scanId}`);
  }
};