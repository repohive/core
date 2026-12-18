resource "aws_secretsmanager_secret" "github_app" {
  name = "repohive/${var.environment}/github-app"
}

resource "aws_secretsmanager_secret" "llm_keys" {
  name = "repohive/${var.environment}/llm-keys"
}

resource "aws_secretsmanager_secret" "stripe" {
  name = "repohive/${var.environment}/stripe"
}
