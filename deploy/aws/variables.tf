variable "region" {
  description = "AWS region for the bucket, alarm and topic."
  type        = string
}

variable "email" {
  description = "Address that receives the alarm. AWS sends a confirmation link first."
  type        = string
}

variable "backup_prefix" {
  description = "Key prefix for backups, ending in a slash."
  type        = string
  default     = "backups/"

  validation {
    condition     = endswith(var.backup_prefix, "/")
    error_message = "backup_prefix must end in a slash."
  }
}
