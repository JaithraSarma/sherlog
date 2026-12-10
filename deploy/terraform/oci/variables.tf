variable "region" {
  description = "OCI region identifier of the tenancy's home region (Always Free A1 capacity lives there), e.g. eu-frankfurt-1."
  type        = string
}

variable "oci_profile" {
  description = "Profile in ~/.oci/config holding the API signing key."
  type        = string
  default     = "DEFAULT"
}

variable "compartment_ocid" {
  description = "OCID of the compartment the VCN and instance go in (the tenancy OCID for the root compartment)."
  type        = string
  validation {
    condition     = can(regex("^ocid1\\.(compartment|tenancy)\\.", var.compartment_ocid))
    error_message = "compartment_ocid must be a compartment or tenancy OCID."
  }
}

variable "availability_domain_index" {
  description = "Which availability domain to try (0-based). A1 capacity is often exhausted in one; try another."
  type        = number
  default     = 0
}

variable "ssh_public_key" {
  description = "Public key for the ubuntu user (the key itself, not a path)."
  type        = string
}

variable "admin_cidr" {
  description = "The only CIDR allowed to reach SSH (22) and the Kubernetes API (6443), e.g. your IP/32."
  type        = string
  validation {
    condition     = can(cidrhost(var.admin_cidr, 0)) && var.admin_cidr != "0.0.0.0/0"
    error_message = "admin_cidr must be a CIDR narrower than 0.0.0.0/0."
  }
}

# Always Free covers 2 OCPU / 12 GB of A1 (halved June 2026) and 200 GB of block volume in total; anything
# above that is billed, so it is refused here rather than discovered on the invoice.
variable "ocpus" {
  type    = number
  default = 2
  validation {
    condition     = var.ocpus >= 1 && var.ocpus <= 2
    error_message = "Always Free A1 allows at most 2 OCPUs."
  }
}

variable "memory_gb" {
  type    = number
  default = 12
  validation {
    condition     = var.memory_gb >= 6 && var.memory_gb <= 12
    error_message = "Always Free A1 allows at most 12 GB."
  }
}

variable "boot_volume_gb" {
  type    = number
  default = 100
  validation {
    condition     = var.boot_volume_gb >= 50 && var.boot_volume_gb <= 200
    error_message = "Always Free block storage is 200 GB in total; the minimum boot volume is 50 GB."
  }
}

variable "repo_url" {
  description = "Git URL of the Sherlog repository cloud-init checks out to run deploy/k3s-bootstrap."
  type        = string
}

variable "repo_ref" {
  description = "Commit SHA or tag to check out: a pinned ref, so a rebuilt VM is the VM that was reviewed."
  type        = string
}
