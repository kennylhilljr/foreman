# AWS pieces

An S3 bucket for offsite backups, a CloudWatch alarm that emails you when Foreman goes quiet, and a policy for the one key the Mac holds. No servers. Expected cost is under 2 dollars a month, which is an estimate from the spec and has not been measured.

This module has not been run through `terraform validate`. You apply it; agents and Foreman do not.

```sh
cd ~/Documents/GitHub/foreman/deploy/aws
terraform init
terraform fmt -check
terraform validate
terraform plan -var region=us-east-1 -var "email=$(git config user.email)" -out foreman.tfplan
```

Read the plan, then run `terraform apply foreman.tfplan` yourself. The state file holds your account id, so keep it out of git.

After applying:

1. Confirm the subscription in the email from AWS, or no alarm will reach you.
2. Create an IAM user for the Mac, attach the policy from `terraform output -raw policy_arn`, and make its access key by hand. Put it in an AWS CLI profile named `foreman`. Terraform does not create the key, so it never lands in state.
3. Add this to `~/.foreman/config.json`, merged with what is already there:

```json
{ "heartbeat": { "aws_profile": "foreman", "region": "us-east-1", "aws": "/opt/homebrew/bin/aws" } }
```

The alarm is in alarm state until the first heartbeat arrives. It also fires when the Mac is up but the watcher finds a problem, because the watcher sends nothing then.

The key can add objects under `backups/` and cannot read or delete them. Restoring needs your own AWS sign-in. Objects under `backups/hourly/` expire after 2 days and the rest after 30. Foreman does not upload backups yet; whatever does must encrypt them before upload, beyond the bucket's own encryption at rest.

The module sets no AWS Budgets alert. Add one at 5 dollars in the console.
