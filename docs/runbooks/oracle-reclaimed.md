# Oracle Always Free VM reclaimed or lost

Oracle can reclaim an Always Free A1 instance it considers idle: CPU, network and memory all low for about a
week. A1 capacity is also often unavailable, so a lost VM may not come back at once. The VM runs k3s,
Prometheus, Loki and Sherlog's pods. Sherlog's database is external (Supabase), so investigations, verdicts
and feedback survive; metrics and logs on the VM do not.

Status: `deploy/terraform/oci` and `deploy/k3s-bootstrap` have been validated (`terraform validate`,
shellcheck), never applied. Treat the first rebuild as a test.

## Symptoms

- No Slack verdicts, and Alertmanager is gone with the cluster, so nothing alerts you. Notice it from the OCI
  console (instance stopped or terminated), an email from Oracle, or the web viewer showing no new
  investigations.
- `ssh ubuntu@<ip>` and the Kubernetes API on 6443 time out.

## Rebuild

1. If the instance still exists but is stopped, start it from the OCI console. k3s and the charts come back
   on their own; check with `k3s kubectl -n sherlog get pods` on the VM. Skip the rest.
2. Otherwise recreate it with the same variables as before (`region`, `compartment_ocid`, `ssh_public_key`,
   `admin_cidr`, `repo_url`, `repo_ref`):

   ```sh
   terraform -chdir=deploy/terraform/oci apply -replace=oci_core_instance.sherlog
   ```

   Plain `apply` is enough if the instance resource is gone from the tenancy. `-replace` forces a new VM when
   it still exists in a broken state. If OCI answers "out of host capacity", try another availability domain
   (`availability_domain_index`) or retry later.
3. cloud-init checks out `repo_ref` and runs `deploy/k3s-bootstrap/bootstrap.sh`, which installs k3s, the
   monitoring charts and the `sherlog` namespace, and generates a new Alertmanager token. Watch it with
   `sudo tail -f /var/log/cloud-init-output.log` on the VM.
4. Copy `/etc/rancher/k3s/k3s.yaml` to your machine and point its server at `<public_ip>:6443` (the
   `public_ip` Terraform output). The address has probably changed: update DNS for the Ingress host, the
   Slack app's interaction URL, and `SHERLOG_API_URL` in the viewer.
5. Recreate the `sherlog` Secret's other keys and install the chart, as the bootstrap prints at the end:

   ```sh
   kubectl -n sherlog create secret generic sherlog \
     --from-file=alertmanager_token=<(kubectl -n monitoring get secret sherlog-alertmanager \
         -o jsonpath='{.data.token}' | base64 -d) \
     --from-file=database_url=./database_url --from-file=api_read_token=./api_read_token \
     --from-file=groq_api_key=./groq_api_key --dry-run=client -o yaml | kubectl apply -f -
   helm upgrade --install sherlog deploy/helm/sherlog -n sherlog \
     --set image.repository=ghcr.io/<owner>/sherlog --set image.digest=sha256:<signed digest>
   ```

   Add the optional keys you used before (`slack_bot_token`, `slack_signing_secret`, `user_hash_salt`,
   `github_token`, `cf_api_token`) and list them under `secret.files` in your values, as before.
6. Check: `kubectl -n sherlog get pods`, `/readyz`, then fire a test alert.

## Prevent

Sherlog does not keep the VM busy on purpose. The monitoring stack normally keeps memory use well above the
idle threshold; if Oracle warns that the instance is idle, check that Prometheus and Loki are running.
Keep `repo_ref` pinned to a reviewed commit, so a rebuild reproduces the VM you had.
