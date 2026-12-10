#!/usr/bin/env bash
# Brings up the local cluster live benchmark recordings run against (evals/live/record.py):
# kind (1 control plane, 2 workers), slim kube-prometheus-stack, Loki single binary + Alloy, Online Boutique
# v0.10.2 in namespace boutique, Chaos Mesh, and the Sherlog chart when SHERLOG_IMAGE is set.
#
#   scripts/dev-up.sh            create or reuse the cluster and install everything
#   scripts/dev-up.sh --down     delete the cluster
#
# Needs docker, kind, kubectl and helm on PATH and about 8 GB of free memory. Chart versions are pinned below
# and can be overridden through the environment (e.g. LOKI_CHART_VERSION=6.20.0 scripts/dev-up.sh).
set -euo pipefail

CLUSTER="${CLUSTER:-sherlog}"
# Pinned by digest (tags are mutable); resolved from Docker Hub on 2026-12-10.
KIND_NODE_IMAGE="${KIND_NODE_IMAGE:-kindest/node:v1.31.0@sha256:25a3504b2b340954595fa7a6ed1575ef2edadf5abd83c0776a4308b64bf47c93}"
KPS_CHART_VERSION="${KPS_CHART_VERSION:-65.1.1}"
LOKI_CHART_VERSION="${LOKI_CHART_VERSION:-6.16.0}"
ALLOY_CHART_VERSION="${ALLOY_CHART_VERSION:-0.9.1}"
CHAOS_MESH_CHART_VERSION="${CHAOS_MESH_CHART_VERSION:-2.7.0}"
BOUTIQUE_VERSION="v0.10.2"
# The commit tag v0.10.2 points to, so the manifests cannot change under the tag.
BOUTIQUE_COMMIT="${BOUTIQUE_COMMIT:-982d28c8da717fa8c05a3263883ab77ba63552ef}"
BOUTIQUE_MANIFESTS="https://raw.githubusercontent.com/GoogleCloudPlatform/microservices-demo/${BOUTIQUE_COMMIT}/release/kubernetes-manifests.yaml"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VALUES="${ROOT}/deploy/kind/values"

log() { printf '==> %s\n' "$*"; }

need() {
  for tool in "$@"; do
    command -v "${tool}" >/dev/null 2>&1 || { echo "dev-up: ${tool} is not on PATH" >&2; exit 1; }
  done
}

if [[ "${1:-}" == "--down" ]]; then
  need kind
  kind delete cluster --name "${CLUSTER}"
  exit 0
fi
if [[ $# -gt 0 ]]; then
  echo "usage: scripts/dev-up.sh [--down]" >&2
  exit 2
fi

need docker kind kubectl helm

if kind get clusters | grep -qx "${CLUSTER}"; then
  log "reusing kind cluster ${CLUSTER}"
else
  log "creating kind cluster ${CLUSTER}"
  kind create cluster --name "${CLUSTER}" --image "${KIND_NODE_IMAGE}" --config "${ROOT}/deploy/kind/kind-config.yaml"
fi
kubectl config use-context "kind-${CLUSTER}" >/dev/null

log "helm repositories"
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts --force-update >/dev/null
helm repo add grafana https://grafana.github.io/helm-charts --force-update >/dev/null
helm repo add chaos-mesh https://charts.chaos-mesh.org --force-update >/dev/null
helm repo update >/dev/null

log "kube-prometheus-stack ${KPS_CHART_VERSION} (slim)"
helm upgrade --install kps prometheus-community/kube-prometheus-stack --version "${KPS_CHART_VERSION}" \
  --namespace monitoring --create-namespace --values "${VALUES}/kube-prometheus-stack.yaml" --wait --timeout 10m

log "Loki ${LOKI_CHART_VERSION} (single binary) and Alloy ${ALLOY_CHART_VERSION}"
helm upgrade --install loki grafana/loki --version "${LOKI_CHART_VERSION}" \
  --namespace monitoring --values "${VALUES}/loki.yaml" --wait --timeout 10m
helm upgrade --install alloy grafana/alloy --version "${ALLOY_CHART_VERSION}" \
  --namespace monitoring --values "${VALUES}/alloy.yaml" --wait --timeout 5m

log "Chaos Mesh ${CHAOS_MESH_CHART_VERSION}"
helm upgrade --install chaos-mesh chaos-mesh/chaos-mesh --version "${CHAOS_MESH_CHART_VERSION}" \
  --namespace chaos-mesh --create-namespace --values "${VALUES}/chaos-mesh.yaml" --wait --timeout 10m

log "Online Boutique ${BOUTIQUE_VERSION} in namespace boutique"
kubectl create namespace boutique --dry-run=client -o yaml | kubectl apply -f - >/dev/null
kubectl apply --namespace boutique -f "${BOUTIQUE_MANIFESTS}" >/dev/null
kubectl wait --namespace boutique --for=condition=Available deployment --all --timeout=10m

# The chart needs an image the cluster can pull and the `sherlog` Secret (database_url, alertmanager_token,
# api_read_token, groq_api_key), so it is installed only when asked:
#   docker build -t sherlog:dev . && kind load docker-image sherlog:dev --name sherlog
#   SHERLOG_IMAGE=sherlog:dev scripts/dev-up.sh
if [[ -n "${SHERLOG_IMAGE:-}" ]]; then
  log "Sherlog chart (${SHERLOG_IMAGE})"
  helm template sherlog "${ROOT}/deploy/helm/sherlog" --namespace sherlog --set namespace.create=true \
    --show-only templates/namespace.yaml | kubectl apply -f - >/dev/null
  kubectl -n sherlog get secret sherlog >/dev/null || { echo "dev-up: create secret sherlog in namespace sherlog first" >&2; exit 1; }
  # kind's ranges: pods 10.244/16, services 10.96/12, and the API server on the docker network.
  helm upgrade --install sherlog "${ROOT}/deploy/helm/sherlog" --namespace sherlog --wait \
    --set image.repository="${SHERLOG_IMAGE%:*}" --set image.tag="${SHERLOG_IMAGE##*:}" \
    --set 'networkPolicy.clusterCIDRs={10.244.0.0/16,10.96.0.0/12}' \
    --set 'networkPolicy.apiServerCIDRs={172.16.0.0/12}'
else
  log "SHERLOG_IMAGE unset: Sherlog itself is not installed (record.py runs it in-process)"
fi

cat <<EOF

Cluster ${CLUSTER} is up. For evals/live/record.py, forward Prometheus and Loki and point Sherlog at them:

  kubectl -n monitoring port-forward svc/kps-kube-prometheus-stack-prometheus 9090:9090 &
  kubectl -n monitoring port-forward svc/loki 3100:3100 &
  export SHERLOG_PROMETHEUS_URL=http://localhost:9090 SHERLOG_LOKI_URL=http://localhost:3100

Let Online Boutique's load generator run for a day before recording: loki_query compares every window with
the same window 24 h earlier.
EOF
