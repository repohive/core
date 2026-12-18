resource "aws_db_subnet_group" "postgres" {
  name       = "repohive-${var.environment}-db-subnets"
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_db_instance" "postgres" {
  identifier             = "repohive-${var.environment}"
  engine                 = "postgres"
  engine_version         = "16.4"
  instance_class         = var.db_instance_class
  allocated_storage      = 50
  storage_encrypted      = true
  db_name                = "repohive"
  username               = var.db_username
  manage_master_user_password = true
  db_subnet_group_name   = aws_db_subnet_group.postgres.name
  vpc_security_group_ids = [aws_security_group.rds.id]
  multi_az               = var.environment == "production"
  skip_final_snapshot    = var.environment != "production"
}
