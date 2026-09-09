locals {
  name = substr("${var.project_name}-${var.environment}", 0, 28)

  common_tags = {
    Application = var.project_name
    Environment = var.environment
    ManagedBy   = "Terraform"
  }

  services = {
    brain-api = {
      container_name = "brain-api"
      port           = 8000
      health_path    = "/health"
      path_prefix    = "/api/brain"
      route_header   = "brain"
      discovery_name = "brain-api"
      command = [
        "/bin/sh",
        "-c",
        "export POSTGRES_DSN=\"postgresql+asyncpg://$${POSTGRES_USER}:$${POSTGRES_PASSWORD}@$${POSTGRES_HOST}:$${POSTGRES_PORT}/$${POSTGRES_DB}?sslmode=require\"; exec uvicorn brain_api.main:app --host 0.0.0.0 --port 8000 --workers 1",
      ]
    }
    career-dna = {
      container_name = "career-dna"
      port           = 8001
      health_path    = "/health"
      path_prefix    = "/api/career-dna"
      route_header   = "career-dna"
      discovery_name = "career-dna"
      command = [
        "/bin/sh",
        "-c",
        "export POSTGRES_DSN=\"postgresql+asyncpg://$${POSTGRES_USER}:$${POSTGRES_PASSWORD}@$${POSTGRES_HOST}:$${POSTGRES_PORT}/$${POSTGRES_DB}?sslmode=require\"; exec uvicorn career_dna_service.main:app --host 0.0.0.0 --port 8001 --workers 1",
      ]
    }
    voice-agent = {
      container_name = "voice-agent"
      port           = 8002
      health_path    = "/health"
      path_prefix    = "/api/voice"
      route_header   = "voice"
      discovery_name = "voice-agent"
      command = [
        "uvicorn",
        "voice_agent_service.main:app",
        "--host",
        "0.0.0.0",
        "--port",
        "8002",
        "--workers",
        "2",
      ]
    }
  }

  enabled_services = {
    for name, service in local.services :
    name => service if name != "voice-agent" || var.enable_voice_service
  }

  frontend_url          = var.domain_name != null ? "https://${var.domain_name}" : "https://${aws_cloudfront_distribution.app.domain_name}"
  backend_origin_domain = var.domain_name != null ? "origin.${var.domain_name}" : aws_lb.backend.dns_name

  application_secret_keys = {
    brain-api = [
      "LLM_API_KEY",
      "ANTHROPIC_API_KEY",
      "OPENAI_API_KEY",
      "SERPAPI_KEY",
      "ELEVENLABS_API_KEY",
      "ELEVENLABS_AGENT_ID",
      # brain_api/billing/razorpay_client.py reads these from the environment and
      # reports billing as unconfigured without them, so checkout could not work
      # while they were absent from the task definition. Every key listed here
      # must already exist in the application secret: ECS kills a task whose
      # valueFrom cannot be resolved.
      "RAZORPAY_KEY_ID",
      "RAZORPAY_KEY_SECRET",
      "RAZORPAY_WEBHOOK_SECRET",
      # The inbound WhatsApp webhook reads these from the environment. Holding
      # them in the application secret is not enough on its own: only the keys
      # listed here are injected, so without this the verification handshake
      # compared Meta's token against an empty string and answered 403.
      "WHATSAPP_PHONE_NUMBER_ID",
      "WHATSAPP_ACCESS_TOKEN",
      "WHATSAPP_VERIFY_TOKEN",
      "WHATSAPP_APP_SECRET",
    ]
    career-dna = [
      "LLM_API_KEY",
      "ANTHROPIC_API_KEY",
      "OPENAI_API_KEY",
      "SERPAPI_KEY",
    ]
    voice-agent = [
      "ELEVENLABS_API_KEY",
      "ELEVENLABS_AGENT_ID",
    ]
  }
}

# check "production_auth_configuration" {
#   assert {
#     condition     = !var.deploy_services || var.environment != "production" || trimspace(var.google_client_id) != ""
#     error_message = "google_client_id must be set before production ECS services are enabled."
#   }
# }

check "custom_domain_configuration" {
  assert {
    condition     = (var.domain_name == null) == (var.route53_zone_id == null)
    error_message = "domain_name and route53_zone_id must either both be set or both be null."
  }
}

check "neo4j_configuration" {
  assert {
    condition = (
      !var.deploy_services ||
      !var.create_auradb ||
      trimspace(var.neo4j_aura_project_id) != ""
    )
    error_message = "neo4j_aura_project_id must be set when Terraform creates AuraDB."
  }
}
