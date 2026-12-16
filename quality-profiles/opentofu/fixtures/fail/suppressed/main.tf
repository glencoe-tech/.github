# tflint-ignore-file: terraform_required_version
terraform {
  required_providers {
    random = {
      source  = "hashicorp/random"
      version = "3.7.2"
    }
  }
}

resource "random_pet" "name" {
  length = 2
}
