# ── SINGLE LAMBDA ZIP ────────────────────────────────────────────
# Terraform zips the entire lambdas/ folder automatically
# No npm install needed — AWS SDK v3 is built into Node.js 18 runtime
#
# Folder structure required:
#   lambdas/
#   ├── trigger/index.mjs
#   ├── severity-check/index.mjs
#   └── results/index.mjs
#
# Handler paths use subfolder prefix:
#   trigger/index.handler
#   severity-check/index.handler
#   results/index.handler

data "archive_file" "lambdas" {
  type        = "zip"
  source_dir  = "${path.module}/../lambdas"
  output_path = "${path.module}/lambdas.zip"
}

# ── DEAD LETTER QUEUE FOR LAMBDAS ────────────────────────────────

resource "aws_sqs_queue" "lambda_dlq" {
  name                      = "${var.project_name}-lambda-dlq"
  message_retention_seconds = 1209600
  tags                      = { Name = "Lambda DLQ" }
}

# ── TRIGGER LAMBDA (Lambda 1) ─────────────────────────────────────
# Handles /warmup → boots SAST Fargate worker in standby
# Handles /scan   → writes DynamoDB, pushes SAST queue only

resource "aws_lambda_function" "trigger" {
  function_name    = "${var.project_name}-trigger"
  role             = data.aws_iam_role.lab_role.arn
  handler          = "trigger/index.handler"
  runtime          = "nodejs18.x"
  timeout          = 30
  memory_size      = 128

  filename         = data.archive_file.lambdas.output_path
  source_code_hash = data.archive_file.lambdas.output_base64sha256

  reserved_concurrent_executions = 50

  dead_letter_config {
    target_arn = aws_sqs_queue.lambda_dlq.arn
  }

  environment {
    variables = {
      SAST_QUEUE_URL    = aws_sqs_queue.sast_queue.url
      PENTEST_QUEUE_URL = aws_sqs_queue.pentest_queue.url
      DYNAMODB_TABLE    = aws_dynamodb_table.scans.name
      CONFIG_TABLE      = aws_dynamodb_table.config.name
      ECS_CLUSTER       = aws_ecs_cluster.main.name
      SAST_TASK_DEF     = aws_ecs_task_definition.sast_worker.arn
      PENTEST_TASK_DEF  = aws_ecs_task_definition.pentest_worker.arn
      PRIVATE_SUBNET    = aws_subnet.private.id
      FARGATE_SG        = aws_security_group.fargate.id
      AWS_ACCOUNT_ID    = data.aws_caller_identity.current.account_id
      CLAIM_COMMIT      = tostring(var.trigger_claim_commit)
    }
  }

  tags = { Name = "Trigger Lambda" }
}

resource "aws_cloudwatch_log_group" "lambda_trigger" {
  name              = "/aws/lambda/${aws_lambda_function.trigger.function_name}"
  retention_in_days = var.cloudwatch_logs_retention_days
  skip_destroy      = true

  lifecycle {
    ignore_changes = [name]
  }
}

# ── SEVERITY CHECK LAMBDA ─────────────────────────────────────────
# Triggered by DynamoDB stream when status = "sast_complete"
# HIGH >= threshold → fast block (overall_status: failed)
# HIGH < threshold  → push pentest queue

resource "aws_lambda_function" "severity_check" {
  function_name    = "${var.project_name}-severity-check"
  role             = data.aws_iam_role.lab_role.arn
  handler          = "severity-check/index.handler"
  runtime          = "nodejs18.x"
  timeout          = 30
  memory_size      = 256

  filename         = data.archive_file.lambdas.output_path
  source_code_hash = data.archive_file.lambdas.output_base64sha256

  reserved_concurrent_executions = 50

  dead_letter_config {
    target_arn = aws_sqs_queue.lambda_dlq.arn
  }

  environment {
    variables = {
      PENTEST_QUEUE_URL = aws_sqs_queue.pentest_queue.url
      DYNAMODB_TABLE    = aws_dynamodb_table.scans.name
      CONFIG_TABLE      = aws_dynamodb_table.config.name
      SNS_TOPIC_ARN     = aws_sns_topic.alerts.arn
      ECS_CLUSTER       = aws_ecs_cluster.main.name
      PENTEST_TASK_DEF  = aws_ecs_task_definition.pentest_worker.arn
      TARGET_TASK_DEF   = aws_ecs_task_definition.target.arn  # ← add
      PRIVATE_SUBNET    = aws_subnet.private.id
      FARGATE_SG        = aws_security_group.fargate.id
    }
}

  tags = { Name = "Severity Check Lambda" }
}

resource "aws_cloudwatch_log_group" "lambda_severity" {
  name              = "/aws/lambda/${aws_lambda_function.severity_check.function_name}"
  retention_in_days = var.cloudwatch_logs_retention_days
  skip_destroy      = true

  lifecycle {
    ignore_changes = [name]
  }
}

# DynamoDB stream → Severity Check Lambda
# Only fires when SAST worker writes status = "sast_complete"
resource "aws_lambda_event_source_mapping" "severity_check" {
  event_source_arn  = aws_dynamodb_table.scans.stream_arn
  function_name     = aws_lambda_function.severity_check.arn
  starting_position = "LATEST"
  batch_size        = 1

  filter_criteria {
    filter {
      pattern = jsonencode({
        dynamodb = {
          NewImage = {
            status = { S = ["sast_complete"] }
          }
        }
      })
    }
  }
}

# ── RESULTS LAMBDA (Lambda 2) ─────────────────────────────────────
# Triggered by DynamoDB stream when overall_status = "complete" or "failed"
# Posts GitHub PR comment + status check
# Fires SNS on HIGH findings

resource "aws_lambda_function" "results" {
  function_name    = "${var.project_name}-results"
  role             = data.aws_iam_role.lab_role.arn
  handler          = "results/index.handler"
  runtime          = "nodejs18.x"
  timeout          = 30
  memory_size      = 512

  filename         = data.archive_file.lambdas.output_path
  source_code_hash = data.archive_file.lambdas.output_base64sha256

  reserved_concurrent_executions = 50

  dead_letter_config {
    target_arn = aws_sqs_queue.lambda_dlq.arn
  }

  environment {
    variables = {
      DYNAMODB_TABLE = aws_dynamodb_table.scans.name
      S3_BUCKET      = local.reports_bucket
      SNS_TOPIC_ARN  = aws_sns_topic.alerts.arn
    }
  }

  tags = { Name = "Results Lambda" }
}

resource "aws_cloudwatch_log_group" "lambda_results" {
  name              = "/aws/lambda/${aws_lambda_function.results.function_name}"
  retention_in_days = var.cloudwatch_logs_retention_days
  skip_destroy      = true

  lifecycle {
    ignore_changes = [name]
  }
}

resource "aws_vpc_endpoint" "ecs" {
  vpc_id              = aws_vpc.main.id
  service_name        = "com.amazonaws.${var.aws_region}.ecs"
  vpc_endpoint_type   = "Interface"
  subnet_ids          = [aws_subnet.private.id]
  security_group_ids  = [aws_security_group.vpc_endpoints.id]
  private_dns_enabled = true

  tags = { Name = "${var.project_name}-ecs-endpoint" }
}

# DynamoDB stream → Results Lambda
# Only fires when overall_status = "complete" or "failed"
resource "aws_lambda_event_source_mapping" "results" {
  event_source_arn  = aws_dynamodb_table.scans.stream_arn
  function_name     = aws_lambda_function.results.arn
  starting_position = "LATEST"
  batch_size        = 1

  filter_criteria {
    filter {
      pattern = jsonencode({
        dynamodb = {
          NewImage = {
            overall_status = { S = ["complete", "failed"] }
          }
        }
      })
    }
  }
}

# ── CLOUDWATCH ALARMS ─────────────────────────────────────────────

resource "aws_cloudwatch_metric_alarm" "lambda_trigger_throttles" {
  alarm_name          = "${var.project_name}-lambda-trigger-throttles"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "Throttles"
  namespace           = "AWS/Lambda"
  period              = 60
  statistic           = "Sum"
  threshold           = 1
  alarm_description   = "Trigger Lambda throttled — increase reserved_concurrent_executions"
  alarm_actions       = [aws_sns_topic.alerts.arn]

  dimensions = {
    FunctionName = aws_lambda_function.trigger.function_name
  }
}

resource "aws_cloudwatch_metric_alarm" "lambda_results_throttles" {
  alarm_name          = "${var.project_name}-lambda-results-throttles"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "Throttles"
  namespace           = "AWS/Lambda"
  period              = 60
  statistic           = "Sum"
  threshold           = 1
  alarm_description   = "Results Lambda throttled — increase reserved_concurrent_executions"
  alarm_actions       = [aws_sns_topic.alerts.arn]

  dimensions = {
    FunctionName = aws_lambda_function.results.function_name
  }
}

resource "aws_cloudwatch_metric_alarm" "lambda_dlq_not_empty" {
  alarm_name          = "${var.project_name}-lambda-dlq-not-empty"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateNumberOfMessagesVisible"
  namespace           = "AWS/SQS"
  period              = 60
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Lambda DLQ has messages — invocations failing"
  alarm_actions       = [aws_sns_topic.alerts.arn]

  dimensions = {
    QueueName = aws_sqs_queue.lambda_dlq.name
  }
}
