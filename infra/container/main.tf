terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region = var.aws_region
}

# ── default VPC / subnets (parity: cheap, no NAT; tasks get public IPs) ────────

data "aws_vpc" "default" {
  default = true
}

data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }
}

# ── ECR ───────────────────────────────────────────────────────────────────────

resource "aws_ecr_repository" "ota" {
  name                 = "fleetlyx-ota-container"
  image_tag_mutability = "MUTABLE"
  force_delete         = true # clean teardown for the experiment
}

# ── DynamoDB (its own table so the two stacks stay independent) ────────────────

resource "aws_dynamodb_table" "audit" {
  name         = "OTAAuditContainer"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "vehicleId"
  range_key    = "timestamp"

  attribute {
    name = "vehicleId"
    type = "S"
  }
  attribute {
    name = "timestamp"
    type = "S"
  }
}

# ── CloudWatch log group ───────────────────────────────────────────────────────

resource "aws_cloudwatch_log_group" "ota" {
  name              = "/ecs/fleetlyx-ota-container"
  retention_in_days = 14
}

# ── IAM ─────────────────────────────────────────────────────────────────────────

data "aws_iam_policy_document" "ecs_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

# execution role — pulls image, writes logs (EMF metrics ride the log stream)
resource "aws_iam_role" "execution" {
  name               = "fleetlyx-ota-container-exec"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy_attachment" "exec" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

# task role — app's runtime perms (DynamoDB audit writes), mirrors Lambda's
resource "aws_iam_role" "task" {
  name               = "fleetlyx-ota-container-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy" "task_dynamo" {
  name = "dynamo-crud"
  role = aws_iam_role.task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = [
        "dynamodb:GetItem",
        "dynamodb:PutItem",
        "dynamodb:UpdateItem",
        "dynamodb:DeleteItem",
        "dynamodb:Query",
        "dynamodb:Scan",
      ]
      Resource = aws_dynamodb_table.audit.arn
    }]
  })
}

# ── Security groups ─────────────────────────────────────────────────────────────

resource "aws_security_group" "alb" {
  name   = "fleetlyx-ota-alb-sg"
  vpc_id = data.aws_vpc.default.id

  ingress {
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "task" {
  name   = "fleetlyx-ota-task-sg"
  vpc_id = data.aws_vpc.default.id

  ingress {
    from_port       = 8080
    to_port         = 8080
    protocol        = "tcp"
    security_groups = [aws_security_group.alb.id]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

# ── ALB ───────────────────────────────────────────────────────────────────────

resource "aws_lb" "ota" {
  name               = "fleetlyx-ota-alb"
  load_balancer_type = "application"
  security_groups    = [aws_security_group.alb.id]
  subnets            = data.aws_subnets.default.ids
}

resource "aws_lb_target_group" "ota" {
  name        = "fleetlyx-ota-tg"
  port        = 8080
  protocol    = "HTTP"
  vpc_id      = data.aws_vpc.default.id
  target_type = "ip"

  health_check {
    path                = "/health"
    matcher             = "200"
    interval            = 15
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.ota.arn
  port              = 80
  protocol          = "HTTP"

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.ota.arn
  }
}

# ── ECS Fargate ─────────────────────────────────────────────────────────────────

resource "aws_ecs_cluster" "ota" {
  name = "fleetlyx-ota-cluster"
}

resource "aws_ecs_task_definition" "ota" {
  family                   = "fleetlyx-ota-container"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  # cpu                      = "256" # 0.25 vCPU  (Lambda arm used 256 MB / proportional CPU)
  # memory                   = "512" # Fargate minimum for 0.25 vCPU
  cpu                = "1024" # 1 vCPU — 0.25 vCPU starved gunicorn (4w×2t) and tripped ALB health checks under burst
  memory             = "2048" # valid Fargate pairing for 1 vCPU
  execution_role_arn = aws_iam_role.execution.arn
  task_role_arn      = aws_iam_role.task.arn

  container_definitions = jsonencode([{
    name      = "ota"
    image     = "${aws_ecr_repository.ota.repository_url}:${var.image_tag}"
    essential = true
    portMappings = [{
      containerPort = 8080
      protocol      = "tcp"
    }]
    environment = [
      { name = "TABLE_NAME", value = aws_dynamodb_table.audit.name },
      { name = "VEHICLE_SECRET", value = var.vehicle_secret },
      { name = "TRUSTED_PUBLIC_KEY_PEM", value = var.trusted_public_key_pem },
      { name = "AWS_DEFAULT_REGION", value = var.aws_region },
    ]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.ota.name
        "awslogs-region"        = var.aws_region
        "awslogs-stream-prefix" = "ota"
      }
    }
  }])
}

resource "aws_ecs_service" "ota" {
  name            = "fleetlyx-ota-svc"
  cluster         = aws_ecs_cluster.ota.id
  task_definition = aws_ecs_task_definition.ota.arn
  desired_count   = var.desired_count
  launch_type     = "FARGATE"

  network_configuration {
    subnets          = data.aws_subnets.default.ids
    security_groups  = [aws_security_group.task.id]
    assign_public_ip = true # pull image from ECR without a NAT gateway
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.ota.arn
    container_name   = "ota"
    container_port   = 8080
  }

  depends_on = [aws_lb_listener.http]
}

# ── CloudWatch alarms (mirror the serverless stack's operational intent) ───────

resource "aws_cloudwatch_metric_alarm" "cpu_high" {
  alarm_name          = "fleetlyx-container-HighCPU"
  alarm_description   = "ECS service CPU > 80%"
  namespace           = "AWS/ECS"
  metric_name         = "CPUUtilization"
  dimensions          = { ClusterName = aws_ecs_cluster.ota.name, ServiceName = aws_ecs_service.ota.name }
  statistic           = "Average"
  period              = 60
  evaluation_periods  = 3
  threshold           = 80
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
}

resource "aws_cloudwatch_metric_alarm" "mem_high" {
  alarm_name          = "fleetlyx-container-HighMemory"
  alarm_description   = "ECS service memory > 80%"
  namespace           = "AWS/ECS"
  metric_name         = "MemoryUtilization"
  dimensions          = { ClusterName = aws_ecs_cluster.ota.name, ServiceName = aws_ecs_service.ota.name }
  statistic           = "Average"
  period              = 300
  evaluation_periods  = 2
  threshold           = 80
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
}

resource "aws_cloudwatch_metric_alarm" "alb_5xx" {
  alarm_name          = "fleetlyx-container-Target5XX"
  alarm_description   = "ALB target 5XX responses detected"
  namespace           = "AWS/ApplicationELB"
  metric_name         = "HTTPCode_Target_5XX_Count"
  dimensions          = { LoadBalancer = aws_lb.ota.arn_suffix, TargetGroup = aws_lb_target_group.ota.arn_suffix }
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 2
  threshold           = 5
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
}

resource "aws_cloudwatch_metric_alarm" "alb_latency" {
  alarm_name          = "fleetlyx-container-HighLatency"
  alarm_description   = "ALB target response time > 8s (matches Lambda 8s/10s alarm)"
  namespace           = "AWS/ApplicationELB"
  metric_name         = "TargetResponseTime"
  dimensions          = { LoadBalancer = aws_lb.ota.arn_suffix, TargetGroup = aws_lb_target_group.ota.arn_suffix }
  statistic           = "Average"
  period              = 60
  evaluation_periods  = 3
  threshold           = 8
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
}
