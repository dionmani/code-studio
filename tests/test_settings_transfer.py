"""Portable agent settings: snapshot validation, preview, conflict handling, apply."""
import copy

import pytest

from agents_client import settings_transfer as st
from agents_client.models import AgentAdapter, AgentProfile, DefaultTeam, Task, TaskAssignment


def snap(profiles=None, lineup=None):
    return {"schema_version": 1,
            "profiles": profiles if profiles is not None else [
                {"name": "Codex reviewer", "adapter": "codex", "role": "reviewer", "enabled": True,
                 "execution_policy": {"read_only": True, "timeout_seconds": 900}},
                {"name": "Claude builder", "adapter": "claude-code", "role": "implementer", "enabled": True,
                 "execution_policy": {"read_only": False, "timeout_seconds": 600, "allowed_commands": ["npm test"]}}],
            "default_lineup": lineup if lineup is not None else [
                {"profile_key": "claude builder", "role": "implementer"},
                {"profile_key": "codex reviewer", "role": "reviewer"}]}


def go(user, snapshot, choices=None):
    preview = st.preview_transfer(user, snapshot, choices)
    return preview, st.apply_transfer(user, snapshot, choices, preview["ticket"])


@pytest.fixture
def adapters(db):
    for ident in ("codex", "claude-code"):
        AgentAdapter.objects.create(identifier=ident, available=True)


@pytest.mark.django_db
def test_first_pull_creates_profiles_and_lineup_with_local_ids(admin_user, adapters):
    AgentProfile.objects.create(name="Local only", adapter=AgentAdapter.objects.get(identifier="codex"))
    preview, result = go(admin_user, snap())
    assert preview["counts"]["create"] == 2 and preview["destination_only"] == ["Local only"]
    assert result["created"] == 2 and result["lineup_changed"]
    steps = DefaultTeam.objects.get(user=admin_user).steps
    names = [AgentProfile.objects.get(pk=s["profile_id"]).name for s in steps]
    assert names == ["Claude builder", "Codex reviewer"] and [s["role"] for s in steps] == ["implementer", "reviewer"]
    assert AgentProfile.objects.get(name="Claude builder").created_by == admin_user
    assert AgentProfile.objects.filter(name="Local only").exists()  # destination-only profiles are kept


@pytest.mark.django_db
def test_repeat_transfer_changes_nothing(admin_user, adapters):
    go(admin_user, snap())
    preview, result = go(admin_user, snap())
    assert preview["counts"] == {"create": 0, "unchanged": 2, "conflict": 0}
    assert result == {"created": 0, "updated": 0, "lineup_changed": False, "placeholder_agents": []}


@pytest.mark.django_db
def test_conflict_defaults_to_keep_and_replace_updates_in_place(admin_user, adapters):
    go(admin_user, snap())
    mine = AgentProfile.objects.get(name="Codex reviewer")
    mine.role, mine.execution_policy = "tester", {"read_only": False, "timeout_seconds": 60}
    mine.save()
    preview, result = go(admin_user, snap())
    entry = next(e for e in preview["profiles"] if e["key"] == "codex reviewer")
    assert entry["status"] == "conflict" and entry["choice"] == "keep"
    assert {c["field"] for c in entry["changes"]} == {"role", "execution_policy"}
    mine.refresh_from_db()
    assert mine.role == "tester" and result["updated"] == 0
    go(admin_user, snap(), {"profiles": {"codex reviewer": "replace"}})
    mine.refresh_from_db()
    assert (mine.role, mine.execution_policy) == ("reviewer", {"read_only": True, "timeout_seconds": 900})
    assert AgentProfile.objects.get(name="Codex reviewer").pk == mine.pk


@pytest.mark.django_db
def test_task_links_survive_replace(admin_user, adapters, plain_project):
    go(admin_user, snap())
    p = AgentProfile.objects.get(name="Claude builder")
    t = Task.objects.create(project=plain_project, objective="x", requester=admin_user)
    a = TaskAssignment.objects.create(task=t, profile=p, adapter_identifier="claude-code", role="implementer")
    other = snap()
    other["profiles"][1]["role"] = "architect"
    go(admin_user, other, {"profiles": {"claude builder": "replace"}})
    a.refresh_from_db()
    assert a.profile_id == p.pk and AgentProfile.objects.get(pk=p.pk).role == "architect"


@pytest.mark.django_db
def test_unknown_agent_gets_unavailable_placeholder(admin_user, adapters):
    s = snap([{"name": "Gem", "adapter": "antigravity", "role": "r", "enabled": True,
               "execution_policy": {"timeout_seconds": 60}}], [])
    preview, result = go(admin_user, s)
    assert preview["warnings"] and result["placeholder_agents"] == ["antigravity"]
    a = AgentAdapter.objects.get(identifier="antigravity")
    assert not a.available and a.executable == ""


@pytest.mark.django_db
def test_empty_lineup_replaces_existing(admin_user, adapters):
    go(admin_user, snap())
    _, result = go(admin_user, snap(lineup=[]))
    assert result["lineup_changed"] and DefaultTeam.objects.get(user=admin_user).steps == []


@pytest.mark.django_db
def test_lineup_blocked_when_kept_destination_profile_is_disabled(admin_user, adapters):
    go(admin_user, snap())
    AgentProfile.objects.filter(name="Codex reviewer").update(enabled=False, role="x")
    preview = st.preview_transfer(admin_user, snap())
    assert preview["blocked"]
    with pytest.raises(st.TransferError):
        st.apply_transfer(admin_user, snap(), None, preview["ticket"])
    # leaving the lineup out of the transfer is allowed
    go(admin_user, snap(), {"copy_lineup": False})


@pytest.mark.django_db
def test_case_collision_in_destination_is_blocked(admin_user, adapters):
    a = AgentAdapter.objects.get(identifier="codex")
    AgentProfile.objects.create(name="codex reviewer", adapter=a)
    AgentProfile.objects.create(name="CODEX REVIEWER", adapter=a)
    preview = st.preview_transfer(admin_user, snap())
    assert any("letter case" in b for b in preview["blocked"])
    with pytest.raises(st.TransferError):
        st.apply_transfer(admin_user, snap(), None, preview["ticket"])


@pytest.mark.django_db
def test_rename_is_a_new_profile(admin_user, adapters):
    go(admin_user, snap())
    s = snap()
    s["profiles"][0]["name"] = "Codex checker"
    s["default_lineup"][1]["profile_key"] = "codex checker"
    preview, _ = go(admin_user, s)
    assert preview["counts"]["create"] == 1
    assert AgentProfile.objects.filter(name="Codex reviewer").exists()


@pytest.mark.django_db
def test_stale_preview_is_refused(admin_user, adapters):
    preview = st.preview_transfer(admin_user, snap())
    AgentProfile.objects.create(name="Concurrent", adapter=AgentAdapter.objects.get(identifier="codex"))
    with pytest.raises(st.StaleTransfer):
        st.apply_transfer(admin_user, snap(), None, preview["ticket"])
    assert not AgentProfile.objects.filter(name="Codex reviewer").exists()


@pytest.mark.django_db
def test_ticket_is_bound_to_snapshot_choices_and_user(admin_user, plain_user, adapters):
    preview = st.preview_transfer(admin_user, snap())
    changed = snap()
    changed["profiles"][0]["role"] = "other"
    with pytest.raises(st.TransferError):
        st.apply_transfer(admin_user, changed, None, preview["ticket"])
    with pytest.raises(st.TransferError):
        st.apply_transfer(admin_user, snap(), {"copy_lineup": False}, preview["ticket"])
    with pytest.raises(st.TransferError):
        st.apply_transfer(plain_user, snap(), None, preview["ticket"])
    with pytest.raises(st.TransferError):
        st.apply_transfer(admin_user, snap(), None, "garbage")


@pytest.mark.django_db
def test_failed_apply_changes_nothing(admin_user, adapters, monkeypatch):
    preview = st.preview_transfer(admin_user, snap())

    def boom(*a, **k):
        raise RuntimeError("db failure")
    monkeypatch.setattr(DefaultTeam.objects, "update_or_create", boom)
    with pytest.raises(RuntimeError):
        st.apply_transfer(admin_user, snap(), None, preview["ticket"])
    assert AgentProfile.objects.count() == 0


@pytest.mark.parametrize("mutate", [
    lambda s: s.update(schema_version=2),
    lambda s: s["profiles"][0].update(enabled="false"),
    lambda s: s["profiles"][0].update(name="  "),
    lambda s: s["profiles"][0].update(adapter="../etc"),
    lambda s: s["profiles"][0]["execution_policy"].update(timeout_seconds="900"),
    lambda s: s["profiles"][0]["execution_policy"].update(timeout_seconds=True),
    lambda s: s["profiles"][0]["execution_policy"].update(executable="/bin/sh"),
    lambda s: s["profiles"][1]["execution_policy"].update(allowed_commands=["bash -c x"]),
    lambda s: s["profiles"][0]["execution_policy"].update(allowed_commands=["npm test"]),  # with read_only
    lambda s: s["profiles"].append(copy.deepcopy(s["profiles"][0])),
    lambda s: s["default_lineup"].append({"profile_key": "ghost", "role": "x"}),
    lambda s: s["default_lineup"].append(copy.deepcopy(s["default_lineup"][0])),
    lambda s: s.update(profiles=[{"name": f"p{i}", "adapter": "codex", "role": "r", "enabled": True,
                                  "execution_policy": {}} for i in range(501)], default_lineup=[]),
])
def test_invalid_snapshots_are_rejected(mutate):
    s = snap()
    mutate(s)
    with pytest.raises(st.TransferError):
        st.validate_snapshot(s)


@pytest.mark.django_db
def test_export_has_no_ids_paths_or_credentials(admin_user, adapters):
    AgentAdapter.objects.filter(identifier="codex").update(executable="C:/secret/codex.exe", config={"k": "v"})
    go(admin_user, snap())
    text = str(st.export_settings(admin_user))
    for leaked in ("secret", "codex.exe", "created_by", "profile_id", "'id'", "admin"):
        assert leaked not in text
    assert st.validate_snapshot(st.export_settings(admin_user))["default_lineup"][0]["profile_key"] == "claude builder"
