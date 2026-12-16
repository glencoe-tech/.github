terraform {
  required_version = "~> 1.11"

  required_providers {
    random = {
      source  = "hashicorp/random"
      version = "3.7.2"
    }
  }
}

variable "unused" {
  description = "Never referenced."
  type        = string
  default     = "x"
}

resource "random_pet" "name" {
  length = 2
}
