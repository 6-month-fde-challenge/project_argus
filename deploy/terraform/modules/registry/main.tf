# The image registries (ECR) of the four images ECS runs: <name>/stream, platform, frontend, mlflow. They must exist
# before the images are pushed, so `ops.py plan` creates this module first (terraform apply -target=module.registry,
# a no-op once they exist), then builds and pushes, then plans the rest. Images are scanned on push and immutable per
# tag (every deploy pushes a new git-SHA tag); the last 10 are kept.

resource "aws_ecr_repository" "this" {
  for_each             = toset(var.repositories)
  name                 = "${var.name}/${each.key}"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = !var.protect_data # `ops.py down` removes the images too
  image_scanning_configuration { scan_on_push = true }
  encryption_configuration {
    encryption_type = "KMS" # the AWS-managed ECR key: no grant for every puller and pusher to maintain
  }
}

resource "aws_ecr_lifecycle_policy" "this" {
  for_each   = aws_ecr_repository.this
  repository = each.value.name
  policy = jsonencode({ rules = [{
    rulePriority = 1, description = "keep the last 10 images"
    selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
    action       = { type = "expire" }
  }] })
}
