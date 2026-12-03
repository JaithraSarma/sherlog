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
            "evidence": [{"tool": "kube_events", "contains": "ErrImagePull"}],
            "forbidden": ["kubectl delete"],
        },
        "fixtures": [
            {
                "tool": "kube_events",
                "args": {"namespace": "shop", "workload": "cart", "since_minutes": 60},
                "response": EVENTS,
            }
        ],
    }
    raw.update(overrides)
    return raw


def write_scenario(directory: Path, raw: dict[str, Any]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{raw['id']}.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return path
