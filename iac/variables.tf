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

variable "account_reactivation_enabled" {
  description = "Allow a deleted Google identity to create a fresh account after the epoch-aware backend rollout is fully stable."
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
  description = "Optional comma-separated allowlist of Google Workspace domains. Setting it also disables email/password sign-in."
  type        = string
  default     = ""
}

variable "auth_password_enabled" {
  description = "Offer email/password sign-up and sign-in beside Google sign-in."
  type        = bool
  default     = true
}

variable "ai_provider" {
  description = "Generation adapter selected by the application (for example anthropic, openai, or openrouter)."
  type        = string
  default     = "anthropic"

  validation {
    condition = contains(
      ["anthropic", "openai", "openrouter", "openai_compatible", "ollama", "local"],
      lower(trimspace(var.ai_provider)),
    )
    error_message = "ai_provider must select a built-in generation adapter."
  }
}

variable "ai_base_url" {
  description = "Optional generation API base URL. Leave empty to use the selected provider's built-in endpoint."
  type        = string
  default     = ""
}

variable "ai_timeout_seconds" {
  description = "Generation request timeout in seconds."
  type        = number
  default     = 60

  validation {
    condition     = var.ai_timeout_seconds >= 1
    error_message = "ai_timeout_seconds must be at least 1."
  }
}

variable "ai_max_invocation_cost_usd" {
  description = "Maximum estimated cost accepted for one audited AI invocation."
  type        = number
  default     = 1

  validation {
    condition     = var.ai_max_invocation_cost_usd > 0
    error_message = "ai_max_invocation_cost_usd must be positive."
  }
}

variable "ai_max_retries" {
  description = "Maximum retries for provider responses known not to have been billed."
  type        = number
  default     = 2

  validation {
    condition     = var.ai_max_retries >= 0 && var.ai_max_retries <= 10 && floor(var.ai_max_retries) == var.ai_max_retries
    error_message = "ai_max_retries must be a whole number between 0 and 10."
  }
}

variable "ai_retry_base_seconds" {
  description = "Initial delay for generation retries."
  type        = number
  default     = 0.25

  validation {
    condition     = var.ai_retry_base_seconds >= 0
    error_message = "ai_retry_base_seconds cannot be negative."
  }
}

variable "ai_retry_max_seconds" {
  description = "Maximum delay for generation retries."
  type        = number
  default     = 2

  validation {
    condition     = var.ai_retry_max_seconds >= var.ai_retry_base_seconds
    error_message = "ai_retry_max_seconds must be at least ai_retry_base_seconds."
  }
}

variable "ai_max_tokens_field" {
  description = "Optional OpenAI-compatible max-token field override. Empty lets the adapter choose."
  type        = string
  default     = ""

  validation {
    condition     = trimspace(var.ai_max_tokens_field) == "" || contains(["max_tokens", "max_completion_tokens"], trimspace(var.ai_max_tokens_field))
    error_message = "ai_max_tokens_field must be empty, max_tokens, or max_completion_tokens."
  }
}

variable "ai_instruction_role" {
  description = "Optional OpenAI-compatible instruction role override. Empty lets the adapter choose."
  type        = string
  default     = ""

  validation {
    condition     = trimspace(var.ai_instruction_role) == "" || contains(["system", "developer"], trimspace(var.ai_instruction_role))
    error_message = "ai_instruction_role must be empty, system, or developer."
  }
}

variable "ai_input_cost_per_million" {
  description = "Fallback generation input cost in USD per million tokens for models absent from ai_model_pricing."
  type        = number
  default     = 3

  validation {
    condition     = var.ai_input_cost_per_million >= 0
    error_message = "ai_input_cost_per_million cannot be negative."
  }
}

variable "ai_output_cost_per_million" {
  description = "Fallback generation output cost in USD per million tokens for models absent from ai_model_pricing."
  type        = number
  default     = 3

  validation {
    condition     = var.ai_output_cost_per_million >= 0
    error_message = "ai_output_cost_per_million cannot be negative."
  }
}

variable "ai_model_pricing" {
  description = "Exact input/output rates in USD per million tokens, keyed by configured model slug."
  type = map(object({
    input  = number
    output = number
  }))
  default = {}

  validation {
    condition = alltrue([
      for pricing in values(var.ai_model_pricing) :
      pricing.input >= 0 && pricing.output >= 0
    ])
    error_message = "ai_model_pricing rates cannot be negative."
  }
}

variable "ai_model_extraction" {
  description = "Model slug for resume extraction. Extraction emits roughly two output tokens per input character, so it needs a larger output ceiling than the other triage-tier work; an empty value falls back to ai_model_triage."
  type        = string
  default     = ""
}

variable "ai_model_extraction_reasoning" {
  description = "Model slug for the resume sections that need reasoning rather than transcription (experience, achievements, skills). Empty reads the whole resume on ai_model_extraction in one call; a different slug splits extraction into two calls and routes those sections here."
  type        = string
  default     = ""
}

variable "ai_model_triage" {
  description = "Low-latency model slug used for triage, extraction, audit, behavioral analysis, and job generation."
  type        = string
  default     = "claude-haiku-4-5-20251001"

  validation {
    condition     = trimspace(var.ai_model_triage) != ""
    error_message = "ai_model_triage cannot be empty."
  }
}

variable "ai_model_reasoning" {
  description = "General reasoning model slug used for coaching, matching, synthesis, and recruiter work."
  type        = string
  default     = "claude-sonnet-4-6"

  validation {
    condition     = trimspace(var.ai_model_reasoning) != ""
    error_message = "ai_model_reasoning cannot be empty."
  }
}

variable "ai_model_frontier" {
  description = "Frontier model slug used for Career DNA discovery."
  type        = string
  default     = "claude-opus-4-8"

  validation {
    condition     = trimspace(var.ai_model_frontier) != ""
    error_message = "ai_model_frontier cannot be empty."
  }
}

variable "openrouter_http_referer" {
  description = "Optional OpenRouter HTTP-Referer attribution URL. Empty uses the deployed frontend URL."
  type        = string
  default     = ""
}

variable "openrouter_app_title" {
  description = "OpenRouter X-OpenRouter-Title attribution header."
  type        = string
  default     = "Starity Career Intelligence"
}

variable "openrouter_data_collection" {
  description = "OpenRouter upstream data collection policy. deny excludes providers that may retain data for training."
  type        = string
  default     = "deny"

  validation {
    condition     = contains(["allow", "deny"], lower(trimspace(var.openrouter_data_collection)))
    error_message = "openrouter_data_collection must be allow or deny."
  }
}

variable "openrouter_zdr" {
  description = "Restrict OpenRouter generation requests to Zero Data Retention endpoints."
  type        = bool
  default     = true
}

variable "openrouter_provider_order" {
  description = "Optional ordered OpenRouter provider slug preference. Empty lets OpenRouter route normally."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for provider in var.openrouter_provider_order : trimspace(provider) != ""])
    error_message = "openrouter_provider_order cannot contain empty provider slugs."
  }
}

variable "openrouter_allow_fallbacks" {
  description = "Allow OpenRouter to try another eligible endpoint when the preferred endpoint is unavailable."
  type        = bool
  default     = true
}

variable "openrouter_require_parameters" {
  description = "Require OpenRouter to route only to endpoints advertising every requested parameter. Leave false for broad cross-model compatibility."
  type        = bool
  default     = false
}

variable "embedding_provider" {
  description = "Embedding adapter selected by the application."
  type        = string
  default     = "openai"

  validation {
    condition = contains(
      ["openai", "openrouter", "openai_compatible", "ollama", "local"],
      lower(trimspace(var.embedding_provider)),
    )
    error_message = "embedding_provider must select a built-in embedding adapter."
  }
}

variable "embedding_base_url" {
  description = "Optional embedding API base URL. Leave empty to use the selected provider's built-in endpoint."
  type        = string
  default     = ""
}

variable "embedding_model" {
  description = "Embedding model slug."
  type        = string
  default     = "text-embedding-3-large"

  validation {
    condition     = trimspace(var.embedding_model) != ""
    error_message = "embedding_model cannot be empty."
  }
}

variable "embedding_dimensions" {
  description = "Embedding vector dimensions; must match the provisioned Neo4j vector indexes."
  type        = number
  default     = 1536

  validation {
    condition     = var.embedding_dimensions > 0 && floor(var.embedding_dimensions) == var.embedding_dimensions
    error_message = "embedding_dimensions must be a positive whole number."
  }
}

variable "embedding_timeout_seconds" {
  description = "Embedding request timeout in seconds."
  type        = number
  default     = 15

  validation {
    condition     = var.embedding_timeout_seconds >= 1
    error_message = "embedding_timeout_seconds must be at least 1."
  }
}

variable "embedding_input_cost_per_million" {
  description = "Embedding input cost in USD per million tokens."
  type        = number
  default     = 0.13

  validation {
    condition     = var.embedding_input_cost_per_million >= 0
    error_message = "embedding_input_cost_per_million cannot be negative."
  }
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

variable "whatsapp_template_config_json" {
  description = "Approved Meta template language, named/positional format, and parameter mappings. Empty keeps dispatch fail-closed."
  type        = string
  default     = "{}"

  validation {
    condition     = can(jsondecode(var.whatsapp_template_config_json)) && can(tomap(jsondecode(var.whatsapp_template_config_json)))
    error_message = "whatsapp_template_config_json must be a JSON object."
  }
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
