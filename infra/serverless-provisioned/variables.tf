variable "aws_region" {
  type    = string
  default = "eu-west-1"
}

variable "vehicle_secret" {
  type      = string
  sensitive = true
}

variable "trusted_public_key_pem" {
  type      = string
  sensitive = true
}

variable "provisioned_concurrency" {
  description = "Pre-initialised environments on the alias. Set >= max test concurrency (50) to warm the whole sweep."
  type        = number
  default     = 50
}
