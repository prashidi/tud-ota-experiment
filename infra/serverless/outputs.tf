output "ota_api_url" {
  description = "OTA Pipeline API endpoint"
  value       = "https://${aws_api_gateway_rest_api.ota.id}.execute-api.${var.aws_region}.amazonaws.com/dev/ota"
}

output "ota-sls_function_arn" {
  description = "OTA Lambda Function ARN"
  value       = aws_lambda_function.ota-sls.arn
}
