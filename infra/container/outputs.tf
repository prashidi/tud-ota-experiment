output "ota_api_url" {
  description = "Container OTA endpoint — pass as OTA_API_URL to the experiments"
  value       = "http://${aws_lb.ota.dns_name}/ota"
}

output "health_url" {
  value = "http://${aws_lb.ota.dns_name}/health"
}

output "ecr_repository_url" {
  value = aws_ecr_repository.ota.repository_url
}
