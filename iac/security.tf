resource "aws_security_group" "alb" {
  name        = "${local.name}-alb"
  description = "CloudFront-only ingress to the public application load balancer"
  vpc_id      = aws_vpc.main.id

  tags = {
    Name = "${local.name}-alb"
  }
}

resource "aws_vpc_security_group_ingress_rule" "alb_from_cloudfront" {
  security_group_id = aws_security_group.alb.id
  description       = "HTTP from the AWS-managed CloudFront origin-facing network"
  prefix_list_id    = data.aws_ec2_managed_prefix_list.cloudfront_origin_facing.id
  from_port         = var.domain_name == null ? 80 : 443
  to_port           = var.domain_name == null ? 80 : 443
  ip_protocol       = "tcp"
}

resource "aws_security_group" "ecs" {
  name        = "${local.name}-ecs"
  description = "Backend Fargate tasks"
  vpc_id      = aws_vpc.main.id

  tags = {
    Name = "${local.name}-ecs"
  }
}

resource "aws_vpc_security_group_ingress_rule" "ecs_from_alb" {
  for_each = local.enabled_services

  security_group_id            = aws_security_group.ecs.id
  description                  = "${each.key} traffic from the ALB"
  referenced_security_group_id = aws_security_group.alb.id
  from_port                    = each.value.port
  to_port                      = each.value.port
  ip_protocol                  = "tcp"
}

resource "aws_vpc_security_group_ingress_rule" "ecs_service_discovery" {
  for_each = local.enabled_services

  security_group_id            = aws_security_group.ecs.id
  description                  = "${each.key} traffic between ECS tasks"
  referenced_security_group_id = aws_security_group.ecs.id
  from_port                    = each.value.port
  to_port                      = each.value.port
  ip_protocol                  = "tcp"
}

resource "aws_vpc_security_group_egress_rule" "alb_to_ecs" {
  for_each = local.enabled_services

  security_group_id            = aws_security_group.alb.id
  description                  = "${each.key} target traffic"
  referenced_security_group_id = aws_security_group.ecs.id
  from_port                    = each.value.port
  to_port                      = each.value.port
  ip_protocol                  = "tcp"
}

resource "aws_vpc_security_group_egress_rule" "ecs_https" {
  security_group_id = aws_security_group.ecs.id
  description       = "HTTPS egress through the NAT gateway"
  cidr_ipv4         = "0.0.0.0/0"
  from_port         = 443
  to_port           = 443
  ip_protocol       = "tcp"
}

resource "aws_vpc_security_group_egress_rule" "ecs_neo4j_bolt" {
  security_group_id = aws_security_group.ecs.id
  description       = "Encrypted Neo4j Aura Bolt traffic"
  cidr_ipv4         = "0.0.0.0/0"
  from_port         = 7687
  to_port           = 7687
  ip_protocol       = "tcp"
}

resource "aws_security_group" "aurora" {
  name        = "${local.name}-aurora"
  description = "Aurora PostgreSQL"
  vpc_id      = aws_vpc.main.id

  tags = {
    Name = "${local.name}-aurora"
  }
}

resource "aws_vpc_security_group_ingress_rule" "aurora_from_ecs" {
  security_group_id            = aws_security_group.aurora.id
  description                  = "PostgreSQL from ECS tasks"
  referenced_security_group_id = aws_security_group.ecs.id
  from_port                    = 5432
  to_port                      = 5432
  ip_protocol                  = "tcp"
}

resource "aws_vpc_security_group_egress_rule" "ecs_to_aurora" {
  security_group_id            = aws_security_group.ecs.id
  description                  = "PostgreSQL to Aurora"
  referenced_security_group_id = aws_security_group.aurora.id
  from_port                    = 5432
  to_port                      = 5432
  ip_protocol                  = "tcp"
}

resource "aws_security_group" "valkey" {
  name        = "${local.name}-valkey"
  description = "ElastiCache Serverless for Valkey"
  vpc_id      = aws_vpc.main.id

  tags = {
    Name = "${local.name}-valkey"
  }
}

resource "aws_vpc_security_group_ingress_rule" "valkey_from_ecs" {
  security_group_id            = aws_security_group.valkey.id
  description                  = "TLS Valkey traffic from ECS tasks"
  referenced_security_group_id = aws_security_group.ecs.id
  from_port                    = 6379
  to_port                      = 6379
  ip_protocol                  = "tcp"
}

resource "aws_vpc_security_group_egress_rule" "ecs_to_valkey" {
  security_group_id            = aws_security_group.ecs.id
  description                  = "TLS traffic to Valkey"
  referenced_security_group_id = aws_security_group.valkey.id
  from_port                    = 6379
  to_port                      = 6379
  ip_protocol                  = "tcp"
}

resource "aws_vpc_security_group_egress_rule" "ecs_service_discovery" {
  for_each = local.enabled_services

  security_group_id            = aws_security_group.ecs.id
  description                  = "${each.key} traffic between ECS tasks"
  referenced_security_group_id = aws_security_group.ecs.id
  from_port                    = each.value.port
  to_port                      = each.value.port
  ip_protocol                  = "tcp"
}
