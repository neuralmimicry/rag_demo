"""Checks on the Kubernetes manifest that the deploy tooling renders from."""

from __future__ import annotations

import re
from pathlib import Path

MANIFEST = Path(__file__).resolve().parents[1] / "refiner-k8s.yaml"


def _deployment_pod_spec_lines() -> list[str]:
    text = MANIFEST.read_text(encoding="utf-8")
    deployment = next(doc for doc in text.split("\n---") if re.search(r"^kind:\s*Deployment\s*$", doc, re.M))
    lines = deployment.splitlines()
    start = lines.index("    spec:") + 1
    pod_spec = []
    for line in lines[start:]:
        if line.strip() and not line.startswith("      "):
            break
        pod_spec.append(line)
    return pod_spec


def test_refiner_pod_does_not_mount_a_service_account_token():
    # Refiner never calls the Kubernetes API, and project commands share the
    # server's uid, so the token must not be mounted (REFINER-G04).
    top_level = [line for line in _deployment_pod_spec_lines() if re.match(r"^      [A-Za-z]", line)]
    assert "      automountServiceAccountToken: false" in top_level
