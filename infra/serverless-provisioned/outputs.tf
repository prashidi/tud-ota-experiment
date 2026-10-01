output "ota_api_url" {
  description = "POST this + /ota — use as OTA_API_URL for VARIANT=serverless-provisioned"
  value       = "${aws_api_gateway_deployment.dev.invoke_url}/ota"
}
