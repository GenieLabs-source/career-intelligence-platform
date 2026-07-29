resource "aws_elasticache_serverless_cache" "main" {
  engine = "valkey"
  name   = "${local.name}-valkey"

  description        = "Shared cache and session store for ${local.name}"
  security_group_ids = [aws_security_group.valkey.id]
  subnet_ids         = aws_subnet.private[*].id

  cache_usage_limits {
    data_storage {
      maximum = 1
      unit    = "GB"
    }

    ecpu_per_second {
      maximum = 1000
    }
  }

  daily_snapshot_time      = "02:00"
  snapshot_retention_limit = 1
}
