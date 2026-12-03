"""Default policy and receipts follow the profile a call runs for, not the profile that launched Hermes."""

from __future__ import annotations

import pytest

from arcade_for_hermes.runtime import Runtime

hermes_constants = pytest.importorskip("hermes_constants")


def test_defaults_follow_the_active_profile_and_explicit_paths_still_win(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    child = home / "profiles" / "cio"
    for h in (home, child):
        (h / "arcade").mkdir(parents=True)
        (h / "arcade" / "policy.yaml").write_text("version: 1\nroles: {}\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    rt = Runtime(cron_check=lambda: False)
    assert rt.policies.path() == home / "arcade" / "policy.yaml"
    assert rt.receipts_path.is_relative_to(home) and not rt.receipts_path.is_relative_to(home / "profiles")
    token = hermes_constants.set_hermes_home_override(str(child))
    try:
        assert rt.policies.path() == child / "arcade" / "policy.yaml"
        assert rt.receipts_path == child / "plugin-data" / "arcade-for-hermes" / "receipts.jsonl"
        assert rt.halt.path.parent == rt.receipts_path.parent
        shared = Runtime(policy_path=str(home / "arcade" / "policy.yaml"), receipts_path=str(home / "r.jsonl"))
        assert shared.policies.path() == home / "arcade" / "policy.yaml" and shared.receipts_path == home / "r.jsonl"
    finally:
        hermes_constants.reset_hermes_home_override(token)
