from sherlog.vocab import FAMILY, Category, Family

EXPECTED_CATEGORIES = {
    "memory-limit",
    "cpu-throttling",
    "app-crash",
    "image-pull",
    "config-error",
    "missing-secret",
    "readiness-probe",
    "liveness-probe",
    "dns-failure",
    "network-policy",
    "connection-pool-exhaustion",
    "upstream-dependency",
    "noisy-neighbour",
    "node-not-ready",
    "node-pressure",
    "storage",
    "scaling-limit",
    "code-regression",
    "tls-certificate",
    "external-rate-limit",
    "quota-exceeded",
    "scheduling-failure",
    "unknown",
}


def test_category_values_are_exactly_the_controlled_vocabulary():
    assert {c.value for c in Category} == EXPECTED_CATEGORIES


def test_family_values():
    assert {f.value for f in Family} == {
        "resource",
        "availability",
        "config",
        "network",
        "dependency",
        "infrastructure",
        "capacity",
        "unknown",
    }


def test_every_category_maps_to_a_family():
    assert set(FAMILY) == set(Category)
    assert all(isinstance(family, Family) for family in FAMILY.values())


def test_every_family_except_unknown_is_used_by_a_real_category():
    used = {FAMILY[c] for c in Category if c is not Category.UNKNOWN}
    assert used == set(Family) - {Family.UNKNOWN}


def test_unknown_maps_to_unknown():
    assert FAMILY[Category.UNKNOWN] is Family.UNKNOWN


def test_category_parses_from_string():
    assert Category("memory-limit") is Category.MEMORY_LIMIT
    assert Category.MEMORY_LIMIT == "memory-limit"
