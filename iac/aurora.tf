resource "random_id" "database_final_snapshot" {
  byte_length = 4
}

resource "aws_db_subnet_group" "aurora" {
  name       = "${local.name}-aurora"
  subnet_ids = aws_subnet.private[*].id

  tags = {
    Name = "${local.name}-aurora"
  }
}

resource "aws_rds_cluster" "main" {
  cluster_identifier = "${local.name}-postgres"
  engine             = "aurora-postgresql"
  engine_mode        = "provisioned"

  database_name   = var.database_name
  master_username = var.database_username
  master_password = var.database_password

  storage_encrypted = true

  db_subnet_group_name   = aws_db_subnet_group.aurora.name
  vpc_security_group_ids = [aws_security_group.aurora.id]
  availability_zones     = slice(data.aws_availability_zones.available.names, 0, 2)

  serverlessv2_scaling_configuration {
    min_capacity = var.aurora_min_acu
    max_capacity = var.aurora_max_acu
  }

  backup_retention_period      = 7
  preferred_backup_window      = "03:00-04:00"
  preferred_maintenance_window = "sun:04:00-sun:05:00"
  enabled_cloudwatch_logs_exports = [
    "postgresql",
  ]

  apply_immediately   = true
  deletion_protection = var.database_deletion_protection
  skip_final_snapshot = !var.database_final_snapshot_on_destroy
  final_snapshot_identifier = var.database_final_snapshot_on_destroy ? (
    "${local.name}-final-${random_id.database_final_snapshot.hex}"
  ) : null

  copy_tags_to_snapshot = true

  lifecycle {
    ignore_changes = all
  }
}

resource "aws_rds_cluster_instance" "writer" {
  identifier         = "${local.name}-postgres-writer"
  cluster_identifier = aws_rds_cluster.main.id
  instance_class     = "db.serverless"
  engine             = aws_rds_cluster.main.engine
  engine_version     = aws_rds_cluster.main.engine_version

  db_subnet_group_name       = aws_db_subnet_group.aurora.name
  publicly_accessible        = false
  auto_minor_version_upgrade = true
}
