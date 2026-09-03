resource "random_id" "bucket_suffix" {
  byte_length = 4
}

resource "aws_s3_bucket" "frontend" {
  bucket        = "${local.name}-frontend-${random_id.bucket_suffix.hex}"
  force_destroy = var.force_delete_non_database_resources
}

resource "aws_s3_bucket_public_access_block" "frontend" {
  bucket = aws_s3_bucket.frontend.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "frontend" {
  bucket = aws_s3_bucket.frontend.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "frontend" {
  bucket = aws_s3_bucket.frontend.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "frontend" {
  bucket = aws_s3_bucket.frontend.id

  rule {
    id     = "expire-old-versions"
    status = "Enabled"

    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 30
    }
  }

  depends_on = [aws_s3_bucket_versioning.frontend]
}

locals {
  frontend_source_directory = "${path.module}/../ui"
  frontend_excluded_files = toset([
    "Dockerfile",
    "nginx.conf",
    "serve.py",
  ])
  frontend_files = {
    for file in fileset(local.frontend_source_directory, "**") :
    file => file
    if !contains(local.frontend_excluded_files, file)
    && !startswith(file, "__pycache__/")
    && !endswith(file, ".pyc")
    && !endswith(file, ".DS_Store")
  }
  frontend_content_types = {
    css   = "text/css; charset=utf-8"
    gif   = "image/gif"
    html  = "text/html; charset=utf-8"
    ico   = "image/x-icon"
    jpeg  = "image/jpeg"
    jpg   = "image/jpeg"
    js    = "application/javascript; charset=utf-8"
    json  = "application/json; charset=utf-8"
    mp4   = "video/mp4"
    png   = "image/png"
    svg   = "image/svg+xml"
    ttf   = "font/ttf"
    txt   = "text/plain; charset=utf-8"
    webp  = "image/webp"
    woff  = "font/woff"
    woff2 = "font/woff2"
  }
}

resource "aws_s3_object" "frontend" {
  for_each = local.frontend_files

  bucket       = aws_s3_bucket.frontend.id
  key          = each.key
  source       = "${local.frontend_source_directory}/${each.value}"
  source_hash  = filemd5("${local.frontend_source_directory}/${each.value}")
  content_type = lookup(local.frontend_content_types, lower(reverse(split(".", each.key))[0]), "application/octet-stream")
  # Frontend filenames are stable rather than content-addressed, so every
  # object must revalidate after a deployment.
  cache_control = "no-cache"
}

resource "aws_s3_bucket" "documents" {
  bucket        = "${local.name}-documents-${random_id.bucket_suffix.hex}"
  force_destroy = var.force_delete_non_database_resources
}

resource "aws_s3_bucket_public_access_block" "documents" {
  bucket = aws_s3_bucket.documents.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "documents" {
  bucket = aws_s3_bucket.documents.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_cors_configuration" "documents" {
  bucket = aws_s3_bucket.documents.id

  cors_rule {
    allowed_headers = ["Content-Type"]
    allowed_methods = ["GET", "HEAD", "PUT"]
    allowed_origins = [local.frontend_url]
    expose_headers  = ["ETag"]
    max_age_seconds = 3600
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "documents" {
  bucket = aws_s3_bucket.documents.id

  rule {
    id     = "abort-incomplete-uploads"
    status = "Enabled"

    filter {}

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}
