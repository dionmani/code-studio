"""Settings sync credentials, bearer API and the local copy's connection / transport."""
import json
from datetime import timedelta

import pytest
from django.test import Client
from django.utils import timezone

from agents_client import settings_transfer as st
from agents_client import sync_client
from agents_client.models import AgentAdapter, AgentProfile, DefaultTeam, SettingsSyncConnection, SettingsSyncToken

SERVER = "https://studio.example.com"


def post(client, url, body=None, **extra):
    return client.post(url, data=json.dumps(body or {}), content_type="application/json", **extra)


def bearer(token):
    return {"HTTP_AUTHORIZATION": f"Bearer {token}"}


@pytest.fixture
def seeded(admin_user):
    a = AgentAdapter.objects.create(identifier="codex", available=True)
    p = AgentProfile.objects.create(name="Reviewer", adapter=a, role="reviewer",
                                    execution_policy={"read_only": True, "timeout_seconds": 300})
    DefaultTeam.objects.create(user=admin_user, steps=[{"profile_id": p.pk, "role": "reviewer"}])
    return p


def make_token(client_admin, **body):
    r = post(client_admin, "/api/settings-sync/tokens", body)
    assert r.status_code == 200, r.content
    return r.json()


# ---- server side ----

@pytest.mark.django_db
def test_token_is_shown_once_and_stored_hashed(client_admin, seeded):
    t = make_token(client_admin, label="laptop")
    assert t["token"].startswith("cssync_") and t["can_write"] is False
    assert t["token"] not in json.dumps(client_admin.get("/api/settings-sync/tokens").json())
    assert SettingsSyncToken.objects.get().digest != t["token"]


@pytest.mark.django_db
def test_token_management_needs_staff_session_and_csrf(client, plain_user, admin_user):
    assert client.get("/api/settings-sync/tokens").status_code == 401
    client.force_login(plain_user)
    assert post(client, "/api/settings-sync/tokens").status_code == 403
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(admin_user)
    assert post(strict, "/api/settings-sync/tokens").status_code == 403


@pytest.mark.django_db
def test_snapshot_with_valid_token(client, client_admin, seeded):
    t = make_token(client_admin)
    anon = Client()
    r = anon.get("/api/settings-sync/snapshot", **bearer(t["token"]))
    assert r.status_code == 200
    body = r.json()
    assert body["profiles"][0]["name"] == "Reviewer" and body["default_lineup"][0]["profile_key"] == "reviewer"


@pytest.mark.django_db
def test_session_cookie_alone_is_not_accepted_on_bearer_endpoints(client_admin, seeded):
    assert client_admin.get("/api/settings-sync/snapshot").status_code == 401


@pytest.mark.django_db
@pytest.mark.parametrize("bad", ["", "Bearer nope", "Bearer cssync_wrong"])
def test_bad_tokens_rejected(seeded, bad):
    headers = {"HTTP_AUTHORIZATION": bad} if bad else {}
    assert Client().get("/api/settings-sync/snapshot", **headers).status_code in (401, 403)


@pytest.mark.django_db
def test_download_and_engine_tokens_are_not_sync_tokens(seeded, admin_user):
    from localinstall.package import make_download_token

    r = Client().get("/api/settings-sync/snapshot", **bearer(make_download_token(admin_user)))
    assert r.status_code == 401


@pytest.mark.django_db
def test_expiry_revocation_and_deactivation(client_admin, admin_user, seeded):
    t = make_token(client_admin)
    anon = Client()
    SettingsSyncToken.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    assert anon.get("/api/settings-sync/snapshot", **bearer(t["token"])).status_code == 403
    SettingsSyncToken.objects.update(expires_at=timezone.now() + timedelta(days=1))
    assert anon.get("/api/settings-sync/snapshot", **bearer(t["token"])).status_code == 200
    admin_user.is_active = False
    admin_user.save()
    assert anon.get("/api/settings-sync/snapshot", **bearer(t["token"])).status_code == 403
    admin_user.is_active = True
    admin_user.save()
    client_admin.force_login(admin_user)
    assert client_admin.delete(f"/api/settings-sync/tokens/{t['id']}").status_code == 200
    assert anon.get("/api/settings-sync/snapshot", **bearer(t["token"])).status_code == 403


@pytest.mark.django_db
def test_other_users_cannot_revoke_a_token(client_admin, seeded, django_user_model):
    t = make_token(client_admin)
    other = django_user_model.objects.create_user("root2", password="x", is_staff=True)
    c = Client()
    c.force_login(other)
    assert c.delete(f"/api/settings-sync/tokens/{t['id']}").status_code == 404


@pytest.mark.django_db
def test_push_requires_write_scope_and_applies_to_token_owner(client_admin, admin_user, seeded):
    ro = make_token(client_admin)
    rw = make_token(client_admin, can_write=True)
    anon = Client()
    snapshot = {"schema_version": 1, "profiles": [
        {"name": "New one", "adapter": "codex", "role": "r", "enabled": True, "execution_policy": {"timeout_seconds": 60}}],
        "default_lineup": [{"profile_key": "new one", "role": "r"}]}
    assert post(anon, "/api/settings-sync/preview", {"snapshot": snapshot}, **bearer(ro["token"])).status_code == 403
    r = post(anon, "/api/settings-sync/preview", {"snapshot": snapshot}, **bearer(rw["token"]))
    assert r.status_code == 200 and r.json()["counts"]["create"] == 1
    ticket = r.json()["ticket"]
    r = post(anon, "/api/settings-sync/apply", {"snapshot": snapshot, "ticket": ticket}, **bearer(rw["token"]))
    assert r.status_code == 200 and r.json()["created"] == 1
    steps = DefaultTeam.objects.get(user=admin_user).steps
    assert AgentProfile.objects.get(pk=steps[0]["profile_id"]).name == "New one"
    # a stale ticket is a 409
    AgentProfile.objects.create(name="Other", adapter=AgentAdapter.objects.get(identifier="codex"))
    r = post(anon, "/api/settings-sync/apply", {"snapshot": snapshot, "ticket": ticket}, **bearer(rw["token"]))
    assert r.status_code == 409


# ---- local copy ----

@pytest.fixture
def local(settings):
    settings.CODE_STUDIO["LOCAL_INSTALL"] = True
    settings.CODE_STUDIO["UPDATE_SERVER"] = SERVER


@pytest.fixture
def remote(monkeypatch):
    """Fake the server: records calls and returns canned replies."""
    calls = []
    snapshot = {"schema_version": 1, "profiles": [
        {"name": "Server planner", "adapter": "codex", "role": "architect", "enabled": True,
         "execution_policy": {"read_only": True, "timeout_seconds": 600}}],
        "default_lineup": [{"profile_key": "server planner", "role": "architect"}]}
    state = {"status": 200, "reply": snapshot}

    def fake(method, url, token, body):
        calls.append((method, url, token, body))
        return state["status"], json.dumps(state["reply"]).encode()
    monkeypatch.setattr(sync_client, "_send", fake)
    return type("R", (), {"calls": calls, "state": state, "snapshot": snapshot})


def connect(client_admin, token="cssync_abcdef1234", **extra):
    return client_admin.put("/api/local/settings-sync/connection", data=json.dumps({"token": token, **extra}),
                            content_type="application/json")


@pytest.mark.django_db
def test_sync_is_unavailable_on_a_server_copy(client_admin):
    assert client_admin.get("/api/local/settings-sync/connection").status_code == 404


@pytest.mark.django_db
def test_connect_seals_token_and_never_returns_it(client_admin, local, remote):
    r = connect(client_admin)
    assert r.status_code == 200 and r.json()["connected"] and r.json()["token_hint"] == "1234"
    assert "cssync_abcdef1234" not in r.content.decode()
    assert "cssync_abcdef1234" not in SettingsSyncConnection.objects.get().sealed_token
    assert "cssync_abcdef1234" not in client_admin.get("/api/local/settings-sync/connection").content.decode()
    assert client_admin.delete("/api/local/settings-sync/connection").json()["connected"] is False


@pytest.mark.django_db
def test_connect_rejects_other_token_kinds_and_plain_http_without_ack(client_admin, local, remote, settings):
    assert connect(client_admin, token="not-a-sync-token").status_code == 400
    settings.CODE_STUDIO["UPDATE_SERVER"] = "http://192.168.1.5:8000"
    assert connect(client_admin).status_code == 400
    assert connect(client_admin, acknowledge_http=True).status_code == 200


@pytest.mark.django_db
def test_connection_is_per_user_and_staff_only(client_admin, local, remote, plain_user):
    connect(client_admin)
    c = Client()
    c.force_login(plain_user)
    assert c.get("/api/local/settings-sync/connection").status_code == 403


@pytest.mark.django_db
def test_changed_server_requires_reconnect(client_admin, local, remote, settings):
    connect(client_admin)
    settings.CODE_STUDIO["UPDATE_SERVER"] = "https://other.example.com"
    assert client_admin.get("/api/local/settings-sync/connection").json()["needs_reconnect"] is True
    r = post(client_admin, "/api/local/settings-sync/preview", {"direction": "pull"})
    assert r.status_code == 409 and r.json()["needs_connection"]


@pytest.mark.django_db
def test_pull_preview_then_apply_uses_the_frozen_snapshot(client_admin, admin_user, local, remote):
    AgentAdapter.objects.create(identifier="codex", available=True)
    connect(client_admin)
    r = post(client_admin, "/api/local/settings-sync/preview", {"direction": "pull"})
    assert r.status_code == 200, r.content
    body = r.json()
    assert body["preview"]["counts"]["create"] == 1
    assert remote.calls[-1][2] == "cssync_abcdef1234" and remote.calls[-1][1].startswith(SERVER)
    remote.snapshot["profiles"][0]["role"] = "changed-after-preview"  # server moves on; approval stays frozen
    r = post(client_admin, "/api/local/settings-sync/apply", {
        "direction": "pull", "snapshot": body["snapshot"], "choices": body["preview"]["choices"],
        "ticket": body["preview"]["ticket"]})
    assert r.status_code == 200 and r.json()["result"]["created"] == 1
    assert AgentProfile.objects.get(name="Server planner").role == "architect"
    assert DefaultTeam.objects.get(user=admin_user).steps[0]["role"] == "architect"


@pytest.mark.django_db
def test_pull_rejects_malformed_remote_snapshot(client_admin, local, remote):
    connect(client_admin)
    remote.state["reply"] = {"schema_version": 99, "profiles": [], "default_lineup": []}
    assert post(client_admin, "/api/local/settings-sync/preview", {"direction": "pull"}).status_code == 400


@pytest.mark.django_db
def test_push_flow_forwards_ticket_and_reports_stale(client_admin, local, remote):
    connect(client_admin)
    AgentAdapter.objects.create(identifier="codex", available=True)
    remote.state["reply"] = {"ticket": "t1", "counts": {}}
    r = post(client_admin, "/api/local/settings-sync/preview", {"direction": "push"})
    assert r.status_code == 200 and remote.calls[-1][1].endswith("/api/settings-sync/preview")
    remote.state["reply"] = {"created": 0}
    r = post(client_admin, "/api/local/settings-sync/apply",
             {"direction": "push", "snapshot": r.json()["snapshot"], "choices": {}, "ticket": "t1"})
    assert r.status_code == 200 and remote.calls[-1][3]["ticket"] == "t1"
    remote.state["status"] = 409
    assert post(client_admin, "/api/local/settings-sync/apply",
                {"direction": "push", "snapshot": {}, "ticket": "t1"}).status_code == 409


@pytest.mark.django_db
def test_remote_failures_are_generic_and_leak_nothing(client_admin, local, remote):
    connect(client_admin)
    for status, expect in ((403, 403), (404, 502), (302, 502), (500, 502)):
        remote.state.update(status=status, reply={"error": "secret-upstream-detail cssync_abcdef1234"})
        r = post(client_admin, "/api/local/settings-sync/preview", {"direction": "pull"})
        assert r.status_code == expect
        assert "secret-upstream-detail" not in r.content.decode() and "cssync_" not in r.content.decode()


@pytest.mark.django_db
def test_push_timeout_is_reported_as_uncertain(client_admin, local, remote, monkeypatch):
    import httpx

    connect(client_admin)

    def timeout(*a):
        raise httpx.ReadTimeout("slow")
    monkeypatch.setattr(sync_client, "_send", timeout)
    r = post(client_admin, "/api/local/settings-sync/apply", {"direction": "push", "snapshot": {}, "ticket": "x"})
    assert r.status_code == 504 and r.json()["uncertain"] is True


@pytest.mark.parametrize("url", ["ftp://x.com", "https://user:pw@x.com", "https://x.com/path", "https://x.com?q=1", ""])
def test_server_url_validation(url):
    with pytest.raises(sync_client.SyncClientError):
        sync_client.check_server_url(url, True)
