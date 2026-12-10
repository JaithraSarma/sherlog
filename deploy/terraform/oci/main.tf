# One Always Free A1 VM in a one-subnet VCN, bootstrapped by cloud-init into the k3s cluster Sherlog runs on.
# Nothing here is billable at the default sizes (variables.tf refuses sizes that would be).

data "oci_identity_availability_domains" "all" {
  compartment_id = var.compartment_ocid
}

# Latest Canonical Ubuntu 24.04 build for aarch64 that fits the A1 shape (4K pages, which k3s needs).
data "oci_core_images" "ubuntu" {
  compartment_id           = var.compartment_ocid
  operating_system         = "Canonical Ubuntu"
  operating_system_version = "24.04"
  shape                    = "VM.Standard.A1.Flex"
  sort_by                  = "TIMECREATED"
  sort_order               = "DESC"

  # The full aarch64 image only: "Canonical Ubuntu" 24.04 also matches the Minimal builds, which lack
  # packages cloud-init and k3s expect, and images[0] would take whichever is newest.
  filter {
    name   = "display_name"
    values = ["^Canonical-Ubuntu-24\\.04-aarch64-"]
    regex  = true
  }
}

resource "oci_core_vcn" "sherlog" {
  compartment_id = var.compartment_ocid
  # The chart's networkPolicy.apiServerCIDRs default: on k3s the API server answers on this node's address.
  cidr_blocks  = ["10.0.0.0/16"]
  display_name = "sherlog"
  dns_label    = "sherlog"
}

resource "oci_core_internet_gateway" "sherlog" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.sherlog.id
  display_name   = "sherlog"
}

resource "oci_core_route_table" "sherlog" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.sherlog.id
  display_name   = "sherlog"
  route_rules {
    destination       = "0.0.0.0/0"
    network_entity_id = oci_core_internet_gateway.sherlog.id
  }
}

# The perimeter: SSH and the Kubernetes API from the admin CIDR only; HTTP(S) open for the Ingress (Slack
# interactions, the web viewer's read API). Everything else inbound is dropped.
resource "oci_core_security_list" "sherlog" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.sherlog.id
  display_name   = "sherlog"

  egress_security_rules {
    destination = "0.0.0.0/0"
    protocol    = "all"
  }

  dynamic "ingress_security_rules" {
    for_each = { ssh = 22, kube_api = 6443 }
    content {
      source   = var.admin_cidr
      protocol = "6"
      tcp_options {
        min = ingress_security_rules.value
        max = ingress_security_rules.value
      }
    }
  }

  dynamic "ingress_security_rules" {
    for_each = { http = 80, https = 443 }
    content {
      source   = "0.0.0.0/0"
      protocol = "6"
      tcp_options {
        min = ingress_security_rules.value
        max = ingress_security_rules.value
      }
    }
  }

  # Path MTU discovery.
  ingress_security_rules {
    source   = "0.0.0.0/0"
    protocol = "1"
    icmp_options {
      type = 3
      code = 4
    }
  }
}

resource "oci_core_subnet" "sherlog" {
  compartment_id    = var.compartment_ocid
  vcn_id            = oci_core_vcn.sherlog.id
  cidr_block        = "10.0.0.0/24"
  display_name      = "sherlog"
  dns_label         = "nodes"
  route_table_id    = oci_core_route_table.sherlog.id
  security_list_ids = [oci_core_security_list.sherlog.id]
}

resource "oci_core_instance" "sherlog" {
  compartment_id      = var.compartment_ocid
  availability_domain = data.oci_identity_availability_domains.all.availability_domains[var.availability_domain_index].name
  display_name        = "sherlog"
  shape               = "VM.Standard.A1.Flex"

  shape_config {
    ocpus         = var.ocpus
    memory_in_gbs = var.memory_gb
  }

  source_details {
    source_type             = "image"
    source_id               = data.oci_core_images.ubuntu.images[0].id
    boot_volume_size_in_gbs = var.boot_volume_gb
  }

  create_vnic_details {
    subnet_id        = oci_core_subnet.sherlog.id
    assign_public_ip = true
  }

  metadata = {
    ssh_authorized_keys = var.ssh_public_key
    user_data = base64encode(templatefile("${path.module}/cloud-init.yaml.tftpl", {
      repo_url = var.repo_url
      repo_ref = var.repo_ref
    }))
  }

  lifecycle {
    # A newer Ubuntu build must not replace a running cluster; rebuild deliberately with -replace.
    ignore_changes = [source_details[0].source_id, metadata]
  }
}
