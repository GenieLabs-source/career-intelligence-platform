variable "project_name" {
  description = "Short project identifier used in resource names."
  type        = string
  default     = "starity"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,20}$", var.project_name))
    error_message = "project_name must start with a letter and contain only lowercase letters, numbers, and hyphens."
  }
}

variable "environment" {
  description = "Deployment environment name."
  type        = string
  default     = "production"

  validation {
    condition     = contains(["development", "staging", "production"], var.environment)
    error_message = "environment must be development, staging, or production."
  }
}

variable "aws_region" {
  description = "AWS region for the application stack."
  type        = string
  default     = "us-east-1"
}

variable "vpc_cidr" {
  description = "CIDR block for the application VPC."
  type        = string
  default     = "10.40.0.0/16"
}

variable "deploy_services" {
  description = "Create ECS services after application images and provider secrets are ready."
  type        = bool
  default     = false
}

variable "enable_voice_service" {
  description = "Run the voice-agent ECS service."
  type        = bool
  default     = false
}

variable "ecr_repository_urls" {
  description = "Pre-created ECR repository URLs for each backend service."
  type        = map(string)

  validation {
    condition = alltrue([
      for service in ["brain-api", "career-dna", "voice-agent"] :
      contains(keys(var.ecr_repository_urls), service) && trimspace(var.ecr_repository_urls[service]) != ""
    ])
    error_message = "ecr_repository_urls must contain non-empty brain-api, career-dna, and voice-agent entries."
  }
}

variable "image_tags" {
  description = "Immutable ECR image tags deployed by each ECS service."
  type        = map(string)
  default = {
    brain-api   = "latest"
    career-dna  = "latest"
    voice-agent = "latest"
  }

  validation {
    condition = alltrue([
      for service in ["brain-api", "career-dna", "voice-agent"] :
      contains(keys(var.image_tags), service) && trimspace(var.image_tags[service]) != ""
    ])
    error_message = "image_tags must contain non-empty brain-api, career-dna, and voice-agent entries."
  }
}

variable "ecs_cpu" {
  description = "Fargate CPU units per backend task. 512 equals 0.5 vCPU."
  type        = number
  default     = 512
}

variable "ecs_memory" {
  description = "Fargate memory in MiB per backend task."
  type        = number
  default     = 1024
}

variable "ecs_desired_count" {
  description = "Initial task count per enabled ECS service."
  type        = number
  default     = 1
}

variable "enable_ecs_autoscaling" {
  description = "Enable CPU target tracking. Keep false until process-local state and the in-process scraper are addressed."
  type        = bool
  default     = false
}

variable "enable_container_insights" {
  description = "Enable paid ECS Container Insights metrics in addition to standard ECS metrics."
  type        = bool
  default     = false
}

variable "ecs_max_capacity" {
  description = "Maximum task count for each service when autoscaling is enabled."
  type        = map(number)
  default = {
    brain-api   = 3
    career-dna  = 1
    voice-agent = 3
  }
}

variable "aurora_min_acu" {
  description = "Minimum Aurora Serverless v2 capacity."
  type        = number
  default     = 0.5

  validation {
    condition     = var.aurora_min_acu >= 0 && var.aurora_min_acu <= var.aurora_max_acu
    error_message = "aurora_min_acu must be non-negative and no greater than aurora_max_acu."
  }
}

variable "aurora_max_acu" {
  description = "Maximum Aurora Serverless v2 capacity."
  type        = number
  default     = 4
}

variable "database_name" {
  description = "Initial Aurora PostgreSQL database name."
  type        = string
  default     = "starity"
}

variable "database_username" {
  description = "Aurora master username. The password is managed by RDS in Secrets Manager."
  type        = string
  default     = "starity_admin"
}

variable "database_password" {
  description = "Aurora master password. Stored in tfvars (gitignored) — no auto-rotation."
  type        = string
  sensitive   = true
}

variable "database_deletion_protection" {
  description = "Protect the Aurora cluster from accidental deletion."
  type        = bool
  default     = true
}

variable "database_final_snapshot_on_destroy" {
  description = "Create a final Aurora snapshot when deletion protection has been intentionally disabled."
  type        = bool
  default     = true
}

variable "create_auradb" {
  description = "Provision Neo4j AuraDB through the Neo4j Labs Terraform provider."
  type        = bool
  default     = true
}

variable "neo4j_aura_project_id" {
  description = "Neo4j Aura project ID. Required when create_auradb is true."
  type        = string
  default     = ""
}

variable "neo4j_region" {
  description = "AuraDB AWS region. Null places AuraDB in aws_region."
  type        = string
  default     = null
  nullable    = true
}

variable "existing_neo4j_secret_arn" {
  description = "Secrets Manager ARN containing username, password, and uri when AuraDB is managed outside this stack."
  type        = string
  default     = null
  nullable    = true
}

variable "google_client_id" {
  description = "Google OAuth web client ID. Required before production ECS services are enabled."
  type        = string
  default     = ""
}

variable "auth_allowed_google_domains" {
  description = "Optional comma-separated allowlist of Google Workspace domains."
  type        = string
  default     = ""
}

variable "ai_provider" {
  description = "Primary AI provider understood by the application."
  type        = string
  default     = "anthropic"
}

variable "embedding_provider" {
  description = "Embedding provider understood by the application."
  type        = string
  default     = "openai"
}

variable "domain_name" {
  description = "Optional application hostname, for example app.example.com."
  type        = string
  default     = null
  nullable    = true
}

variable "route53_zone_id" {
  description = "Route 53 hosted zone ID for domain_name. Leave null to use the CloudFront hostname."
  type        = string
  default     = null
  nullable    = true
}

variable "alarm_email" {
  description = "Optional email address for CloudWatch alarm notifications."
  type        = string
  default     = ""
}

variable "budget_alert_email" {
  description = "Optional email address for AWS budget notifications."
  type        = string
  default     = ""
}

variable "monthly_budget_usd" {
  description = "Monthly AWS budget target in USD. Neo4j direct billing may not be included."
  type        = number
  default     = 350
}

variable "log_retention_days" {
  description = "CloudWatch application log retention."
  type        = number
  default     = 7
}

variable "scheduled_tasks" {
  description = "Optional EventBridge Scheduler one-off ECS tasks. Defaults are present but disabled."
  type = map(object({
    service             = string
    schedule_expression = string
    command             = list(string)
    enabled             = optional(bool, false)
  }))
  default = {
    career-job-scrape = {
      service             = "career-dna"
      schedule_expression = "rate(1 hour)"
      command = [
        "python",
        "-c",
        "import asyncio; from career_dna_service.job_scraper.run_scrape import run_pipeline; print(asyncio.run(run_pipeline()))",
      ]
      enabled = false
    }
    coaching-followups = {
      service             = "brain-api"
      schedule_expression = "rate(15 minutes)"
      command = [
        "python",
        "-c",
        "import asyncio; from brain_api.coaching.scheduler import run_due_followups; print(asyncio.run(run_due_followups()))",
      ]
      enabled = false
    }
    object-deletion-sweeps = {
      service             = "brain-api"
      schedule_expression = "rate(5 minutes)"
      command = [
        "python",
        "-c",
        "import asyncio; from brain_api.storage.deletion import process_due_sweeps; print(asyncio.run(process_due_sweeps()))",
      ]
      enabled = false
    }
  }

  validation {
    condition = alltrue([
      for task in values(var.scheduled_tasks) :
      contains(["brain-api", "career-dna", "voice-agent"], task.service)
    ])
    error_message = "Each scheduled task service must be brain-api, career-dna, or voice-agent."
  }
}

variable "enable_scheduled_tasks" {
  description = "Create EventBridge Scheduler resources. Individual schedules also need enabled=true."
  type        = bool
  default     = false
}

variable "force_delete_non_database_resources" {
  description = "Allow Terraform to delete non-empty application buckets and ECR repositories."
  type        = bool
  default     = false
}
