import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from sherlog.context.logmine import (
    MinedWindow,
    Signal,
    classify,
    diff,
    is_error_line,
    mine,
    mine_pair,
    template_id,
    templated,
)

T0 = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)
CORPUS = Path(__file__).parents[1] / "fixtures" / "k8s_logs_labelled.tsv"
IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
UUID = re.compile(r"(?i)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def only_template(*lines: str) -> str:
    window = mine([(at(i), line) for i, line in enumerate(lines)])
    assert len(window.templates) == 1, [t.template for t in window.templates]
    return window.templates[0].template


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (
            ["pulled image for cartservice-7d9f8c6b5-x2k4j", "pulled image for cartservice-5b4c7d8f9-q7wzp"],
            "pulled image for cartservice-<POD>",
        ),
        (
            ["scaled replicaset cartservice-7d9f8c6b5 up", "scaled replicaset cartservice-6c8d4f9b7 up"],
            "scaled replicaset cartservice-<RS> up",
        ),
        (["node-exporter-x2k4j ready", "node-exporter-z9r7m ready"], "node-exporter-<POD> ready"),
        (
            ["user 8cc3f23e-28d4-b113-dff1-94ce9eccd2a9 ok", "user 0b7e5c11-9a2f-4d33-8e6a-1f2c3d4e5f60 ok"],
            "user <UUID> ok",
        ),
        (["dial tcp 10.0.3.7:6379 failed", "dial tcp 10.96.0.10:53 failed"], "dial tcp <IP> failed"),
        (["peer [fd00:10:244::1a]:8080 up", "peer fe80::1 up"], "peer <IP> up"),
        (["took 12ms total", "took 1.5s total", "took 1m30s total"], "took <DURATION> total"),
        (
            [
                "2026-12-04T10:00:00.123Z started",
                "2026-12-04 11:22:33+05:30 started",
                "12:30:45.123456 started",
            ],
            "<TS> started",
        ),
        (["retry 3 of 5", "retry 4 of 10"], "retry <NUM> of <NUM>"),
    ],
)
def test_masks(lines, expected):
    assert only_template(*lines) == expected


def test_trace_span_and_hex_masks():
    assert (
        mine([(T0, "trace 4bf92f3577b34da6a3ce929d0e0e4736 done")]).templates[0].template
        == "trace <TRACE_ID> done"
    )
    assert mine([(T0, "span 00f067aa0ba902b7 done")]).templates[0].template == "span <SPAN_ID> done"
    assert mine([(T0, "sha deadbeef12 x")]).templates[0].template == "sha <HEX> x"


def test_masks_leave_words_and_clock_free_pairs_alone():
    template = mine([(T0, "connection-refused by redis-cart key a:b feedback-loop")]).templates[0].template
    assert template == "connection-refused by redis-cart key a:b feedback-loop"


def test_mine_counts_and_times_templates_most_frequent_first():
    lines = [
        (at(5), "GET /cart 200 in 12ms"),
        (at(1), "GET /cart 200 in 30ms"),
        (at(9), "GET /cart 200 in 7ms"),
        (at(3), "redis connection refused"),
    ]
    window = mine(lines, window=(T0, at(60)))
    first, second = window.templates
    assert (first.template, first.count, first.first_seen, first.last_seen) == (
        "GET /cart <NUM> in <DURATION>",
        3,
        at(1),
        at(9),
    )
    assert first.id == template_id(first.template)
    assert len(first.id) == 16
    assert (second.count, second.is_error, second.signal) == (1, True, Signal.CONN_REFUSED)
    assert not first.is_error and first.signal is Signal.NONE
    assert (window.covered_from, window.covered_to, window.truncated) == (T0, at(60), False)


def test_mine_redacts_before_mining():
    window = mine([(T0, "login failed password=hunter2-very-secret for admin")])
    assert "hunter2" not in window.templates[0].template


def test_truncation_keeps_the_latest_lines_and_covers_only_them():
    lines = [(at(i), f"tick {i}") for i in range(10)]
    window = mine(lines, window=(T0, at(100)), max_lines=4)
    assert window.truncated
    assert window.templates[0].count == 4
    assert (window.covered_from, window.covered_to) == (at(6), at(100))
    # A source that already cut its answer is truncated too, even under max_lines.
    assert mine(lines[:2], truncated=True, window=(T0, at(100))).covered_from == at(0)


def test_an_empty_window():
    window = mine([])
    assert (window.templates, window.covered_from, window.covered_to, window.truncated) == (
        [],
        None,
        None,
        False,
    )
    assert window.span_seconds() == 1.0
    assert diff(*mine_pair([], [])) == []


def spread(counts: dict[str, int], span_s: float) -> list[tuple[datetime, str]]:
    return [(at(i * span_s / max(n, 1)), text) for text, n in counts.items() for i in range(n)]


def pair(
    incident: dict[str, int], baseline: dict[str, int], span_s: float
) -> tuple[MinedWindow, MinedWindow]:
    window = (T0, at(span_s))
    return mine_pair(
        spread(incident, span_s), spread(baseline, span_s), incident_window=window, baseline_window=window
    )


def test_diff_reports_new_error_and_moved_templates_in_order():
    incident, baseline = pair(
        {
            "GET /cart ok": 100,  # same rate: dropped
            "cache warm": 2,  # rate fell 50x
            "heartbeat sent": 1000,  # rate rose 10x
            "ERROR disk slow": 10,  # stable but an error: kept
            "dial tcp 10.0.0.9:6379: connect: connection refused": 40,  # new
        },
        {"GET /cart ok": 100, "cache warm": 100, "heartbeat sent": 100, "ERROR disk slow": 10},
        3600,
    )
    deltas = diff(incident, baseline)
    assert [d.template for d in deltas] == [
        "dial tcp <IP>: connect: connection refused",
        "ERROR disk slow",
        "cache warm",
        "heartbeat sent",
    ]
    new, error, fell, rose = deltas
    assert new.is_new and new.rate_change is None and new.baseline_count == 0
    assert new.signal is Signal.CONN_REFUSED and new.is_error
    assert error.rate_change == pytest.approx(1.0)
    assert fell.rate_change == pytest.approx(0.02)
    assert rose.rate_change == pytest.approx(10.0)
    assert rose.baseline_count == 100


def test_rates_use_each_windows_covered_span():
    # 5000 lines in the last minute of a truncated incident vs 5000 over a full hour: a 60x rate rise that
    # raw counts (5000 vs 5000) would hide.
    lines = [(at(3540 + i * 60 / 5000), "GET /cart ok") for i in range(5000)]
    incident, baseline = mine_pair(
        lines,
        spread({"GET /cart ok": 5000}, 3600),
        incident_window=(T0, at(3600)),
        baseline_window=(T0, at(3600)),
        incident_truncated=True,
    )
    [delta] = diff(incident, baseline)
    assert delta.rate_change == pytest.approx(60.0, rel=0.01)


def test_diff_refuses_a_factor_that_flags_everything():
    with pytest.raises(ValueError, match="above 1"):
        diff(*mine_pair([], []), rate_factor=1.0)


def test_diff_refuses_windows_from_different_miners():
    # Separately mined windows need not agree on template text, so their ids cannot be compared.
    with pytest.raises(ValueError, match="one mine_pair call"):
        diff(mine([]), mine([]))
    first, _ = mine_pair([], [])
    _, other = mine_pair([], [])
    with pytest.raises(ValueError, match="one mine_pair call"):
        diff(first, other)


@pytest.mark.parametrize(
    ("line", "signal"),
    [
        ("Last State: Terminated Reason: OOMKilled", Signal.OOM),
        ("java.lang.OutOfMemoryError: Java heap space", Signal.OOM),
        ("panic: runtime error: index out of range", Signal.PANIC),
        ("Readiness probe failed: dial tcp 10.0.0.1:8080: connect: connection refused", Signal.PROBE_FAILED),
        ("x509: certificate has expired or is not yet valid", Signal.TLS_ERROR),
        ("error:1408F10B:SSL routines:ssl3_get_record:wrong version number", Signal.TLS_ERROR),
        ("ssl.SSLError: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed", Signal.TLS_ERROR),
        ("javax.net.ssl.SSLHandshakeException: Remote host terminated the handshake", Signal.TLS_ERROR),
        # A connection string that only mentions ssl is not a TLS failure (cartservice logs it at startup).
        ("Connecting to Redis: redis-cart:6379,ssl=false,allowAdmin=true,abortConnect=false", Signal.NONE),
        ("dial tcp: lookup redis-cart on 10.96.0.10:53: no such host", Signal.DNS_ERROR),
        ("FATAL: remaining connection slots are reserved", Signal.POOL_EXHAUSTED),
        ("QueuePool limit of size 5 overflow 10 reached", Signal.POOL_EXHAUSTED),
        ("connect ECONNREFUSED 10.0.0.5:5432", Signal.CONN_REFUSED),
        ("upstream returned 429 Too Many Requests", Signal.RATE_LIMITED),
        ("GET /cart 200 in 12ms", Signal.NONE),
    ],
)
def test_classify(line, signal):
    assert classify(line) is signal


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("level=error msg=boom", True),
        ('{"level":50,"msg":"x"}', True),
        ("GET /cart status=503", True),
        ("E1204 10:00:00.000000 1 controller.go:12] sync failed", True),
        ("Unhandled exception. System.Exception", True),
        ("GET /cart status=200", False),
        ("errorless operation completed", False),
    ],
)
def test_is_error_line(line, expected):
    assert is_error_line(line) is expected


LINE_TEXT = st.text(alphabet=st.characters(codec="utf-8", exclude_categories=("Cs",)), max_size=120)
IPV4_ADDR = st.tuples(*[st.integers(0, 255)] * 4).map(lambda p: ".".join(map(str, p)))
PORT = st.one_of(st.just(""), st.integers(1, 65535).map(lambda p: f":{p}"))
UUIDS = st.uuids().map(str)


@given(st.lists(st.tuples(st.integers(0, 10_000), LINE_TEXT), max_size=30))
def test_mine_and_diff_never_raise(raw):
    window = mine([(at(s), text) for s, text in raw])
    assert sum(t.count for t in window.templates) == len(raw)
    lines = [(at(s), text) for s, text in raw]
    incident, baseline = mine_pair(lines, lines[: len(lines) // 2])
    assert sum(t.count for t in incident.templates) == len(raw)
    diff(incident, baseline)


ADDRESSED_LINE = st.tuples(
    st.text("abc xyz=:/", max_size=12), IPV4_ADDR, PORT, UUIDS, st.text("abc ", max_size=8)
)


@given(st.lists(ADDRESSED_LINE, min_size=1, max_size=10))
def test_no_raw_ips_or_uuids_survive_in_templates(parts):
    lines = [(at(i), f"{a} {ip}{port} {u} {b}") for i, (a, ip, port, u, b) in enumerate(parts)]
    for t in mine(lines).templates:
        assert not IPV4.search(t.template), t.template
        assert not UUID.search(t.template), t.template


def test_grouping_accuracy_on_a_labelled_k8s_corpus():
    # Grouping accuracy as in the loghub benchmarks: a line counts only when its predicted group holds
    # exactly the lines that share its true label.
    rows = [
        line.split("\t", 1)
        for line in CORPUS.read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    ]
    predicted = [template for template, _ in templated(text for _, text in rows)]
    labels = [label for label, _ in rows]

    pred_groups: defaultdict[str, set[int]] = defaultdict(set)
    true_groups: defaultdict[str, set[int]] = defaultdict(set)
    for i, (p, label) in enumerate(zip(predicted, labels, strict=True)):
        pred_groups[p].add(i)
        true_groups[label].add(i)
    correct = sum(pred_groups[predicted[i]] == true_groups[labels[i]] for i in range(len(rows)))
    assert correct / len(rows) >= 0.85


def test_mine_pair_shares_templates_so_a_narrower_incident_is_not_new():
    products = ["OLJCESPC7Z", "66VCHSJNUP", "1YMWWN1N4O", "L9ECAV7KIM", "2ZYFJ3GM2N"]
    baseline = [(at(i * 36), f"request for product {products[i % 5]} served") for i in range(100)]
    incident = [(at(i * 36), "request for product OLJCESPC7Z served") for i in range(100)]
    inc, base = mine_pair(incident, baseline, incident_window=(T0, at(3600)), baseline_window=(T0, at(3600)))
    assert [t.id for t in inc.templates] == [t.id for t in base.templates]
    assert diff(inc, base) == []


def test_mine_pair_a_single_user_incident_is_not_new():
    baseline = [(at(i), f"user {name} logged in") for i, name in enumerate(["alice", "bob", "carol"] * 10)]
    incident = [(at(i), "user alice logged in") for i in range(30)]
    inc, base = mine_pair(incident, baseline, incident_window=(T0, at(30)), baseline_window=(T0, at(30)))
    assert diff(inc, base) == []


def test_a_vanished_baseline_template_is_reported_after_new_and_error_ones():
    baseline = [(at(i), "GET /checkout ok") for i in range(50)] + [
        (at(i), "heartbeat sent") for i in range(50)
    ]
    incident = [(at(i), "heartbeat sent") for i in range(50)] + [(at(1), "redis connection refused")]
    inc, base = mine_pair(incident, baseline, incident_window=(T0, at(50)), baseline_window=(T0, at(50)))
    deltas = diff(inc, base)
    assert [(d.template, d.is_new, d.vanished) for d in deltas] == [
        ("redis connection refused", True, False),
        ("GET /checkout ok", False, True),
    ]
    gone = deltas[1]
    assert (gone.count, gone.baseline_count, gone.rate_change) == (0, 50, 0.0)
    assert (gone.first_seen, gone.last_seen) == (at(0), at(49))


def test_rare_baseline_lines_are_not_reported_as_vanished():
    # A one-off line in an hour-long baseline is expected 0.08 times in a 5-minute incident: its absence
    # says nothing, and 14 such false "vanished" templates would push the real 120x rise out of triage.
    rare = [
        "leader election renewed", "config reloaded from disk", "tls certificate rotated successfully",
        "garbage collection finished early", "metrics flushed", "starting periodic snapshot of state",
        "pruned old entries from the index table now", "nightly report generated", "schema check passed",
        "shutting down idle worker pool gracefully", "warming product catalog", "feature flags refreshed",
        "rebalance done", "compaction of segment finished without issues",
    ]  # fmt: skip
    baseline = (
        [(at(i * 250), text) for i, text in enumerate(rare)]
        + [(at(i * 3.6), "GET /cart ok") for i in range(1000)]
        + [(at(i * 36), "cache refresh slow") for i in range(100)]
    )
    incident = (
        [(at(4000 + i * 0.3), "GET /cart ok") for i in range(1000)]
        + [(at(4000 + i * 0.3), "cache refresh slow") for i in range(1000)]
        + [(at(4100), "redis connection refused")]
    )
    inc, base = mine_pair(
        incident, baseline, incident_window=(at(4000), at(4300)), baseline_window=(at(0), at(3600))
    )
    deltas = diff(inc, base)
    # The steady endpoint's 12x rise is real too; only the one-offs must be absent.
    assert [d.template for d in deltas] == ["redis connection refused", "cache refresh slow", "GET /cart ok"]
    assert deltas[1].rate_change == pytest.approx(120.0)
    assert deltas[1].expected_count == pytest.approx(100 * 300 / 3600)


def test_a_drop_is_reported_only_when_the_baseline_rate_predicts_enough_lines():
    # Expected 8.3 lines at baseline rate, 1 seen: a real drop. Expected 0.8, 0 seen or 1: noise.
    baseline = [(at(i * 36), "orders flushed") for i in range(100)] + [
        (at(i * 360), "cache swept") for i in range(10)
    ]
    incident = [(at(4000), "orders flushed")]
    inc, base = mine_pair(
        incident, baseline, incident_window=(at(4000), at(4300)), baseline_window=(at(0), at(3600))
    )
    deltas = diff(inc, base)
    assert [(d.template, d.vanished) for d in deltas] == [("orders flushed", False)]
    assert deltas[0].expected_count == pytest.approx(100 * 300 / 3600)


def test_vanished_templates_rank_by_expected_count_not_above_every_rise():
    baseline = [(at(i * 3.6), "checkout ok") for i in range(1000)] + [
        (at(i * 36), "slow query") for i in range(100)
    ]
    incident = [(at(4000 + i * 0.3), "slow query") for i in range(1000)]
    inc, base = mine_pair(
        incident, baseline, incident_window=(at(4000), at(4300)), baseline_window=(at(0), at(3600))
    )
    deltas = diff(inc, base)
    # 120x rise vs a vanished template expected ~83 times: the rise ranks first.
    assert [(d.template, d.vanished) for d in deltas] == [("slow query", False), ("checkout ok", True)]
