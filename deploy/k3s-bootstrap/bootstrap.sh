#!/usr/bin/env bash
# Turns a fresh Ubuntu arm64 VM (the OCI Always Free A1, 2 OCPU / 12 GB) into the single-node cluster Sherlog
# runs on: pinned k3s, kube-prometheus-stack (with Alertmanager wired to Sherlog), Loki single binary and Alloy,
# plus the `sherlog` namespace under Pod Security `restricted`. Run as root from a checkout of this repo
# (deploy/terraform/oci's cloud-init does exactly that); re-running it is safe.
#
# The monitoring charts are installed by k3s's built-in helm-controller (HelmChart manifests in its
# auto-deploy directory), so the VM needs no helm binary. Sherlog itself is installed afterwards with helm from
# an operator's machine, once its Secret exists; the steps are printed at the end.
set -euo pipefail

K3S_VERSION="${K3S_VERSION:-v1.37.3+k3s1}"
# sha256 of install.sh at that k3s tag; bump both together.
K3S_INSTALL_SHA256="${K3S_INSTALL_SHA256:-ed01f89fd977bf20ac1516bbebf8370bf3ddbaa55dac8aba610956a4c78cc00b}"
# The same chart versions as scripts/dev-up.sh, so the VM matches the kind cluster benchmarks record on.
KPS_CHART_VERSION="${KPS_CHART_VERSION:-65.1.1}"
LOKI_CHART_VERSION="${LOKI_CHART_VERSION:-6.16.0}"
ALLOY_CHART_VERSION="${ALLOY_CHART_VERSION:-0.9.1}"

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${HERE}/../.." && pwd)"
MANIFESTS=/var/lib/rancher/k3s/server/manifests
KUBECTL=(k3s kubectl)

log() { printf '==> %s\n' "$*"; }
die() { printf 'bootstrap: %s\n' "$*" >&2; exit 1; }

# Temporary files (the k3s installer, the token) are removed however the script exits.
TMPFILES=()
cleanup() { rm -f "${TMPFILES[@]}"; }
trap cleanup EXIT

[[ "$(id -u)" -eq 0 ]] || die "run as root"
# k3s does not support 64K-page kernels; Ubuntu's arm64 kernel uses 4K, some other distros do not.
pagesize="$(getconf PAGESIZE)"
[[ "${pagesize}" == "4096" ]] || die "page size is ${pagesize}, k3s needs 4096"
command -v curl >/dev/null || die "curl is not installed"

if command -v k3s >/dev/null && [[ "$(k3s --version | head -n1)" == *"${K3S_VERSION}"* ]]; then
  log "k3s ${K3S_VERSION} already installed"
else
  log "installing k3s ${K3S_VERSION}"
  installer="$(mktemp)"
  TMPFILES+=("${installer}")
  # The installer from the pinned tag, checked before it runs, rather than whatever get.k3s.io serves today.
  curl -fsSL "https://raw.githubusercontent.com/k3s-io/k3s/${K3S_VERSION/+/%2B}/install.sh" -o "${installer}"
  echo "${K3S_INSTALL_SHA256}  ${installer}" | sha256sum -c - >/dev/null || die "k3s install.sh checksum mismatch"
  # secrets-encryption: Secrets (database URL, API keys) are encrypted at rest in the datastore.
  # Traefik stays (the chart's optional Ingress uses it); kube-router enforces NetworkPolicy by default.
  INSTALL_K3S_VERSION="${K3S_VERSION}" \
    INSTALL_K3S_EXEC="server --write-kubeconfig-mode=600 --secrets-encryption" \
    sh "${installer}"
fi

log "waiting for the node to be Ready"
"${KUBECTL[@]}" wait --for=condition=Ready node --all --timeout=300s >/dev/null

log "namespaces"
# The VM has no helm to render the chart's templates/namespace.yaml, so its labels are repeated here;
# tests/deploy/test_helm.py asserts the two copies match.
"${KUBECTL[@]}" apply -f - >/dev/null <<'EOF'
apiVersion: v1
kind: Namespace
metadata:
  name: sherlog
  labels:
    pod-security.kubernetes.io/enforce: restricted
    pod-security.kubernetes.io/enforce-version: latest
    pod-security.kubernetes.io/audit: restricted
    pod-security.kubernetes.io/warn: restricted
---
apiVersion: v1
kind: Namespace
metadata:
  name: monitoring
EOF

# One shared bearer token: Sherlog checks it on /v1/alertmanager, Alertmanager reads it from its own copy.
# Whichever copy exists is the source (Alertmanager's first), a new token only when neither does, and both
# Secrets are then written from that one value, so a re-run after any partial failure converges on a match.
token_file="$(mktemp)"
TMPFILES+=("${token_file}")
chmod 600 "${token_file}"
secret_key() { "${KUBECTL[@]}" -n "$1" get secret "$2" -o "jsonpath={.data.$3}" 2>/dev/null | base64 -d; }
if secret_key monitoring sherlog-alertmanager token >"${token_file}" && [[ -s "${token_file}" ]]; then
  log "Alertmanager -> Sherlog token: reusing Alertmanager's copy"
elif secret_key sherlog sherlog alertmanager_token >"${token_file}" && [[ -s "${token_file}" ]]; then
  log "Alertmanager -> Sherlog token: reusing Sherlog's copy"
else
  log "Alertmanager -> Sherlog token: generating"
  head -c 32 /dev/urandom | base64 | tr -d '\n=+/' >"${token_file}"
fi
# apply, not create: idempotent, and it rewrites a copy that disagrees.
"${KUBECTL[@]}" -n monitoring create secret generic sherlog-alertmanager --from-file=token="${token_file}" \
  --dry-run=client -o yaml | "${KUBECTL[@]}" apply -f - >/dev/null
if "${KUBECTL[@]}" -n sherlog get secret sherlog >/dev/null 2>&1; then
  # The operator's Secret holds other keys too (see below): set this one key and keep the rest. The value
  # travels on stdin, not argv.
  { printf '{"data":{"alertmanager_token":"'; base64 -w0 <"${token_file}"; printf '"}}'; } \
    | "${KUBECTL[@]}" -n sherlog patch secret sherlog --type merge --patch-file /dev/stdin >/dev/null
else
  "${KUBECTL[@]}" -n sherlog create secret generic sherlog --from-file=alertmanager_token="${token_file}" >/dev/null
fi

# Writes a HelmChart for k3s's helm-controller with the values file embedded.
helm_chart() {
  local name="$1" repo="$2" chart="$3" version="$4" values="$5"
  [[ -f "${values}" ]] || die "missing values file ${values}"
  {
    cat <<EOF
apiVersion: helm.cattle.io/v1
kind: HelmChart
metadata:
  name: ${name}
  namespace: kube-system
spec:
  repo: ${repo}
  chart: ${chart}
  version: ${version}
  targetNamespace: monitoring
  valuesContent: |-
EOF
    sed 's/^/    /' "${values}"
  } >"${MANIFESTS}/${name}.yaml.tmp"
  mv "${MANIFESTS}/${name}.yaml.tmp" "${MANIFESTS}/${name}.yaml"
}

log "monitoring charts (kube-prometheus-stack ${KPS_CHART_VERSION}, loki ${LOKI_CHART_VERSION}, alloy ${ALLOY_CHART_VERSION})"
mkdir -p "${MANIFESTS}"
helm_chart kps https://prometheus-community.github.io/helm-charts kube-prometheus-stack "${KPS_CHART_VERSION}" \
  "${HERE}/values/kube-prometheus-stack.yaml"
helm_chart loki https://grafana.github.io/helm-charts loki "${LOKI_CHART_VERSION}" "${HERE}/values/loki.yaml"
# Alloy's config is the kind cluster's: the same static labels (namespace, app, container) loki_query needs.
helm_chart alloy https://grafana.github.io/helm-charts alloy "${ALLOY_CHART_VERSION}" \
  "${ROOT}/deploy/kind/values/alloy.yaml"

cat <<'EOF'

Cluster bootstrapped. The helm-controller installs the monitoring charts over the next few minutes:
  k3s kubectl -n kube-system get helmcharts; k3s kubectl -n monitoring get pods

Then, from a machine with helm and this cluster's kubeconfig (/etc/rancher/k3s/k3s.yaml):
  1. add the remaining secret keys to the `sherlog` Secret (files, never literals on the command line):
       kubectl -n sherlog create secret generic sherlog \
         --from-file=alertmanager_token=<(kubectl -n monitoring get secret sherlog-alertmanager \
             -o jsonpath='{.data.token}' | base64 -d) \
         --from-file=database_url=./database_url --from-file=api_read_token=./api_read_token \
         --from-file=groq_api_key=./groq_api_key --dry-run=client -o yaml | kubectl apply -f -
  2. helm upgrade --install sherlog deploy/helm/sherlog -n sherlog \
       --set image.repository=ghcr.io/<owner>/sherlog --set image.digest=sha256:<signed digest>
EOF
