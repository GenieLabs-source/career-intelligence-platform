variable "project_name" {
  description = "Short project identifier used in the state bucket name."
  type        = string
  default     = "starity"
}

variable "aws_region" {
  description = "AWS region for the Terraform state bucket."
  type        = string
  default     = "us-east-1"
}
