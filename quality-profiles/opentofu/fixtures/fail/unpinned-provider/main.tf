terraform {
  required_version = "~> 1.11"
}

resource "random_pet" "name" {
  length = 2
}
