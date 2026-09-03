resource "aws_lb" "backend" {
  name               = "${local.name}-backend"
  internal           = false
  load_balancer_type = "application"
  security_groups    = [aws_security_group.alb.id]
  subnets            = aws_subnet.public[*].id

  drop_invalid_header_fields = true
  enable_deletion_protection = false
  idle_timeout               = 300

  tags = {
    Name = "${local.name}-backend"
  }
}

resource "aws_lb_target_group" "service" {
  for_each = local.enabled_services

  name        = substr("${local.name}-${each.value.route_header}", 0, 32)
  port        = each.value.port
  protocol    = "HTTP"
  target_type = "ip"
  vpc_id      = aws_vpc.main.id

  deregistration_delay = 30

  health_check {
    enabled             = true
    path                = each.value.health_path
    port                = "traffic-port"
    protocol            = "HTTP"
    matcher             = "200"
    interval            = 30
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

resource "aws_lb_listener" "http" {
  count = var.domain_name == null ? 1 : 0

  load_balancer_arn = aws_lb.backend.arn
  port              = 80
  protocol          = "HTTP"

  default_action {
    type = "fixed-response"

    fixed_response {
      content_type = "application/json"
      message_body = "{\"detail\":\"forbidden\"}"
      status_code  = "403"
    }
  }
}

resource "aws_lb_listener" "https" {
  count = var.domain_name == null ? 0 : 1

  load_balancer_arn = aws_lb.backend.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = aws_acm_certificate_validation.backend[0].certificate_arn

  default_action {
    type = "fixed-response"

    fixed_response {
      content_type = "application/json"
      message_body = "{\"detail\":\"forbidden\"}"
      status_code  = "403"
    }
  }
}

locals {
  backend_listener_arn = var.domain_name == null ? aws_lb_listener.http[0].arn : aws_lb_listener.https[0].arn
}

resource "aws_lb_listener_rule" "service" {
  for_each = local.enabled_services

  listener_arn = local.backend_listener_arn
  priority = {
    brain-api   = 10
    career-dna  = 20
    voice-agent = 30
  }[each.key]

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.service[each.key].arn
  }

  condition {
    http_header {
      http_header_name = "X-Starity-Origin"
      values           = [random_password.cloudfront_origin.result]
    }
  }

  condition {
    http_header {
      http_header_name = "X-Starity-Service"
      values           = [each.value.route_header]
    }
  }
}
