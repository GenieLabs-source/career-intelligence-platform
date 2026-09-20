resource "aws_ecs_cluster" "main" {
  name = local.name

  setting {
    name  = "containerInsights"
    value = var.enable_container_insights ? "enabled" : "disabled"
  }
}

resource "aws_ecs_cluster_capacity_providers" "main" {
  cluster_name = aws_ecs_cluster.main.name

  capacity_providers = [
    "FARGATE",
    "FARGATE_SPOT",
  ]

  default_capacity_provider_strategy {
    capacity_provider = "FARGATE"
    base              = 1
    weight            = 1
  }
}

resource "aws_cloudwatch_log_group" "service" {
  for_each = local.enabled_services

  name              = "/ecs/${local.name}/${each.key}"
  retention_in_days = var.log_retention_days
}

resource "aws_service_discovery_service" "service" {
  for_each = local.enabled_services

  name = each.value.discovery_name

  dns_config {
    namespace_id = aws_service_discovery_private_dns_namespace.internal.id

    dns_records {
      ttl  = 10
      type = "A"
    }

    routing_policy = "MULTIVALUE"
  }

  health_check_custom_config {}

  # AWS no longer returns HealthCheckCustomConfig (its only field,
  # FailureThreshold, is deprecated), so every refresh reads the block back as
  # absent and plans to add it — and that attribute is ForceNew. The live
  # services are type DNS_HTTP, which is only possible when the custom health
  # check config is present, so this is a provider read-back gap rather than
  # real drift. Replacing would require deregistering the ECS tasks to free the
  # Cloud Map service, i.e. downtime to rebuild something identical.
  lifecycle {
    ignore_changes = [health_check_custom_config]
  }
}

locals {
  redis_url = "rediss://${aws_elasticache_serverless_cache.main.endpoint[0].address}:${aws_elasticache_serverless_cache.main.endpoint[0].port}/0"

  # Provider/model configuration is intentionally defined once and shared by
  # Brain and Career DNA. LLM_API_KEY is injected separately from Secrets
  # Manager; every value below is safe, non-secret deployment configuration.
  ai_environment = [
    {
      name  = "AI_PROVIDER"
      value = lower(trimspace(var.ai_provider))
    },
    {
      name  = "AI_BASE_URL"
      value = trimspace(var.ai_base_url)
    },
    {
      name  = "AI_TIMEOUT_SECONDS"
      value = tostring(var.ai_timeout_seconds)
    },
    {
      name  = "AI_MAX_INVOCATION_COST_USD"
      value = tostring(var.ai_max_invocation_cost_usd)
    },
    {
      name  = "AI_MAX_RETRIES"
      value = tostring(var.ai_max_retries)
    },
    {
      name  = "AI_RETRY_BASE_SECONDS"
      value = tostring(var.ai_retry_base_seconds)
    },
    {
      name  = "AI_RETRY_MAX_SECONDS"
      value = tostring(var.ai_retry_max_seconds)
    },
    {
      name  = "AI_MAX_TOKENS_FIELD"
      value = trimspace(var.ai_max_tokens_field)
    },
    {
      name  = "AI_INSTRUCTION_ROLE"
      value = trimspace(var.ai_instruction_role)
    },
    {
      name  = "AI_INPUT_COST_PER_MILLION"
      value = tostring(var.ai_input_cost_per_million)
    },
    {
      name  = "AI_OUTPUT_COST_PER_MILLION"
      value = tostring(var.ai_output_cost_per_million)
    },
    {
      name  = "AI_MODEL_PRICING_JSON"
      value = jsonencode(var.ai_model_pricing)
    },
    {
      name  = "AI_MODEL_DEFAULT"
      value = var.ai_model_reasoning
    },
    {
      name  = "AI_MODEL_TRIAGE"
      value = var.ai_model_triage
    },
    {
      name  = "AI_MODEL_REASONING"
      value = var.ai_model_reasoning
    },
    {
      name  = "AI_MODEL_FRONTIER"
      value = var.ai_model_frontier
    },
    {
      name  = "AI_MODEL_EXTRACTION"
      value = var.ai_model_extraction != "" ? var.ai_model_extraction : var.ai_model_triage
    },
    {
      name  = "AI_MODEL_EXTRACTION_REASONING"
      value = var.ai_model_extraction_reasoning
    },
    {
      name  = "AI_MODEL_MATCHING"
      value = var.ai_model_reasoning
    },
    {
      name  = "AI_MODEL_SYNTHESIS"
      value = var.ai_model_reasoning
    },
    {
      name  = "AI_MODEL_AUDIT"
      value = var.ai_model_triage
    },
    {
      name  = "AI_MODEL_RECRUITER"
      value = var.ai_model_reasoning
    },
    {
      name  = "AI_MODEL_DISCOVERY"
      value = var.ai_model_frontier
    },
    {
      name  = "AI_MODEL_BEHAVIORAL"
      value = var.ai_model_triage
    },
    {
      name  = "AI_MODEL_JOB_GENERATION"
      value = var.ai_model_triage
    },
    {
      name  = "OPENROUTER_HTTP_REFERER"
      value = trimspace(var.openrouter_http_referer) != "" ? trimspace(var.openrouter_http_referer) : local.frontend_url
    },
    {
      name  = "OPENROUTER_APP_TITLE"
      value = var.openrouter_app_title
    },
    {
      name  = "OPENROUTER_DATA_COLLECTION"
      value = lower(trimspace(var.openrouter_data_collection))
    },
    {
      name  = "OPENROUTER_ZDR"
      value = tostring(var.openrouter_zdr)
    },
    {
      name  = "OPENROUTER_PROVIDER_ORDER"
      value = join(",", var.openrouter_provider_order)
    },
    {
      name  = "OPENROUTER_ALLOW_FALLBACKS"
      value = tostring(var.openrouter_allow_fallbacks)
    },
    {
      name  = "OPENROUTER_REQUIRE_PARAMETERS"
      value = tostring(var.openrouter_require_parameters)
    },
    {
      name  = "EMBEDDING_PROVIDER"
      value = lower(trimspace(var.embedding_provider))
    },
    {
      name  = "EMBEDDING_BASE_URL"
      value = trimspace(var.embedding_base_url)
    },
    {
      name  = "EMBEDDING_MODEL"
      value = var.embedding_model
    },
    {
      name  = "EMBEDDING_DIMENSIONS"
      value = tostring(var.embedding_dimensions)
    },
    {
      name  = "EMBEDDING_TIMEOUT_SECONDS"
      value = tostring(var.embedding_timeout_seconds)
    },
    {
      name  = "EMBEDDING_INPUT_COST_PER_MILLION"
      value = tostring(var.embedding_input_cost_per_million)
    },
    {
      name  = "NEO4J_VECTOR_DIMENSIONS"
      value = tostring(var.embedding_dimensions)
    },
  ]

  common_environment = concat([
    {
      name  = "AWS_DEFAULT_REGION"
      value = var.aws_region
    },
    {
      name  = "AWS_REGION"
      value = var.aws_region
    },
    {
      name  = "BRAIN_ENV"
      value = var.environment
    },
    {
      name  = "POSTGRES_HOST"
      value = aws_rds_cluster.main.endpoint
    },
    {
      name  = "POSTGRES_PORT"
      value = tostring(aws_rds_cluster.main.port)
    },
    {
      name  = "POSTGRES_DB"
      value = var.database_name
    },
    {
      name  = "PGSSLMODE"
      value = "require"
    },
    {
      name  = "REDIS_URL"
      value = local.redis_url
    },
    ], local.ai_environment, [
    {
      name  = "GOOGLE_CLIENT_ID"
      value = var.google_client_id
    },
    {
      name  = "AUTH_ALLOWED_GOOGLE_DOMAINS"
      value = var.auth_allowed_google_domains
    },
    {
      name  = "AUTH_PASSWORD_ENABLED"
      value = tostring(var.auth_password_enabled)
    },
    {
      # CloudFront appends the viewer address to X-Forwarded-For and the ALB
      # appends CloudFront's, so the viewer is the second entry from the
      # right. Brain's login rate limiter keys on it.
      name  = "AUTH_TRUSTED_PROXY_HOPS"
      value = "2"
    },
    {
      name  = "AUTH_REQUIRED"
      value = "true"
    },
    {
      name  = "AUTH_COOKIE_SECURE"
      value = "true"
    },
    {
      name  = "CORS_ALLOWED_ORIGINS"
      value = local.frontend_url
    },
    {
      name  = "PYTHONDONTWRITEBYTECODE"
      value = "1"
    },
    {
      name  = "PYTHONUNBUFFERED"
      value = "1"
    },
  ])

  service_environment = {
    brain-api = concat(local.common_environment, [
      {
        name  = "ACCOUNT_REACTIVATION_ENABLED"
        value = tostring(var.account_reactivation_enabled)
      },
      {
        name  = "WHATSAPP_PROVIDER"
        value = "meta_whatsapp"
      },
      {
        # The adapter's own fallback is v21.0; pin the version the webhook and
        # the send path were built against rather than drifting with it.
        name  = "WHATSAPP_API_VERSION"
        value = "v25.0"
      },
      {
        name  = "CAREER_DNA_SERVICE_URL"
        value = "http://career-dna.${aws_service_discovery_private_dns_namespace.internal.name}:8001"
      },
      {
        name  = "VOICE_AGENT_SERVICE_URL"
        value = "http://voice-agent.${aws_service_discovery_private_dns_namespace.internal.name}:8002"
      },
      {
        name  = "POSTGRES_MIGRATIONS_DIR"
        value = "/app/infra/postgres/migrations"
      },
      {
        name  = "FOLLOWUP_SCHEDULER_ENABLED"
        value = "false"
      },
      {
        name  = "FOLLOWUP_SCHEDULER_INTERVAL_MIN"
        value = "15"
      },
      {
        name  = "WHATSAPP_REMINDER_INTERVAL_MIN"
        value = "60"
      },
      {
        # Keep activation off until the Meta token and approved template
        # parameter mappings are available.
        name  = "WHATSAPP_REMINDER_SCHEDULER_ENABLED"
        value = "false"
      },
      {
        # Until the approved Meta parameter names are supplied, template
        # dispatch remains fail-closed even though hourly discovery is active.
        name  = "WHATSAPP_TEMPLATE_CONFIG_JSON"
        value = var.whatsapp_template_config_json
      },
      {
        name  = "STORAGE_PROVIDER"
        value = "r2"
      },
      {
        name  = "R2_BUCKET"
        value = aws_s3_bucket.documents.id
      },
      {
        name  = "R2_ENDPOINT"
        value = "https://s3.${var.aws_region}.amazonaws.com"
      },
      {
        name  = "R2_REGION"
        value = var.aws_region
      },
      {
        name  = "R2_USE_DEFAULT_CREDENTIAL_CHAIN"
        value = "true"
      },
      {
        name  = "PRESIGNED_UPLOAD_TTL_SECONDS"
        value = "900"
      },
    ])
    career-dna = concat(local.common_environment, [
      {
        name  = "BRAIN_API_URL"
        value = "http://brain-api.${aws_service_discovery_private_dns_namespace.internal.name}:8000"
      },
      {
        name  = "CAREER_DNA_ENV"
        value = var.environment
      },
      {
        name  = "NEO4J_SCHEMA_PATH"
        value = "/app/infra/neo4j/init.cypher"
      },
      {
        name  = "ENABLE_DEMO_JOBS"
        value = "false"
      },
      {
        # Three concurrent extraction reads instead of one; the wall time of an
        # upload is the largest group rather than the whole schema.
        name  = "RESUME_EXTRACTION_PARALLEL"
        value = "true"
      },
    ])
    voice-agent = [
      {
        name  = "BRAIN_ENV"
        value = var.environment
      },
      {
        name  = "BRAIN_API_URL"
        value = "http://brain-api.${aws_service_discovery_private_dns_namespace.internal.name}:8000"
      },
      {
        name  = "CAREER_DNA_SERVICE_URL"
        value = "http://career-dna.${aws_service_discovery_private_dns_namespace.internal.name}:8001"
      },
      {
        name  = "VOICE_PROVIDER"
        value = "elevenlabs"
      },
      {
        name  = "VOICE_CORS_ALLOWED_ORIGINS"
        value = local.frontend_url
      },
      {
        name  = "REDIS_URL"
        value = local.redis_url
      },
      {
        name  = "PYTHONDONTWRITEBYTECODE"
        value = "1"
      },
      {
        name  = "PYTHONUNBUFFERED"
        value = "1"
      },
    ]
  }

  database_secrets = [
    {
      name      = "POSTGRES_USER"
      valueFrom = "${aws_secretsmanager_secret.database.arn}:username::"
    },
    {
      name      = "POSTGRES_PASSWORD"
      valueFrom = "${aws_secretsmanager_secret.database.arn}:password::"
    },
  ]

  internal_secret_keys = {
    brain-api = [
      "AUTH_SESSION_SECRET",
      "BRAIN_INTERNAL_SHARED_SECRET",
      "VOICE_SESSION_SHARED_SECRET",
    ]
    career-dna = [
      "AUTH_SESSION_SECRET",
      "BRAIN_INTERNAL_SHARED_SECRET",
    ]
    voice-agent = [
      "BRAIN_INTERNAL_SHARED_SECRET",
      "VOICE_SESSION_SHARED_SECRET",
      "BRIDGE_SHARED_SECRET",
    ]
  }

  service_secrets = {
    for service in keys(local.enabled_services) :
    service => concat(
      contains(["brain-api", "career-dna"], service) ? local.database_secrets : [],
      [
        for key in local.internal_secret_keys[service] : {
          name      = key
          valueFrom = "${aws_secretsmanager_secret.internal.arn}:${key}::"
        }
      ],
      [
        for key in local.application_secret_keys[service] : {
          name      = key
          valueFrom = "${aws_secretsmanager_secret.application.arn}:${key}::"
        }
      ],
      service == "career-dna" ? [
        {
          name      = "NEO4J_URI"
          valueFrom = "${local.neo4j_secret_arn}:uri::"
        },
        {
          name      = "NEO4J_USER"
          valueFrom = "${local.neo4j_secret_arn}:username::"
        },
        {
          name      = "NEO4J_PASSWORD"
          valueFrom = "${local.neo4j_secret_arn}:password::"
        },
      ] : [],
    )
  }
}

resource "aws_ecs_task_definition" "service" {
  for_each = local.enabled_services

  # Keep superseded revisions ACTIVE so a failed rollout can be reverted
  # immediately. ECS task definitions are immutable and intentionally retained.
  skip_destroy = true

  family                   = "${local.name}-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = tostring(var.ecs_cpu)
  memory                   = tostring(var.ecs_memory)
  execution_role_arn       = aws_iam_role.ecs_execution[each.key].arn
  task_role_arn            = aws_iam_role.ecs_task[each.key].arn

  runtime_platform {
    cpu_architecture        = "X86_64"
    operating_system_family = "LINUX"
  }

  container_definitions = jsonencode([
    {
      name      = each.value.container_name
      image     = "${var.ecr_repository_urls[each.key]}:${var.image_tags[each.key]}"
      essential = true
      command   = each.value.command

      portMappings = [
        {
          name          = each.key
          containerPort = each.value.port
          hostPort      = each.value.port
          protocol      = "tcp"
          appProtocol   = "http"
        }
      ]

      environment = local.service_environment[each.key]
      secrets     = local.service_secrets[each.key]

      healthCheck = {
        command = [
          "CMD-SHELL",
          "python -c \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:${each.value.port}${each.value.health_path}', timeout=3)\" || exit 1",
        ]
        interval    = 30
        timeout     = 5
        retries     = 3
        startPeriod = 60
      }

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.service[each.key].name
          awslogs-region        = var.aws_region
          awslogs-stream-prefix = each.key
        }
      }

      stopTimeout = 30
    }
  ])
}

resource "aws_ecs_service" "service" {
  for_each = var.deploy_services ? local.enabled_services : {}

  name            = each.key
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.service[each.key].arn
  desired_count   = var.ecs_desired_count
  launch_type     = "FARGATE"

  platform_version                   = "LATEST"
  health_check_grace_period_seconds  = 120
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200
  propagate_tags                     = "SERVICE"

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    assign_public_ip = false
    security_groups  = [aws_security_group.ecs.id]
    subnets          = aws_subnet.private[*].id
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.service[each.key].arn
    container_name   = each.value.container_name
    container_port   = each.value.port
  }

  service_registries {
    registry_arn = aws_service_discovery_service.service[each.key].arn
  }

  lifecycle {
    # CI owns the running task-definition revision. Terraform still creates the
    # initial service, but later applies must not roll a verified CI deployment
    # back to the revision recorded in state.
    ignore_changes = [desired_count, task_definition]

    # precondition {
    #   condition     = var.environment != "production" || trimspace(var.google_client_id) != ""
    #   error_message = "google_client_id must be set before production ECS services are created."
    # }
  }

  depends_on = [
    aws_ecs_cluster_capacity_providers.main,
    aws_iam_role_policy.ecs_execution_secrets,
    aws_lb_listener_rule.service,
  ]
}

resource "aws_appautoscaling_target" "ecs" {
  for_each = var.deploy_services && var.enable_ecs_autoscaling ? local.enabled_services : {}

  max_capacity       = lookup(var.ecs_max_capacity, each.key, 1)
  min_capacity       = var.ecs_desired_count
  resource_id        = "service/${aws_ecs_cluster.main.name}/${aws_ecs_service.service[each.key].name}"
  scalable_dimension = "ecs:service:DesiredCount"
  service_namespace  = "ecs"

  lifecycle {
    precondition {
      condition     = lookup(var.ecs_max_capacity, each.key, 1) >= var.ecs_desired_count
      error_message = "ecs_max_capacity must be at least ecs_desired_count for every autoscaled service."
    }
  }
}

resource "aws_appautoscaling_policy" "ecs_cpu" {
  for_each = aws_appautoscaling_target.ecs

  name               = "${local.name}-${each.key}-cpu"
  policy_type        = "TargetTrackingScaling"
  resource_id        = each.value.resource_id
  scalable_dimension = each.value.scalable_dimension
  service_namespace  = each.value.service_namespace

  target_tracking_scaling_policy_configuration {
    target_value       = 65
    scale_in_cooldown  = 300
    scale_out_cooldown = 60

    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }
  }
}
