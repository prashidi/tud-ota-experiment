variable "aws_region" {
  description = "AWS region — MUST match the serverless stack (eu-west-1)"
  type        = string
  default     = "eu-west-1"
}

variable "vehicle_secret" {
  description = "HMAC shared secret. MUST be the same value used for the serverless stack so the same signed requests validate against both arms."
  type        = string
  sensitive   = true
}

variable "trusted_public_key_pem" {
  description = "PEM-encoded ECDSA public key the pipeline will accept. MUST be the same value used for the serverless stack."
  type        = string
  sensitive   = true
}

variable "image_tag" {
  description = "ECR image tag to deploy"
  type        = string
  default     = "latest"
}

variable "desired_count" {
  description = "Number of Fargate tasks behind the ALB"
  type        = number
  default     = 2
}
