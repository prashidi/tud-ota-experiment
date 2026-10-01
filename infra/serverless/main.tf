terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
    null = {
      source  = "hashicorp/null"
      version = "~> 3.0"
    }
  }
}

provider "aws" {
  region = var.aws_region
}

# ── DynamoDB ──────────────────────────────────────────────────────────────────

resource "aws_dynamodb_table" "telemetry" {
  name         = "OTAAudit"
  billing_mode = "PAY_PER_REQUEST"

  hash_key  = "vehicleId"
  range_key = "timestamp"

  attribute {
    name = "vehicleId"
    type = "S"
  }

  attribute {
    name = "timestamp"
    type = "S"
  }
}

# ── IAM role ──────────────────────────────────────────────────────────────────

resource "aws_iam_role" "lambda_exec" {
  name = "fleetlyx-lambda-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "basic_exec" {
  role       = aws_iam_role.lambda_exec.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# allow Lambda to emit custom OTA/Serverless CloudWatch metrics
resource "aws_iam_role_policy" "cloudwatch_metrics" {
  name = "put-ota-metrics"
  role = aws_iam_role.lambda_exec.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "cloudwatch:PutMetricData"
      Resource = "*"
    }]
  })
}

# mirrors SAM's DynamoDBCrudPolicy
resource "aws_iam_role_policy" "dynamo_crud" {
  name = "dynamo-crud"
  role = aws_iam_role.lambda_exec.id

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
      Resource = aws_dynamodb_table.telemetry.arn
    }]
  })
}

# X-Ray tracing (Tracing: Active in SAM globals)
resource "aws_iam_role_policy_attachment" "xray" {
  role       = aws_iam_role.lambda_exec.name
  policy_arn = "arn:aws:iam::aws:policy/AWSXRayDaemonWriteAccess"
}

# ── Lambda packaging (build.sh produces lambda.zip) ─────────────────────────

locals {
  serverless_dir = "${path.module}/../../serverless"
  shared_dir     = "${path.module}/../../shared"
}

# re-runs when handler, pipeline, or requirements change
resource "null_resource" "lambda_build" {
  triggers = {
    handler      = filesha256("${local.serverless_dir}/handler.py")
    pipeline     = filesha256("${local.shared_dir}/pipeline.py")
    requirements = filesha256("${local.serverless_dir}/requirements.txt")
  }

  provisioner "local-exec" {
    command = "bash ${local.serverless_dir}/build.sh"
  }
}

# ── CloudWatch log group ──────────────────────────────────────────────────────

resource "aws_cloudwatch_log_group" "ota-sls" {
  name              = "/aws/lambda/fleetlyx-ota-sls"
  retention_in_days = 14
}

# ── Lambda ────────────────────────────────────────────────────────────────────

resource "aws_lambda_function" "ota-sls" {
  function_name = "fleetlyx-ota-sls"
  role          = aws_iam_role.lambda_exec.arn
  runtime       = "python3.12" # 3.14 not yet available on Lambda; update when GA
  handler       = "handler.lambda_handler"
  filename      = "${local.serverless_dir}/lambda.zip"
  source_code_hash = sha256(join("", [
    filesha256("${local.serverless_dir}/handler.py"),
    filesha256("${local.shared_dir}/pipeline.py"),
    filesha256("${local.serverless_dir}/requirements.txt"),
  ]))
  timeout     = 10
  memory_size = 2048
  tracing_config { mode = "Active" }

  environment {
    variables = {
      POWERTOOLS_SERVICE_NAME = "fleetlyx"
      POWERTOOLS_LOG_LEVEL    = "INFO"
      TABLE_NAME              = aws_dynamodb_table.telemetry.name # resolves to OTAAudit
      VEHICLE_SECRET          = var.vehicle_secret
      TRUSTED_PUBLIC_KEY_PEM  = var.trusted_public_key_pem
    }
  }

  depends_on = [
    null_resource.lambda_build,
    aws_cloudwatch_log_group.ota-sls,
    aws_iam_role_policy_attachment.basic_exec,
  ]
}

# ── API Gateway REST  ───────────────────────

resource "aws_api_gateway_rest_api" "ota" {
  name        = "fleetlyx-ota-api"
  description = "OTA Pipeline REST API"
}

resource "aws_api_gateway_resource" "ota" {
  rest_api_id = aws_api_gateway_rest_api.ota.id
  parent_id   = aws_api_gateway_rest_api.ota.root_resource_id
  path_part   = "ota"
}

resource "aws_api_gateway_resource" "ota_vehicle" {
  rest_api_id = aws_api_gateway_rest_api.ota.id
  parent_id   = aws_api_gateway_resource.ota.id
  path_part   = "{vehicleId}"
}

# POST /ota
resource "aws_api_gateway_method" "post_ota" {
  rest_api_id   = aws_api_gateway_rest_api.ota.id
  resource_id   = aws_api_gateway_resource.ota.id
  http_method   = "POST"
  authorization = "NONE"
}

resource "aws_api_gateway_integration" "post_ota" {
  rest_api_id             = aws_api_gateway_rest_api.ota.id
  resource_id             = aws_api_gateway_resource.ota.id
  http_method             = aws_api_gateway_method.post_ota.http_method
  integration_http_method = "POST"
  type                    = "AWS_PROXY"
  uri                     = aws_lambda_function.ota-sls.invoke_arn
}

# GET /ota/{vehicleId}
resource "aws_api_gateway_method" "get_ota" {
  rest_api_id   = aws_api_gateway_rest_api.ota.id
  resource_id   = aws_api_gateway_resource.ota_vehicle.id
  http_method   = "GET"
  authorization = "NONE"
}

resource "aws_api_gateway_integration" "get_ota" {
  rest_api_id             = aws_api_gateway_rest_api.ota.id
  resource_id             = aws_api_gateway_resource.ota_vehicle.id
  http_method             = aws_api_gateway_method.get_ota.http_method
  integration_http_method = "POST"
  type                    = "AWS_PROXY"
  uri                     = aws_lambda_function.ota-sls.invoke_arn
}

resource "aws_api_gateway_deployment" "dev" {
  rest_api_id = aws_api_gateway_rest_api.ota.id
  stage_name  = "dev"
  
  triggers = {
    redeployment = sha1(jsonencode([
      aws_api_gateway_integration.post_ota.uri,
      aws_api_gateway_integration.get_ota.uri,
    ]))
  }
  
  lifecycle {
    create_before_destroy = true
  }

  depends_on = [
    aws_api_gateway_integration.post_ota,
    aws_api_gateway_integration.get_ota,
  ]
}

# allow API Gateway to invoke Lambda
resource "aws_lambda_permission" "apigw" {
  statement_id  = "AllowAPIGatewayInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.ota-sls.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_api_gateway_rest_api.ota.execution_arn}/*/*"
}

# ── CloudWatch Alarms ─────────────────────────────────────────────────────────

resource "aws_cloudwatch_metric_alarm" "high_duration" {
  alarm_name          = "fleetlyx-HighDuration"
  alarm_description   = "Lambda duration exceeds 80% of timeout (8s of 10s)"
  namespace           = "AWS/Lambda"
  metric_name         = "Duration"
  dimensions          = { FunctionName = aws_lambda_function.ota-sls.function_name }
  statistic           = "Average"
  period              = 60
  evaluation_periods  = 3
  threshold           = 8000
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
}

resource "aws_cloudwatch_metric_alarm" "throttles" {
  alarm_name          = "fleetlyx-Throttles"
  alarm_description   = "Function is being throttled - concurrency limit hit"
  namespace           = "AWS/Lambda"
  metric_name         = "Throttles"
  dimensions          = { FunctionName = aws_lambda_function.ota-sls.function_name }
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
}

resource "aws_cloudwatch_metric_alarm" "errors" {
  alarm_name          = "fleetlyx-Errors"
  alarm_description   = "Function errors detected"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.ota-sls.function_name }
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 2
  threshold           = 5
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
}

resource "aws_cloudwatch_metric_alarm" "high_memory" {
  alarm_name          = "fleetlyx-HighMemory"
  alarm_description   = "Memory usage exceeds 80% of allocated (>204 MB of 256 MB)"
  namespace           = "AWS/Lambda"
  metric_name         = "MaxMemoryUsed"
  dimensions          = { FunctionName = aws_lambda_function.ota-sls.function_name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 2
  threshold           = 204
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
}
