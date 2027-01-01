"""Shared pytest fixtures: isolate Agent-Ready state per test."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_agent_access(monkeypatch, tmp_path):
    monkeypatch.setenv("QUORUMRELAY_TESTING", "1")
    monkeypatch.setenv("QUORUMRELAY_AGENT_ACCESS_PATH", str(tmp_path / "agent-access.json"))
    for name in (
        "TOWNLIGHT_PROFILE_ROOT",
        "QUORUMRELAY_PUBLIC_AGENTS_ENABLED",
        "QUORUMRELAY_AI_TRAINING_ALLOWED",
        "QUORUMRELAY_DELEGATED_AGENTS_ENABLED",
        "QUORUMRELAY_AGENT_RATE_LIMIT_PER_MINUTE",
    ):
        monkeypatch.delenv(name, raising=False)
    yield
