output "public_ip" {
  description = "SSH as ubuntu@<ip>; copy /etc/rancher/k3s/k3s.yaml and point its server at <ip>:6443."
  value       = oci_core_instance.sherlog.public_ip
}
