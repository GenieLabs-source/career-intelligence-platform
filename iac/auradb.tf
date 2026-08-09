resource "neo4jaura_instance" "main" {
  count = var.create_auradb ? 1 : 0

  name           = "${local.name}-graph"
  cloud_provider = "aws"
  region         = coalesce(var.neo4j_region, var.aws_region)
  memory         = "1GB"
  storage        = "2GB"
  type           = "professional-db"
  version        = "5"
  status         = "running"
  project_id     = var.neo4j_aura_project_id

  lifecycle {
    precondition {
      condition     = trimspace(var.neo4j_aura_project_id) != ""
      error_message = "neo4j_aura_project_id must be set when create_auradb is true."
    }
  }
}

resource "aws_secretsmanager_secret" "neo4j" {
  count = var.create_auradb ? 1 : 0

  name                    = "${local.name}/neo4j"
  description             = "Neo4j AuraDB application credentials"
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret_version" "neo4j" {
  count = var.create_auradb ? 1 : 0

  secret_id = aws_secretsmanager_secret.neo4j[0].id
  secret_string = jsonencode({
    uri      = neo4jaura_instance.main[0].connection_url
    username = neo4jaura_instance.main[0].username
    password = neo4jaura_instance.main[0].password
  })

  lifecycle {
    ignore_changes = [secret_string]
  }
}

resource "aws_secretsmanager_secret" "neo4j_external" {
  count = !var.create_auradb && var.existing_neo4j_secret_arn == null ? 1 : 0

  name                    = "${local.name}/neo4j"
  description             = "Externally managed Neo4j credentials: username, password, and uri"
  recovery_window_in_days = 7
}

locals {
  neo4j_secret_arn = var.create_auradb ? aws_secretsmanager_secret.neo4j[0].arn : (
    var.existing_neo4j_secret_arn != null
    ? var.existing_neo4j_secret_arn
    : aws_secretsmanager_secret.neo4j_external[0].arn
  )
}
