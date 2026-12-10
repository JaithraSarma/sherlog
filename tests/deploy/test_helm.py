"""The Helm chart over `helm template` output: read-only RBAC, hardened pods, default-deny network."""

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "sherlog"
BOOTSTRAP = ROOT / "deploy" / "k3s-bootstrap" / "bootstrap.sh"
HELM = shutil.which("helm")

pytestmark = pytest.mark.skipif(HELM is None, reason="helm is not installed; CI renders the chart with helm")

READ_VERBS = {"get", "list", "watch"}
# The plan's list, exactly: what the tools read and nothing else.
GRANTED = {
    "": {"pods", "events", "configmaps", "services", "endpoints", "nodes", "namespaces"},
    "apps": {"deployments", "replicasets", "statefulsets", "daemonsets"},
    "autoscaling": {"horizontalpodautoscalers"},
    "networking.k8s.io": {"ingresses"},
}


IMAGE = ("--set", "image.repository=ghcr.io/example/sherlog")


def _helm(*args: str) -> subprocess.CompletedProcess[str]:
    assert HELM is not None
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        [HELM, "template", "sherlog", str(CHART), "--namespace", "sherlog", *IMAGE, *args],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture(scope="module")
def docs() -> list[dict[str, Any]]:
    # Every optional template on, so every resource is asserted.
    rendered = _helm("--set", "namespace.create=true", "--set", "ingress.enabled=true")
    assert rendered.returncode == 0, rendered.stderr
    return [doc for doc in yaml.safe_load_all(rendered.stdout) if doc]


def _of_kind(docs: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [doc for doc in docs if doc["kind"] == kind]


def _pod_specs(docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    specs = {}
    for doc in docs:
        if doc["kind"] in ("Deployment", "Job"):
            specs[doc["metadata"]["name"]] = doc["spec"]["template"]["spec"]
        elif doc["kind"] == "CronJob":
            specs[doc["metadata"]["name"]] = doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    return specs


def test_rbac_is_read_only_and_exactly_the_planned_resources(docs: list[dict[str, Any]]) -> None:
    roles = _of_kind(docs, "ClusterRole") + _of_kind(docs, "Role")
    assert len(roles) == 1
    granted: dict[str, set[str]] = {}
    for rule in roles[0]["rules"]:
        assert set(rule["verbs"]) <= READ_VERBS, rule
        assert "resourceNames" not in rule and "nonResourceURLs" not in rule
        for group in rule["apiGroups"]:
            granted.setdefault(group, set()).update(rule["resources"])
    assert granted == GRANTED
    every = set().union(*granted.values())
    # Spelled out although implied by the equality above: these are the grants that would break read-only.
    assert not every & {"secrets", "pods/exec", "pods/log", "pods/attach", "pods/portforward", "*"}


def test_only_the_worker_gets_a_short_lived_projected_token(docs: list[dict[str, Any]]) -> None:
    (account,) = _of_kind(docs, "ServiceAccount")
    assert account["automountServiceAccountToken"] is False
    specs = _pod_specs(docs)
    assert set(specs) == {"sherlog-api", "sherlog-worker", "sherlog-migrate", "sherlog-maintain"}
    for name, spec in specs.items():
        assert spec["automountServiceAccountToken"] is False, name
        projected = [v for v in spec["volumes"] if "projected" in v]
        if name != "sherlog-worker":
            assert not projected, name
            continue
        (volume,) = projected
        (token,) = [
            s["serviceAccountToken"] for s in volume["projected"]["sources"] if "serviceAccountToken" in s
        ]
        assert token["expirationSeconds"] == 3600
        (container,) = spec["containers"]
        mounts = {m["name"]: m["mountPath"] for m in container["volumeMounts"]}
        assert mounts[volume["name"]] == "/var/run/secrets/kubernetes.io/serviceaccount"


def test_every_pod_is_hardened_for_pss_restricted(docs: list[dict[str, Any]]) -> None:
    for name, spec in _pod_specs(docs).items():
        pod = spec["securityContext"]
        assert pod["runAsNonRoot"] is True, name
        assert pod["seccompProfile"] == {"type": "RuntimeDefault"}, name
        for container in spec["containers"]:
            ctx = container["securityContext"]
            assert ctx["readOnlyRootFilesystem"] is True, name
            assert ctx["allowPrivilegeEscalation"] is False, name
            assert ctx["capabilities"]["drop"] == ["ALL"], name
            assert "memory" in container["resources"]["limits"], name
            mounts = {m["mountPath"] for m in container["volumeMounts"]}
            assert {"/tmp", "/var/run/secrets/sherlog"} <= mounts, name  # noqa: S108 - an emptyDir mount path


def test_secrets_reach_pods_only_as_files(docs: list[dict[str, Any]]) -> None:
    for name, spec in _pod_specs(docs).items():
        for container in spec["containers"]:
            assert "envFrom" not in container, name
            for env in container["env"]:
                assert "valueFrom" not in env, (name, env["name"])
                if any(
                    word in env["name"] for word in ("TOKEN", "SECRET", "SALT", "API_KEY", "DATABASE_URL")
                ):
                    assert env["name"].endswith("_FILE"), (name, env["name"])
                    assert env["value"].startswith("/var/run/secrets/sherlog/"), (name, env["name"])
    assert not _of_kind(docs, "Secret")


def _mounted_keys(spec: dict[str, Any]) -> set[str]:
    (secret,) = [v["secret"] for v in spec["volumes"] if "secret" in v]
    return {item["key"] for item in secret["items"]}


def test_each_component_mounts_only_the_secrets_its_code_reads(docs: list[dict[str, Any]]) -> None:
    specs = _pod_specs(docs)
    assert _mounted_keys(specs["sherlog-api"]) == {"database_url", "alertmanager_token", "api_read_token"}
    assert _mounted_keys(specs["sherlog-worker"]) == {"database_url", "groq_api_key"}
    assert _mounted_keys(specs["sherlog-migrate"]) == {"database_url"}
    assert _mounted_keys(specs["sherlog-maintain"]) == {"database_url"}
    # Only the worker calls a model, so only it gets the provider list.
    for name, spec in specs.items():
        names = {env["name"] for env in spec["containers"][0]["env"]}
        assert ("SHERLOG_LLM_PROVIDERS" in names) == (name == "sherlog-worker"), name


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        ("secret.files.api={database_url,groq_api_key}", "is not read by the api component"),
        ("secret.files.worker={database_url,api_read_token}", "is not read by the worker component"),
        ("secret.files.jobs={alertmanager_token}", "must include database_url"),
    ],
)
def test_a_secret_listed_for_the_wrong_component_fails_the_render(setting: str, message: str) -> None:
    rendered = _helm("--set", setting)
    assert rendered.returncode != 0
    assert message in rendered.stderr


def test_the_image_repository_is_required() -> None:
    rendered = _helm("--set", "image.repository=")
    assert rendered.returncode != 0
    assert "image.repository is required" in rendered.stderr


def test_the_ingress_exposes_only_the_v1_api(docs: list[dict[str, Any]]) -> None:
    (ingress,) = _of_kind(docs, "Ingress")
    paths = [p["path"] for rule in ingress["spec"]["rules"] for p in rule["http"]["paths"]]
    assert paths == ["/v1/"]


def test_api_and_worker_metrics_are_scraped_from_the_monitoring_namespace(docs: list[dict[str, Any]]) -> None:
    (monitor,) = _of_kind(docs, "PodMonitor")
    assert {e["port"] for e in monitor["spec"]["podMetricsEndpoints"]} == {"http", "metrics"}
    policies = {doc["metadata"]["name"]: doc["spec"] for doc in _of_kind(docs, "NetworkPolicy")}
    for name in ("sherlog-api", "sherlog-worker"):
        sources = {
            peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]
            for rule in policies[name]["ingress"]
            for peer in rule["from"]
        }
        assert "monitoring" in sources, name


def test_a_secret_in_plain_config_fails_the_render() -> None:
    rendered = _helm("--set", "config.SHERLOG_GITHUB_TOKEN=ghp_x")
    assert rendered.returncode != 0
    assert "looks like a secret" in rendered.stderr


def test_network_is_default_deny_with_explicit_allows(docs: list[dict[str, Any]]) -> None:
    policies = {doc["metadata"]["name"]: doc["spec"] for doc in _of_kind(docs, "NetworkPolicy")}
    deny = policies.pop("sherlog-default-deny")
    assert deny == {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}
    for name, spec in policies.items():
        assert spec["podSelector"]["matchLabels"]["app.kubernetes.io/name"] == "sherlog", name
    # Only the worker may reach the kube-apiserver and the monitoring namespace.
    worker_ports = {p["port"] for rule in policies["sherlog-worker"]["egress"] for p in rule["ports"]}
    assert {6443, 9090, 3100} <= worker_ports
    common = policies["sherlog-egress-common"]["egress"]
    external = [rule for rule in common if "ipBlock" in rule["to"][0]]
    (rule,) = external
    assert set(rule["to"][0]["ipBlock"]["except"]) == {"10.42.0.0/16", "10.43.0.0/16"}
    assert 6443 not in {p["port"] for p in rule["ports"]}


def test_namespace_enforces_pss_restricted(docs: list[dict[str, Any]]) -> None:
    (namespace,) = _of_kind(docs, "Namespace")
    labels = namespace["metadata"]["labels"]
    for mode in ("enforce", "audit", "warn"):
        assert labels[f"pod-security.kubernetes.io/{mode}"] == "restricted"


def test_bootstrap_applies_the_same_namespace_labels_as_the_chart(docs: list[dict[str, Any]]) -> None:
    # bootstrap.sh cannot render the chart (the VM has no helm), so it carries its own copy of the namespace.
    script = BOOTSTRAP.read_text(encoding="utf-8")
    heredoc = script.split("apply -f - >/dev/null <<'EOF'\n", 1)[1].split("\nEOF\n", 1)[0]
    (bootstrap_ns,) = [d for d in yaml.safe_load_all(heredoc) if d["metadata"]["name"] == "sherlog"]
    (chart_ns,) = _of_kind(docs, "Namespace")
    assert bootstrap_ns["metadata"]["labels"] == chart_ns["metadata"]["labels"]


def test_migrate_is_a_pre_install_and_pre_upgrade_hook(docs: list[dict[str, Any]]) -> None:
    (job,) = _of_kind(docs, "Job")
    assert job["metadata"]["annotations"]["helm.sh/hook"] == "pre-install,pre-upgrade"
    (deployment,) = [d for d in _of_kind(docs, "Deployment") if d["metadata"]["name"] == "sherlog-worker"]
    assert deployment["spec"]["replicas"] == 1


MEMORY_ON = (
    "--set",
    "memory.enabled=true",
    "--set",
    "secret.files.worker={database_url,groq_api_key,cf_api_token}",
    "--set",
    "secret.files.jobs={database_url,cf_api_token}",
    "--set",
    "config.SHERLOG_CF_ACCOUNT_ID=0123456789abcdef0123456789abcdef",
)


def _env(spec: dict[str, Any]) -> dict[str, str]:
    return {env["name"]: env["value"] for env in spec["containers"][0]["env"]}


def test_forwarded_addresses_are_believed_only_from_the_configured_proxies(
    docs: list[dict[str, Any]],
) -> None:
    assert "SHERLOG_FORWARDED_ALLOW_IPS" not in _env(_pod_specs(docs)["sherlog-api"])
    rendered = _helm("--set", "api.forwardedAllowIps=10.42.0.0/16")
    assert rendered.returncode == 0, rendered.stderr
    specs = _pod_specs([doc for doc in yaml.safe_load_all(rendered.stdout) if doc])
    assert _env(specs["sherlog-api"])["SHERLOG_FORWARDED_ALLOW_IPS"] == "10.42.0.0/16"
    assert "SHERLOG_FORWARDED_ALLOW_IPS" not in _env(specs["sherlog-worker"])


def test_maintain_is_not_retried(docs: list[dict[str, Any]]) -> None:
    # A memory-upkeep failure exits 1 after retention ran; retrying would only repeat both.
    [cron] = _of_kind(docs, "CronJob")
    assert cron["spec"]["jobTemplate"]["spec"]["backoffLimit"] == 0


def test_memory_off_keeps_maintain_off_the_cluster(docs: list[dict[str, Any]]) -> None:
    specs = _pod_specs(docs)
    assert all("SHERLOG_MEMORY_ENABLED" not in _env(spec) for spec in specs.values())
    policies = {doc["metadata"]["name"] for doc in _of_kind(docs, "NetworkPolicy")}
    assert "sherlog-maintain" not in policies


def test_memory_on_gives_maintain_a_short_lived_token_and_only_an_apiserver_route() -> None:
    rendered = _helm(*MEMORY_ON)
    assert rendered.returncode == 0, rendered.stderr
    docs = [doc for doc in yaml.safe_load_all(rendered.stdout) if doc]
    specs = _pod_specs(docs)
    for name, spec in specs.items():
        assert spec["automountServiceAccountToken"] is False, name
        projected = [v for v in spec["volumes"] if "projected" in v]
        assert bool(projected) == (name in {"sherlog-worker", "sherlog-maintain"}), name
        if not projected:
            continue
        (token,) = [
            s["serviceAccountToken"]
            for s in projected[0]["projected"]["sources"]
            if "serviceAccountToken" in s
        ]
        assert token["expirationSeconds"] == 3600
        mounts = {m["name"]: m["mountPath"] for m in spec["containers"][0]["volumeMounts"]}
        assert mounts["kube-api-access"] == "/var/run/secrets/kubernetes.io/serviceaccount"
    # The same read-only ServiceAccount the worker uses, bound to the one read-only ClusterRole.
    assert specs["sherlog-maintain"]["serviceAccountName"] == specs["sherlog-worker"]["serviceAccountName"]
    (binding,) = _of_kind(docs, "ClusterRoleBinding")
    assert binding["subjects"][0]["name"] == specs["sherlog-maintain"]["serviceAccountName"]
    # One switch reaches the worker and maintain; the Cloudflare token reaches maintain but never migrate.
    assert {n for n, s in specs.items() if _env(s).get("SHERLOG_MEMORY_ENABLED") == "true"} == {
        "sherlog-worker",
        "sherlog-maintain",
    }
    assert _mounted_keys(specs["sherlog-maintain"]) == {"database_url", "cf_api_token"}
    assert _mounted_keys(specs["sherlog-migrate"]) == {"database_url"}
    assert "SHERLOG_CF_API_TOKEN_FILE" not in _env(specs["sherlog-migrate"])
    policies = {doc["metadata"]["name"]: doc["spec"] for doc in _of_kind(docs, "NetworkPolicy")}
    maintain = policies["sherlog-maintain"]
    assert maintain["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == "maintain"
    assert maintain["policyTypes"] == ["Egress"]
    (rule,) = maintain["egress"]
    assert [peer["ipBlock"]["cidr"] for peer in rule["to"]] == ["10.0.0.0/16"]
    assert {p["port"] for p in rule["ports"]} == {6443, 443}


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--set", "memory.enabled=true"), "memory.enabled needs cf_api_token in secret.files.worker"),
        (MEMORY_ON[:4] + MEMORY_ON[6:], "memory.enabled needs cf_api_token in secret.files.jobs"),
        (MEMORY_ON[:6], "memory.enabled needs config.SHERLOG_CF_ACCOUNT_ID"),
        (
            ("--set", "config.SHERLOG_MEMORY_ENABLED=true"),
            "set memory.enabled, not config.SHERLOG_MEMORY_ENABLED",
        ),
    ],
)
def test_memory_misconfiguration_fails_the_render(args: tuple[str, ...], message: str) -> None:
    rendered = _helm(*args)
    assert rendered.returncode != 0
    assert message in rendered.stderr
