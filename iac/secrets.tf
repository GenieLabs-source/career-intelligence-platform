resource "random_password" "auth_session" {
  length  = 64
  special = false
}

resource "random_password" "internal_service" {
  length  = 64
  special = false
}

resource "random_password" "voice_session" {
  length  = 64
  special = false
}

resource "random_password" "voice_bridge" {
  length  = 64
  special = false
}

resource "random_password" "cloudfront_origin" {
  length  = 48
  special = false
}

resource "aws_secretsmanager_secret" "internal" {
  name                    = "${local.name}/internal"
  description             = "Generated application-to-application secrets"
  recovery_window_in_days = 7
}
resource "aws_secretsmanager_secret_version" "internal" {
  secret_id = aws_secretsmanager_secret.internal.id
  secret_string = jsonencode({
    AUTH_SESSION_SECRET          = random_password.auth_session.result
    BRAIN_INTERNAL_SHARED_SECRET = random_password.internal_service.result
    VOICE_SESSION_SHARED_SECRET  = random_password.voice_session.result
    BRIDGE_SHARED_SECRET         = random_password.voice_bridge.result
  })
}

# Populate this secret out of band before deploy_services is enabled.
resource "aws_secretsmanager_secret" "application" {
  name                    = "${local.name}/providers"
  description             = "AI, search, voice, billing, and messaging provider credentials"
  recovery_window_in_days = 7
}
