terraform {
  required_version = ">= 1.10.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
    neo4jaura = {
      source  = "neo4j-labs/neo4jaura"
      version = "~> 1.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.9"
    }
  }

  backend "s3" {
    bucket  = "starity-tfstate-849076101268-ap-south-1"
    key     = "starity/production/terraform.tfstate"
    region  = "ap-south-1"
    encrypt = true
  }
}
