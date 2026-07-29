data "aws_iam_policy_document" "ecs_task_assume_role" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "ecs_execution" {
  for_each = local.enabled_services

  name               = "${local.name}-${each.key}-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_task_assume_role.json
}

resource "aws_iam_role_policy_attachment" "ecs_execution" {
  for_each = local.enabled_services

  role       = aws_iam_role.ecs_execution[each.key].name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

locals {
  execution_secret_arns = {
    brain-api = [
      aws_rds_cluster.main.master_user_secret[0].secret_arn,
      aws_secretsmanager_secret.internal.arn,
      aws_secretsmanager_secret.application.arn,
    ]
    career-dna = [
      aws_rds_cluster.main.master_user_secret[0].secret_arn,
      aws_secretsmanager_secret.internal.arn,
      aws_secretsmanager_secret.application.arn,
      local.neo4j_secret_arn,
    ]
    voice-agent = [
      aws_secretsmanager_secret.internal.arn,
      aws_secretsmanager_secret.application.arn,
    ]
  }
}

data "aws_iam_policy_document" "ecs_execution_secrets" {
  for_each = local.enabled_services

  statement {
    sid       = "ReadRuntimeSecrets"
    effect    = "Allow"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = local.execution_secret_arns[each.key]
  }
}

resource "aws_iam_role_policy" "ecs_execution_secrets" {
  for_each = local.enabled_services

  name   = "read-runtime-secrets"
  role   = aws_iam_role.ecs_execution[each.key].id
  policy = data.aws_iam_policy_document.ecs_execution_secrets[each.key].json
}

resource "aws_iam_role" "ecs_task" {
  for_each = local.enabled_services

  name               = "${local.name}-${each.key}-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_task_assume_role.json
}

data "aws_iam_policy_document" "ecs_task" {
  statement {
    sid    = "ListDocumentBucket"
    effect = "Allow"
    actions = [
      "s3:ListBucket",
    ]
    resources = [aws_s3_bucket.documents.arn]
  }

  statement {
    sid    = "ManageDocumentObjects"
    effect = "Allow"
    actions = [
      "s3:AbortMultipartUpload",
      "s3:DeleteObject",
      "s3:GetObject",
      "s3:ListMultipartUploadParts",
      "s3:PutObject",
    ]
    resources = ["${aws_s3_bucket.documents.arn}/*"]
  }
}

resource "aws_iam_role_policy" "ecs_task" {
  name   = "document-storage"
  role   = aws_iam_role.ecs_task["brain-api"].id
  policy = data.aws_iam_policy_document.ecs_task.json
}

data "aws_iam_policy_document" "scheduler_assume_role" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "scheduler" {
  name               = "${local.name}-scheduler"
  assume_role_policy = data.aws_iam_policy_document.scheduler_assume_role.json
}

data "aws_iam_policy_document" "scheduler" {
  statement {
    sid       = "RunApplicationTasks"
    effect    = "Allow"
    actions   = ["ecs:RunTask"]
    resources = [for definition in aws_ecs_task_definition.service : definition.arn]

    condition {
      test     = "ArnEquals"
      variable = "ecs:cluster"
      values   = [aws_ecs_cluster.main.arn]
    }
  }

  statement {
    sid     = "PassApplicationRoles"
    effect  = "Allow"
    actions = ["iam:PassRole"]
    resources = concat(
      [for role in aws_iam_role.ecs_execution : role.arn],
      [for role in aws_iam_role.ecs_task : role.arn],
    )
  }
}

resource "aws_iam_role_policy" "scheduler" {
  name   = "run-ecs-tasks"
  role   = aws_iam_role.scheduler.id
  policy = data.aws_iam_policy_document.scheduler.json
}
