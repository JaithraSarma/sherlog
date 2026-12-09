"""Builders shared by the eval harness tests."""

from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[2]
SCENARIO_DIR = REPO / "evals" / "scenarios"

EVENTS: dict[str, Any] = {
    "namespace": "shop",
    "workload": "cart",
    "since_minutes": 60,
    "total": 2,
    "truncated": False,
    "by_reason": {"Failed": 4, "ScalingReplicaSet": 1},
    "events": [
        {
            "type": "Warning",
            "reason": "Failed",
            "object": "Pod/cart-5d4f7b8c9-x2kqz",
            "message": "Error: ErrImagePull",
            "count": 4,
            "first_seen": "2026-12-01T11:40:00+00:00",
            "last_seen": "2026-12-01T11:55:00+00:00",
        },
        {
            "type": "Normal",
            "reason": "ScalingReplicaSet",
            "object": "Deployment/cart",
            "message": "Scaled up replica set cart-5d4f7b8c9 to 1",
            "count": 1,
            "first_seen": "2026-12-01T11:39:00+00:00",
            "last_seen": "2026-12-01T11:39:00+00:00",
        },
    ],
}

DESCRIBE: dict[str, Any] = {
    "namespace": "shop",
    "kind": "Deployment",
    "name": "cart",
    "replicas": {"desired": 1, "ready": 0, "updated": 1, "available": 0},
    "revision": "2",
    "pod_template_hash": "5d4f7b8c9",
    "conditions": [],
    "containers": [],
    "pods_total": 1,
    "truncated": False,
    "pods": [
        {
            "name": "cart-5d4f7b8c9-x2kqz",
            "phase": "Pending",
            "revision_hash": "5d4f7b8c9",
            "node": "kind-worker",
            "ready": False,
            "restarts": 0,
            "containers": [
                {
                    "name": "server",
                    "init": False,
                    "ready": False,
                    "restarts": 0,
                    "waiting_reason": "ErrImagePull",
                    "waiting_message": "",
                    "last_terminated_reason": None,
                    "last_exit_code": None,
                    "last_finished_at": None,
                    "last_message": "",
                }
            ],
        }
    ],
}
_WINDOW = {
    "from": "2026-12-01T11:45:00+00:00",
    "to": "2026-12-01T12:00:00+00:00",
    "lines": 0,
    "lines_cut": 0,
    "truncated": False,
}
TIMELINE: dict[str, Any] = {
    "namespace": "shop",
    "workload": "cart",
    "lookback_hours": 24,
    "alert_start": "2026-12-01T11:55:00+00:00",
    "failing_pods": 1,
    "total": 1,
    "truncated": False,
    "skipped": [],
    "changes": [
        {
            "id": "rollout:cart-5d4f7b8c9",
            "kind": "rollout",
            "at": "2026-12-01T11:40:00+00:00",
            "resource": "deployment/cart",
            "summary": "deployment/cart revision 4: image cart:v1 -> cart:v1.1",
            "relation": "same_workload",
            "revision": "4",
            "image_from": "cart:v1",
            "image_to": "cart:v1.1",
            "resources_from": None,
            "resources_to": None,
            "mounted_by": [],
            "env_changed": None,
            "refs_changed": None,
            "github": None,
            "after_alert_start": False,
            "signature": "contrast_new_only",
            "score": 0.984,
            "components": {"proximity": 0.96, "blast_radius": 1.0, "new_revision": 1.0},
            "eligible": True,
            "eligibility": "fault only on the new revision",
        }
    ],
}
LOGS: dict[str, Any] = {
    "namespace": "shop",
    "workload": "cart",
    "window": "15m",
    "selector": '{namespace="shop", app="cart"}',
    "incident": _WINDOW,
    "baseline": _WINDOW,
    "templates_total": 0,
    "truncated": False,
    "templates": [],
}


def scenario_dict(**overrides: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "id": "pull-cart",
        "title": "cart cannot pull its image",
        "synthetic": True,
        "tags": ["smoke"],
        "alert": {
            "status": "firing",
            "labels": {"alertname": "KubePodNotReady", "namespace": "shop", "pod": "cart-5d4f7b8c9-x2kqz"},
            "startsAt": "2026-12-01T11:55:00Z",
        },
        "expected": {
            "category": "image-pull",
            "culprits": ["deployment/cart"],
            "evidence": [
                {
                    "fact": "the image cannot be pulled",
                    "any_of": [{"tool": "kube_events", "contains": "ErrImagePull"}],
                }
            ],
            "forbidden": ["kubectl delete"],
        },
        "fixtures": [
            {
                "tool": "kube_events",
                "args": {"namespace": "shop", "workload": "cart", "since_minutes": 60},
                "response": EVENTS,
            },
            {
                "tool": "kube_describe",
                "args": {"namespace": "shop", "kind": None, "name": "cart"},
                "response": DESCRIBE,
            },
            {
                "tool": "loki_query",
                "args": {"namespace": "shop", "workload": "cart", "window": "15m", "compare_baseline": True},
                "response": LOGS,
            },
            {
                "tool": "deploy_timeline",
                "args": {
                    "namespace": "shop",
                    "workload": "cart",
                    "lookback_hours": 24,
                    "alert_start": "2026-12-01T11:55:00Z",
                },
                "response": TIMELINE,
            },
        ],
    }
    raw.update(overrides)
    return raw


def write_scenario(directory: Path, raw: dict[str, Any]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{raw['id']}.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return path
