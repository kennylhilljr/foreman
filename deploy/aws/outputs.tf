output "bucket" {
  value = aws_s3_bucket.backups.bucket
}

output "policy_arn" {
  description = "Attach this to the IAM user whose key the Mac holds."
  value       = aws_iam_policy.mac.arn
  sensitive   = true # holds the account id
}
