terraform {
  required_version = ">= 1.10, < 2.0"
  required_providers {
    oci = {
      source  = "oracle/oci"
      version = "10.1.0"
    }
  }
}

# Credentials come from the OCI CLI config file (~/.oci/config, API signing key), never from variables, so no
# tfvars file ever holds one.
provider "oci" {
  region              = var.region
  config_file_profile = var.oci_profile
}
