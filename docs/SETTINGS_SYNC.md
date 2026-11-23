# Settings sync (server ⇄ local copy)

Manual, previewed copying of **agent profiles** and the signed-in administrator's **default lineup**
between a server and a local copy. Nothing runs in the background.

## What is and is not copied

| Copied | Never copied |
|---|---|
| Profile name, agent identifier, role, enabled flag, execution policy (`read_only`, `timeout_seconds`, `model`, `max_turns`, `allowed_commands`) | Executable paths, probe results, adapter config, credentials / logins, user ids, database ids, projects, tasks, history |
| Default lineup (order and per-step role) | Agent on/off switches (see limitations) |

Installed tools are discovered separately on each machine. If a copied profile names an agent unknown
here, an **unavailable placeholder** is listed until the Agent Engine reports it; nothing is installed.

## Pairing

1. On the **server**: Settings → Server sync → *Create token*. Read-only by default; tick *Allow push* for write.
   The raw token (`cssync_…`) is shown once; only its SHA-256 digest is stored. Tokens expire (default 30 days),
   can be revoked, and stop working if the owner is deactivated or loses administrator status.
2. On the **local copy**: Settings → Server sync → paste the token → *Connect*. The server address is always the
   copy's configured update server (never taken from a request). The token is stored sealed
   (`vcs/secrets.py`) and never returned. Changing the configured server requires reconnecting.
   Plain `http://` servers need an explicit acknowledgement. Redirects are refused; TLS is verified.

This token is separate from the package **download token** (updates only) and the engine token; neither is accepted.

## Transfer

`schema_version: 1` snapshot: `profiles[]` (`key`, `name`, `adapter`, `role`, `enabled`, `execution_policy`) and
`default_lineup[]` (`profile_key`, `role`). Limits: 1 MiB, 500 profiles, 10 lineup steps. Validation is strict
(`"false"` is not a boolean; unknown policy fields are rejected).

* **Matching**: profiles by case-folded name, adapters by identifier. A renamed profile is a new profile.
* **Per profile**: `create`, `unchanged`, or `conflict`. Conflicts default to *keep destination*; *replace* updates
  the row in place so past task links survive. Destination-only profiles are kept.
* **Lineup**: replaces the *receiving* user's saved lineup (pull: you; push: the token owner). Blocked if a step
  would use a profile that is turned off, or missing. Case-only duplicate names block matching.
* **Preview → ticket**: preview returns a signed ticket (10 minutes) binding the destination state, the exact
  snapshot, the choices and the user. Apply re-checks inside one transaction after taking a write lock;
  if anything changed it answers `409` and you must preview again. All-or-nothing in Django.
* **UI sequence**: *Preview copy from server…* / *Preview push to server…* → review choices (changing a choice
  fetches a fresh preview and disables Apply until it arrives) → **Apply to this local copy** / **Apply to server**
  (nothing is saved before this click) → an inline "Saved to …" message with counts. On `409`, an uncertain push or an
  expired preview the old preview is dropped and a fresh one is requested; Apply is never retried automatically.
* **Pull** applies the snapshot you previewed (frozen), not whatever the server holds later.
* **Push** needs a write token. A timeout is reported as *uncertain*; preview again before retrying. Repeating a
  completed transfer yields no changes.

New tasks use the copied policies; follow-ups keep using the profile's current policy. A Verify profile still
needs check commands in the destination project.

## Endpoints

| Endpoint | Auth |
|---|---|
| `/api/settings-sync/tokens[/<id>]` | session + CSRF + staff |
| `/api/settings-sync/snapshot` (GET), `/preview`, `/apply` (write scope) | bearer token only (cookies ignored, no CSRF) |
| `/api/local/settings-sync/connection`, `/preview`, `/apply` | session + CSRF + staff; local copies only |

## Known limitations / follow-ups

* **Agent on/off switches** (Antigravity) are not synced; they live in the engine and need a compare-and-set
  extension of the engine API.
* The configuration lock serialises transfers with each other; direct profile edits and admin saves are not
  routed through it. On SQLite a stale edit between preview and apply is still caught by the fingerprint check.
* Only administrators can sync, because profiles are installation-wide.
* No deletion propagation, rename tracking, or background reconciliation.
