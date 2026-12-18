data "aws_availability_zones" "available" {
  state = "available"
}

resource "aws_vpc" "main" {
  cidr_block           = var.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true
  tags                 = { Name = "repohive-${var.environment}-vpc" }
}

resource "aws_subnet" "private" {
  count             = 2
  vpc_id            = aws_vpc.main.id
  cidr_block        = cidrsubnet(var.vpc_cidr, 4, count.index)
  availability_zone = data.aws_availability_zones.available.names[count.index]
  tags              = { Name = "repohive-${var.environment}-private-${count.index}" }
}

resource "aws_security_group" "rds" {
  name        = "repohive-${var.environment}-rds"
  description = "PostgreSQL ingress only from control-plane tasks"
  vpc_id      = aws_vpc.main.id
}

resource "aws_security_group" "sandbox" {
  name        = "repohive-${var.environment}-sandbox"
  description = "Zero-credential sandbox tasks with restricted egress"
  vpc_id      = aws_vpc.main.id

  egress {
    description = "HTTPS egress for package registry proxy / allowlist"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
}
