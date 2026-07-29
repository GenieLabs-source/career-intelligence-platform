output "frontend_url" {
  description = "Public application URL."
  value       = local.frontend_url
}

output "cloudfront_distribution_id" {
  description = "CloudFront distribution ID used for cache invalidations."
  value       = aws_cloudfront_distribution.app.id
}

output "frontend_bucket_name" {
  description = "Private S3 bucket containing the static UI."
  value       = aws_s3_bucket.frontend.id
}

output "document_bucket_name" {
  description = "Private application document bucket."
  value       = aws_s3_bucket.documents.id
}

output "ecr_repository_urls" {
  description = "ECR repository URL for each backend service."
  value = {
    for name, repository in aws_ecr_repository.service :
    name => repository.repository_url
  }
}

output "ecs_cluster_name" {
  description = "Shared ECS cluster name."
  value       = aws_ecs_cluster.main.name
}

output "application_secret_arn" {
  description = "Populate this secret with the provider keys documented in README.md."
  value       = aws_secretsmanager_secret.application.arn
}

output "database_secret_arn" {
  description = "RDS-managed Aurora master-user secret."
  value       = aws_rds_cluster.main.master_user_secret[0].secret_arn
}

output "neo4j_secret_arn" {
  description = "Secrets Manager secret injected into the Career DNA service."
  value       = local.neo4j_secret_arn
}

output "aurora_writer_endpoint" {
  description = "Private Aurora writer endpoint."
  value       = aws_rds_cluster.main.endpoint
}

output "valkey_endpoint" {
  description = "Private TLS Valkey endpoint."
  value       = "${aws_elasticache_serverless_cache.main.endpoint[0].address}:${aws_elasticache_serverless_cache.main.endpoint[0].port}"
}

output "neo4j_connection_url" {
  description = "AuraDB connection URL when AuraDB is created by this stack."
  value       = var.create_auradb ? neo4jaura_instance.main[0].connection_url : null
}

output "google_oauth_authorized_origin" {
  description = "Add this origin to the Google OAuth web client."
  value       = local.frontend_url
}

output "alarm_topic_arn" {
  description = "SNS topic used by CloudWatch alarms."
  value       = aws_sns_topic.alarms.arn
}
