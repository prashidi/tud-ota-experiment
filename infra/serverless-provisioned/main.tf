terraform {
  required_providers {
    aws  = { source = "hashicorp/aws", version = "~> 5.0" }
    null = { source = "hashicorp/null", version = "~> 3.0" }
  }
}

provider "aws" {
  region = var.aws_region
}

# Reuse the audit table from the baseline serverless stack — do NOT recreate it.
# (Baseline stack must be applied first so the table exists.)
data "aws_dynamodb_table" "telemetry" {
  name = "OTAAudit"
}

locals {
  serverless_dir = "${path.module}/../../serverless"
  shared_dir     = "${path.module}/../../shared"
}

# Same build.sh / same artifact as the baseline arm.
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

# ── IAM ───────────────────────────────────────────────────────────────────────
resource "aws_iam_role" "lambda_exec" {
  name = "fleetlyx-lambda-pc-role"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy_attachment" "basic_exec" {
  role       = aws_iam_role.lambda_exec.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy_attachment" "xray" {
  role       = aws_iam_role.lambda_exec.name
  policy_arn = "arn:aws:iam::aws:policy/AWSXRayDaemonWriteAccess"
}

resource "aws_iam_role_policy" "cloudwatch_metrics" {
  name = "put-ota-metrics"
  role = aws_iam_role.lambda_exec.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "cloudwatch:PutMetricData", Resource = "*" }]
  })
}

resource "aws_iam_role_policy" "dynamo_crud" {
  name = "dynamo-crud"
  role = aws_iam_role.lambda_exec.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Query",
      "dynamodb:Scan"]
      Resource = data.aws_dynamodb_table.telemetry.arn
    }]
  })
}

resource "aws_cloudwatch_log_group" "ota-pc" {
  name              = "/aws/lambda/fleetlyx-ota-pc"
  retention_in_days = 14
}

# ── Lambda (publish=true so an immutable version exists for PC to attach to) ───
resource "aws_lambda_function" "ota-pc" {
  function_name = "fleetlyx-ota-pc"
  role          = aws_iam_role.lambda_exec.arn
  runtime       = "python3.12"
  handler       = "handler.lambda_handler"
  filename      = "${local.serverless_dir}/lambda.zip"
  source_code_hash = sha256(join("", [
    filesha256("${local.serverless_dir}/handler.py"),
    filesha256("${local.shared_dir}/pipeline.py"),
    filesha256("${local.serverless_dir}/requirements.txt"),
  ]))
  timeout     = 10
  memory_size = 2048
  publish     = true # emit versions; the alias points at the latest
  tracing_config { mode = "Active" }

  environment {
    variables = {
      POWERTOOLS_SERVICE_NAME = "fleetlyx"
      POWERTOOLS_LOG_LEVEL    = "INFO"
      TABLE_NAME              = data.aws_dynamodb_table.telemetry.name
      VEHICLE_SECRET          = var.vehicle_secret
      TRUSTED_PUBLIC_KEY_PEM  = var.trusted_public_key_pem
    }
  }

  depends_on = [null_resource.lambda_build, aws_cloudwatch_log_group.ota-pc]
}

# Alias → latest published version. PC and API Gateway both target this.
resource "aws_lambda_alias" "provisioned" {
  name             = "provisioned"
  description      = "OTA PC experiment arm"
  function_name    = aws_lambda_function.ota-pc.function_name
  function_version = aws_lambda_function.ota-pc.version
}

# Pre-initialised (warm) environments on the alias — this is what removes cold starts.
resource "aws_lambda_provisioned_concurrency_config" "pc" {
  function_name                     = aws_lambda_function.ota-pc.function_name
  qualifier                         = aws_lambda_alias.provisioned.name
  provisioned_concurrent_executions = var.provisioned_concurrency
}

# ── API Gateway REST → ALIAS invoke_arn (critical: not the unqualified function) ─
resource "aws_api_gateway_rest_api" "ota" {
  name        = "fleetlyx-ota-pc-api"
  description = "OTA Pipeline REST API (provisioned-concurrency arm)"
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
  uri                     = aws_lambda_alias.provisioned.invoke_arn
}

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
  uri                     = aws_lambda_alias.provisioned.invoke_arn
}

resource "aws_api_gateway_deployment" "dev" {
  rest_api_id = aws_api_gateway_rest_api.ota.id
  stage_name  = "dev"
  depends_on  = [aws_api_gateway_integration.post_ota, aws_api_gateway_integration.get_ota]
}

# Permission: API Gateway may invoke the ALIAS (qualifier set).
resource "aws_lambda_permission" "apigw" {
  statement_id  = "AllowAPIGatewayInvokePC"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.ota-pc.function_name
  qualifier     = aws_lambda_alias.provisioned.name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_api_gateway_rest_api.ota.execution_arn}/*/*"
}
