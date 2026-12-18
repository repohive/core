variable "aws_region" {
  type    = string
  default = "us-east-1"
}

variable "environment" {
  type    = string
  default = "production"
}

variable "vpc_cidr" {
  type    = string
  default = "10.42.0.0/16"
}

variable "db_instance_class" {
  type    = string
  default = "db.t4g.medium"
}

variable "db_username" {
  type    = string
  default = "repohive"
}

variable "api_image" {
  type    = string
  default = "ghcr.io/imtusharsingh/repohive-api:latest"
}

variable "worker_image" {
  type    = string
  default = "ghcr.io/imtusharsingh/repohive-worker:latest"
}

variable "sandbox_image" {
  type    = string
  default = "ghcr.io/imtusharsingh/repohive-sandbox:latest"
}
