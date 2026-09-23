variable "aws_region" {
  description = "AWS region to deploy into"
  type        = string
  default     = "eu-west-1"
}

variable "vehicle_secret" {
  description = "HMAC shared secret for vehicle authentication — use a strong random value in production"
  type        = string
  sensitive   = true
}

variable "trusted_public_key_pem" {
  description = "PEM-encoded ECDSA public key the pipeline will accept. Generate once and reuse across both stacks."
  type        = string
  sensitive   = true
}
