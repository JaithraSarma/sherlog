"""Kubernetes name grammar, shared by tools, alert parsing and the queue without pulling in the k8s client."""

import re
from typing import Annotated

from pydantic import StringConstraints

_DNS_LABEL = r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?"
# Model-chosen names go into API paths and label selectors, so they are held to what Kubernetes itself allows.
Namespace = Annotated[str, StringConstraints(pattern=rf"^{_DNS_LABEL}$", max_length=63)]
ObjectName = Annotated[str, StringConstraints(pattern=rf"^{_DNS_LABEL}(?:\.{_DNS_LABEL})*$", max_length=253)]
OBJECT_NAME = re.compile(rf"{_DNS_LABEL}(?:\.{_DNS_LABEL})*")

# Controllers name pods from this alphabet (no vowels, no 0/1/3), which is what lets a generated suffix be
# told apart from a word in the workload name.
_SAFE = "bcdfghjklmnpqrstvwxz2456789"
POD_SUFFIX = re.compile(f"[{_SAFE}]{{5}}")
TEMPLATE_HASH = re.compile(f"[{_SAFE}]{{6,10}}")
