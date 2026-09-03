locals {
  active_scheduled_tasks = var.enable_scheduled_tasks ? {
    for name, task in var.scheduled_tasks :
    name => task if contains(keys(local.enabled_services), task.service)
  } : {}
}

resource "aws_scheduler_schedule_group" "application" {
  name = local.name
}

resource "aws_scheduler_schedule" "application" {
  for_each = local.active_scheduled_tasks

  name       = each.key
  group_name = aws_scheduler_schedule_group.application.name
  state      = each.value.enabled ? "ENABLED" : "DISABLED"

  schedule_expression = each.value.schedule_expression

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_ecs_cluster.main.arn
    role_arn = aws_iam_role.scheduler.arn

    ecs_parameters {
      task_definition_arn = aws_ecs_task_definition.service[each.value.service].arn
      launch_type         = "FARGATE"
      platform_version    = "LATEST"
      task_count          = 1

      network_configuration {
        assign_public_ip = false
        security_groups  = [aws_security_group.ecs.id]
        subnets          = aws_subnet.private[*].id
      }
    }

    input = jsonencode({
      containerOverrides = [
        {
          name    = local.services[each.value.service].container_name
          command = each.value.command
        }
      ]
    })

    retry_policy {
      maximum_event_age_in_seconds = 3600
      maximum_retry_attempts       = 2
    }
  }
}
