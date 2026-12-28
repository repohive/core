data "aws_iam_policy_document" "ecs_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "control_plane" {
  name               = "repohive-${var.environment}-control-plane"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

data "aws_iam_policy_document" "control_plane_secrets" {
  statement {
    actions = ["secretsmanager:GetSecretValue"]
    resources = [
      aws_secretsmanager_secret.github_app.arn,
      aws_secretsmanager_secret.llm_keys.arn,
      aws_secretsmanager_secret.stripe.arn,
    ]
  }
  statement {
    actions   = ["ecs:RunTask"]
    resources = [aws_ecs_task_definition.sandbox.arn]
    condition {
      test     = "ArnEquals"
      variable = "ecs:cluster"
      values   = [aws_ecs_cluster.main.arn]
    }
  }
  statement {
    actions   = ["ecs:StopTask", "ecs:DescribeTasks"]
    resources = ["arn:aws:ecs:*:*:task/${aws_ecs_cluster.main.name}/*"]
    condition {
      test     = "ArnEquals"
      variable = "ecs:cluster"
      values   = [aws_ecs_cluster.main.arn]
    }
  }
}

resource "aws_iam_role_policy" "control_plane_secrets" {
  name   = "repohive-control-plane-policy"
  role   = aws_iam_role.control_plane.id
  policy = data.aws_iam_policy_document.control_plane_secrets.json
}

# Zero-privilege role for agent sandboxes: NO Secrets Manager, NO DB, NO GitHub access.
resource "aws_iam_role" "sandbox_task" {
  name               = "repohive-${var.environment}-sandbox-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}
