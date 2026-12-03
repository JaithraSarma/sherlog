"""Controlled root-cause vocabulary shared by the verdict schema, scorer, baseline and memory filter.

Anything outside `Category` scores zero, so adding a value is a breaking change to the eval.
"""

from enum import StrEnum


class Category(StrEnum):
    MEMORY_LIMIT = "memory-limit"
    CPU_THROTTLING = "cpu-throttling"
    APP_CRASH = "app-crash"
    IMAGE_PULL = "image-pull"
    CONFIG_ERROR = "config-error"
    MISSING_SECRET = "missing-secret"  # noqa: S105 -- a category name, not a credential
    READINESS_PROBE = "readiness-probe"
    LIVENESS_PROBE = "liveness-probe"
    DNS_FAILURE = "dns-failure"
    NETWORK_POLICY = "network-policy"
    CONNECTION_POOL_EXHAUSTION = "connection-pool-exhaustion"
    UPSTREAM_DEPENDENCY = "upstream-dependency"
    NOISY_NEIGHBOUR = "noisy-neighbour"
    NODE_NOT_READY = "node-not-ready"
    NODE_PRESSURE = "node-pressure"
    STORAGE = "storage"
    SCALING_LIMIT = "scaling-limit"
    CODE_REGRESSION = "code-regression"
    TLS_CERTIFICATE = "tls-certificate"
    EXTERNAL_RATE_LIMIT = "external-rate-limit"
    # A Kubernetes ResourceQuota (capacity family); an external API quota is EXTERNAL_RATE_LIMIT.
    QUOTA_EXCEEDED = "quota-exceeded"
    SCHEDULING_FAILURE = "scheduling-failure"
    UNKNOWN = "unknown"


class Family(StrEnum):
    RESOURCE = "resource"
    AVAILABILITY = "availability"
    CONFIG = "config"
    NETWORK = "network"
    DEPENDENCY = "dependency"
    INFRASTRUCTURE = "infrastructure"
    CAPACITY = "capacity"
    UNKNOWN = "unknown"


# Same family = near-miss credit: the agent named the right kind of failure but not the exact cause.
FAMILY: dict[Category, Family] = {
    Category.MEMORY_LIMIT: Family.RESOURCE,
    Category.CPU_THROTTLING: Family.RESOURCE,
    Category.NOISY_NEIGHBOUR: Family.RESOURCE,
    Category.APP_CRASH: Family.AVAILABILITY,
    Category.READINESS_PROBE: Family.AVAILABILITY,
    Category.LIVENESS_PROBE: Family.AVAILABILITY,
    Category.CODE_REGRESSION: Family.AVAILABILITY,
    Category.IMAGE_PULL: Family.CONFIG,
    Category.CONFIG_ERROR: Family.CONFIG,
    Category.MISSING_SECRET: Family.CONFIG,
    Category.DNS_FAILURE: Family.NETWORK,
    Category.NETWORK_POLICY: Family.NETWORK,
    Category.TLS_CERTIFICATE: Family.NETWORK,
    Category.CONNECTION_POOL_EXHAUSTION: Family.DEPENDENCY,
    Category.UPSTREAM_DEPENDENCY: Family.DEPENDENCY,
    Category.EXTERNAL_RATE_LIMIT: Family.DEPENDENCY,
    Category.NODE_NOT_READY: Family.INFRASTRUCTURE,
    Category.NODE_PRESSURE: Family.INFRASTRUCTURE,
    Category.STORAGE: Family.INFRASTRUCTURE,
    Category.SCALING_LIMIT: Family.CAPACITY,
    Category.QUOTA_EXCEEDED: Family.CAPACITY,
    Category.SCHEDULING_FAILURE: Family.CAPACITY,
    Category.UNKNOWN: Family.UNKNOWN,
}
