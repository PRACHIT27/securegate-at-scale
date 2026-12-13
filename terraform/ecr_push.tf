# ── ECR IMAGE BUILD AND PUSH ─────────────────────────────────────
# Uses --password flag instead of --password-stdin
# --password-stdin fails on Windows Docker Desktop with Learner Lab tokens

locals {
  ecr_base = "${data.aws_caller_identity.current.account_id}.dkr.ecr.${var.aws_region}.amazonaws.com"
}

resource "null_resource" "push_sast_image" {
  triggers = {
    worker_hash     = filesha256("${path.module}/../containers/sast-worker/worker.js")
    scanner_hash    = filesha256("${path.module}/../containers/sast-worker/scanner.js")
    dockerfile_hash = filesha256("${path.module}/../containers/sast-worker/Dockerfile")
  }

  provisioner "local-exec" {
    interpreter = ["PowerShell", "-Command"]
    command     = <<-EOT
      $password = & 'C:\Program Files\Amazon\AWSCLIV2\aws.exe' ecr get-login-password --region ${var.aws_region}
      & 'C:\Program Files\Docker\Docker\resources\bin\docker.exe' login --username AWS --password $password ${local.ecr_base}
      & 'C:\Program Files\Docker\Docker\resources\bin\docker.exe' build -t ${aws_ecr_repository.sast_scanner.repository_url}:latest ${path.module}/../containers/sast-worker
      & 'C:\Program Files\Docker\Docker\resources\bin\docker.exe' push ${aws_ecr_repository.sast_scanner.repository_url}:latest
    EOT
  }

  depends_on = [aws_ecr_repository.sast_scanner]
}

resource "null_resource" "push_pentest_image" {
  triggers = {
    worker_hash     = filesha256("${path.module}/../containers/pentest-worker/worker.js")
    tester_hash     = filesha256("${path.module}/../containers/pentest-worker/tester.js")
    dockerfile_hash = filesha256("${path.module}/../containers/pentest-worker/Dockerfile")
  }

  provisioner "local-exec" {
    interpreter = ["PowerShell", "-Command"]
    command     = <<-EOT
      $password = & 'C:\Program Files\Amazon\AWSCLIV2\aws.exe' ecr get-login-password --region ${var.aws_region}
      & 'C:\Program Files\Docker\Docker\resources\bin\docker.exe' login --username AWS --password $password ${local.ecr_base}
      & 'C:\Program Files\Docker\Docker\resources\bin\docker.exe' build -t ${aws_ecr_repository.pentest_worker.repository_url}:latest ${path.module}/../containers/pentest-worker
      & 'C:\Program Files\Docker\Docker\resources\bin\docker.exe' push ${aws_ecr_repository.pentest_worker.repository_url}:latest
    EOT
  }

  depends_on = [aws_ecr_repository.pentest_worker]
}
