"""Portable agent settings (profiles + a user's default lineup): export, preview, apply.

The snapshot carries configuration only. It never contains executable paths, probe results,
credentials, user ids, task history or database ids. Profiles are matched between installations
by their case-folded name; adapters by identifier. Applying is previewed first: the preview
returns a signed ticket that binds the destination state, the snapshot and the choices, and
``apply_transfer`` refuses (StaleTransfer) if any of them changed in between.
"""
from __future__ import annotations

import hashlib
import json
import re

from django.core import signing
from django.db import transaction
from django.db.models import F

from audit.log import record
from cs_common.agent_policy import PolicyError, clean_allowed_commands

from .models import AgentAdapter, AgentProfile, ConfigLock, DefaultTeam

SCHEMA_VERSION = 1
MAX_BYTES = 1024 * 1024
MAX_PROFILES = 500
TICKET_SALT = "codestudio.settings-transfer"
TICKET_MAX_AGE = 600
POLICY_KEYS = {"read_only", "timeout_seconds", "model", "max_turns", "allowed_commands"}
_IDENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
FIELDS = ("adapter", "role", "enabled", "execution_policy")


class TransferError(ValueError):
    status = 400


class StaleTransfer(TransferError):
    status = 409


def key_of(name: str) -> str:
    return " ".join(str(name).split()).casefold()


def _int(value, label, lo, hi) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise TransferError(f"{label} must be a whole number from {lo} to {hi}")
    return value


def _clean_policy(raw) -> dict:
    """Strict: wrong types and unknown fields are rejected, never coerced."""
    if not isinstance(raw, dict):
        raise TransferError("execution_policy must be an object")
    extra = set(raw) - POLICY_KEYS
    if extra:
        raise TransferError(f"Unsupported execution_policy fields: {', '.join(sorted(map(str, extra)))}")
    if not isinstance(raw.get("read_only", False), bool):
        raise TransferError("read_only must be true or false")
    policy = {"read_only": raw.get("read_only", False),
              "timeout_seconds": _int(raw.get("timeout_seconds", 900), "timeout_seconds", 5, 3600)}
    if "model" in raw and raw["model"] not in (None, ""):
        if not isinstance(raw["model"], str) or len(raw["model"]) > 128:
            raise TransferError("model must be text of at most 128 characters")
        policy["model"] = raw["model"].strip()
    if raw.get("max_turns") is not None:
        policy["max_turns"] = _int(raw["max_turns"], "max_turns", 1, 200)
    commands = raw.get("allowed_commands")
    if commands is not None and not isinstance(commands, list):
        raise TransferError("allowed_commands must be a list")
    try:
        allowed = clean_allowed_commands(commands)
    except PolicyError as exc:
        raise TransferError(str(exc))
    if allowed:
        if policy["read_only"]:
            raise TransferError("allowed_commands cannot be combined with read_only")
        policy["allowed_commands"] = allowed
    return policy


def validate_snapshot(payload) -> dict:
    """Return a normalised copy of ``payload`` or raise TransferError."""
    if not isinstance(payload, dict):
        raise TransferError("Snapshot must be an object")
    if len(json.dumps(payload, default=str)) > MAX_BYTES:
        raise TransferError("Snapshot is too large")
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise TransferError(f"Unsupported snapshot version (this build understands {SCHEMA_VERSION})")
    raw_profiles, raw_lineup = payload.get("profiles"), payload.get("default_lineup")
    if not isinstance(raw_profiles, list) or not isinstance(raw_lineup, list):
        raise TransferError("Snapshot needs 'profiles' and 'default_lineup' lists")
    if len(raw_profiles) > MAX_PROFILES:
        raise TransferError(f"At most {MAX_PROFILES} profiles per snapshot")
    profiles, keys = [], set()
    for item in raw_profiles:
        if not isinstance(item, dict):
            raise TransferError("Each profile must be an object")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 128:
            raise TransferError("Profile name must be text of 1-128 characters")
        name = " ".join(name.split())
        key = key_of(name)
        if key in keys:
            raise TransferError(f'Profile "{name}" appears twice in the snapshot')
        keys.add(key)
        adapter, role = item.get("adapter"), item.get("role")
        if not isinstance(adapter, str) or not _IDENT.match(adapter):
            raise TransferError(f'Profile "{name}": invalid agent identifier')
        if not isinstance(role, str) or not role.strip() or len(role.strip()) > 64:
            raise TransferError(f'Profile "{name}": role must be text of 1-64 characters')
        if not isinstance(item.get("enabled"), bool):
            raise TransferError(f'Profile "{name}": enabled must be true or false')
        profiles.append({"key": key, "name": name, "adapter": adapter, "role": role.strip(),
                         "enabled": item["enabled"], "execution_policy": _clean_policy(item.get("execution_policy"))})
    if len(raw_lineup) > DefaultTeam.MAX_STEPS:
        raise TransferError(f"A lineup can have at most {DefaultTeam.MAX_STEPS} steps")
    lineup, used = [], set()
    for step in raw_lineup:
        if not isinstance(step, dict) or not isinstance(step.get("profile_key"), str):
            raise TransferError("Each lineup step needs a profile_key")
        pk, role = key_of(step["profile_key"]), step.get("role")
        if pk not in keys:
            raise TransferError("Lineup refers to a profile that is not in the snapshot")
        if pk in used:
            raise TransferError("A profile appears twice in the lineup")
        if not isinstance(role, str) or not role.strip() or len(role.strip()) > 64:
            raise TransferError("Lineup role must be text of 1-64 characters")
        used.add(pk)
        lineup.append({"profile_key": pk, "role": role.strip()})
    return {"schema_version": SCHEMA_VERSION, "profiles": profiles, "default_lineup": lineup}


def _by_key(qs=None) -> tuple[dict, set]:
    """Destination profiles by key, and the keys that more than one profile maps to."""
    found, ambiguous = {}, set()
    for p in (qs if qs is not None else AgentProfile.objects.select_related("adapter")).order_by("pk"):
        k = key_of(p.name)
        if k in found:
            ambiguous.add(k)
        found.setdefault(k, p)
    return found, ambiguous


def _profile_view(p: AgentProfile) -> dict:
    return {"adapter": p.adapter.identifier, "role": p.role, "enabled": p.enabled,
            "execution_policy": p.execution_policy or {}}


def export_settings(user) -> dict:
    profiles = list(AgentProfile.objects.select_related("adapter").order_by("name"))
    keys = [key_of(p.name) for p in profiles]
    if len(set(keys)) != len(keys):
        raise TransferError("Two profiles differ only by letter case; rename one before syncing")
    by_id = {p.pk: p for p in profiles}
    team = DefaultTeam.objects.filter(user=user).first()
    lineup = []
    for step in (team.steps if team else []):
        p = by_id.get(step.get("profile_id"))
        if p is not None and p.enabled:
            lineup.append({"profile_key": key_of(p.name), "role": step.get("role") or p.role})
    return {"schema_version": SCHEMA_VERSION,
            "profiles": [{"key": key_of(p.name), "name": p.name, "adapter": p.adapter.identifier, "role": p.role,
                          "enabled": p.enabled, "execution_policy": p.execution_policy or {}} for p in profiles],
            "default_lineup": lineup}


def _hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def _normalise_choices(choices, snapshot) -> dict:
    choices = choices if isinstance(choices, dict) else {}
    per = choices.get("profiles") if isinstance(choices.get("profiles"), dict) else {}
    clean = {}
    for k, v in per.items():
        if key_of(k) in {p["key"] for p in snapshot["profiles"]}:
            if v not in ("keep", "replace"):
                raise TransferError("Profile choices must be 'keep' or 'replace'")
            clean[key_of(k)] = v
    return {"copy_profiles": choices.get("copy_profiles", True) is True,
            "copy_lineup": choices.get("copy_lineup", True) is True, "profiles": clean}


def _fingerprint(user) -> str:
    team = DefaultTeam.objects.filter(user=user).first()
    return _hash({"profiles": [[p.pk, p.name, _profile_view(p)] for p in
                               AgentProfile.objects.select_related("adapter").order_by("pk")],
                  "lineup": team.steps if team else []})


def _plan(user, snapshot: dict, choices: dict) -> dict:
    dest, ambiguous = _by_key()
    team = DefaultTeam.objects.filter(user=user).first()
    names = {p.pk: p.name for p in dest.values()}
    current = [{"name": names.get(s.get("profile_id"), "(deleted profile)"), "role": s.get("role")}
               for s in (team.steps if team else [])]
    known_adapters = set(AgentAdapter.objects.values_list("identifier", flat=True))
    entries, warnings, blocked, final = [], [], [], {}  # final: key -> resulting {"enabled"}
    for inc in snapshot["profiles"]:
        k = inc["key"]
        entry = {"key": k, "name": inc["name"], "changes": [], "action": "skip", "status": None, "choice": None}
        entries.append(entry)
        if k in ambiguous:
            entry["status"] = "blocked"
            blocked.append(f'"{inc["name"]}" matches several profiles here that differ only by letter case')
            continue
        existing = dest.get(k)
        if existing is None:
            entry["status"] = "create"
            entry["action"] = "create" if choices["copy_profiles"] else "skip"
            if choices["copy_profiles"]:
                final[k] = {"enabled": inc["enabled"]}
        else:
            have = _profile_view(existing)
            for f in FIELDS:
                if have[f] != inc[f]:
                    entry["changes"].append({"field": f, "from": have[f], "to": inc[f]})
            entry["status"] = "conflict" if entry["changes"] else "unchanged"
            final[k] = {"enabled": have["enabled"]}
            if entry["changes"]:
                entry["choice"] = choices["profiles"].get(k, "keep")
                if choices["copy_profiles"] and entry["choice"] == "replace":
                    entry["action"] = "update"
                    final[k] = {"enabled": inc["enabled"]}
        if inc["adapter"] not in known_adapters and entry["action"] in ("create", "update"):
            warnings.append(f'Agent "{inc["adapter"]}" is not known here; it will be listed as unavailable '
                            "until the Agent Engine reports it")
    snap_profiles = {p["key"]: p for p in snapshot["profiles"]}
    proposed, lineup_changed = [], False
    if choices["copy_lineup"]:
        for step in snapshot["default_lineup"]:
            k = step["profile_key"]
            name = snap_profiles[k]["name"]
            if k in ambiguous:
                continue
            if k not in final:
                blocked.append(f'Lineup step "{name}" has no matching profile here; copy profiles too')
            elif not final[k]["enabled"]:
                blocked.append(f'Lineup step "{name}" would use a profile that is turned off here; '
                               "replace its settings or leave the lineup out")
            proposed.append({"key": k, "name": dest[k].name if k in dest else name, "role": step["role"]})
        lineup_changed = [(s["name"], s["role"]) for s in proposed] != [(s["name"], s["role"]) for s in current]
    incoming_keys = set(snap_profiles)
    return {"entries": entries, "warnings": warnings, "blocked": blocked, "current": current, "proposed": proposed,
            "lineup_changed": lineup_changed, "destination_only": sorted(p.name for k, p in dest.items()
                                                                       if k not in incoming_keys)}


def preview_transfer(user, snapshot, choices=None) -> dict:
    snap = validate_snapshot(snapshot)
    norm = _normalise_choices(choices, snap)
    plan = _plan(user, snap, norm)
    ticket = signing.dumps({"u": user.pk, "f": _fingerprint(user), "s": _hash(snap), "c": _hash(norm)},
                           salt=TICKET_SALT)
    counts = {s: sum(1 for e in plan["entries"] if e["status"] == s) for s in ("create", "unchanged", "conflict")}
    return {"profiles": plan["entries"], "counts": counts, "destination_only": plan["destination_only"],
            "lineup": {"enabled": norm["copy_lineup"], "current": plan["current"], "proposed": plan["proposed"],
                       "changed": plan["lineup_changed"]},
            "choices": norm, "warnings": plan["warnings"], "blocked": plan["blocked"], "ticket": ticket,
            "expires_in": TICKET_MAX_AGE}


def apply_transfer(user, snapshot, choices, ticket) -> dict:
    snap = validate_snapshot(snapshot)
    norm = _normalise_choices(choices, snap)
    try:
        t = signing.loads(ticket or "", salt=TICKET_SALT, max_age=TICKET_MAX_AGE)
    except signing.SignatureExpired:
        raise StaleTransfer("The preview expired; preview again")
    except signing.BadSignature:
        raise TransferError("Invalid preview ticket; preview again")
    if t.get("u") != user.pk or t.get("s") != _hash(snap) or t.get("c") != _hash(norm):
        raise TransferError("The preview does not match this request; preview again")
    with transaction.atomic():
        lock, _ = ConfigLock.objects.get_or_create(pk=1)
        ConfigLock.objects.filter(pk=lock.pk).update(counter=F("counter") + 1)  # take the write lock first
        if _fingerprint(user) != t.get("f"):
            raise StaleTransfer("Settings changed since the preview; preview again")
        plan = _plan(user, snap, norm)
        if plan["blocked"]:
            raise TransferError("Resolve the blocked items first: " + "; ".join(plan["blocked"]))
        incoming = {p["key"]: p for p in snap["profiles"]}
        dest, _amb = _by_key()
        adapters = {a.identifier: a for a in AgentAdapter.objects.all()}
        created = updated = 0
        placeholders = []
        for entry in plan["entries"]:
            if entry["action"] not in ("create", "update"):
                continue
            inc = incoming[entry["key"]]
            adapter = adapters.get(inc["adapter"])
            if adapter is None:
                adapter = adapters[inc["adapter"]] = AgentAdapter.objects.create(
                    identifier=inc["adapter"], display_name=inc["adapter"], available=False)
                placeholders.append(inc["adapter"])
            if entry["action"] == "create":
                dest[entry["key"]] = AgentProfile.objects.create(
                    name=inc["name"], adapter=adapter, role=inc["role"], enabled=inc["enabled"],
                    execution_policy=inc["execution_policy"], created_by=user)
                created += 1
            else:  # in place, so past task assignments keep pointing at it
                p = dest[entry["key"]]
                p.adapter, p.role, p.enabled, p.execution_policy = (adapter, inc["role"], inc["enabled"],
                                                                    inc["execution_policy"])
                p.save()
                updated += 1
        if norm["copy_lineup"]:
            steps = [{"profile_id": dest[s["key"]].pk, "role": s["role"]} for s in plan["proposed"]]
            DefaultTeam.objects.update_or_create(user=user, defaults={"steps": steps})
    record(actor=user, action="settings.transfer", target="agent settings", created=created, updated=updated,
           lineup=plan["lineup_changed"])
    return {"created": created, "updated": updated, "lineup_changed": plan["lineup_changed"],
            "placeholder_agents": placeholders}
