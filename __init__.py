"""nuvio: Hermes agent plugin for managing a Nuvio account.

Talks to the official Nuvio Server API (or a self-hosted Nuvio backend) to
read and manage profiles, libraries and addons.

Safety model:
  * Read-only by default. Write tools are registered only when
    NUVIO_ALLOW_WRITES is 1/true/yes.
  * Destructive tools (remove library items, remove addon, delete profile)
    take two calls: the first returns a preview and a confirm_token, the
    second must pass that token with the same arguments within 5 minutes.
  * Profile 1 (the primary profile) can never be deleted.
  * Every write first saves a JSON backup of the data it touches under
    $NUVIO_STATE_DIR/backups/.

See README.md for configuration.
"""

import hashlib
import json
import os
import secrets
import time

from .client import Nuvio, default_env, state_dir

VERSION = "0.1.0"
CONFIRM_TTL = 300
PROFILE_FIELDS = ("profile_index", "name", "avatar_color_hex", "uses_primary_addons",
                  "avatar_id", "avatar_url")
LIBRARY_FIELDS = ("content_id", "content_type", "name", "release_info", "added_at")

_clients = {}  # one per Hermes home: each profile has its own account, token file and backups
_pending = {}  # confirm_token -> (fingerprint, expires_at)


def client():
    env = default_env()
    home = env.get("HERMES_HOME")
    if home not in _clients:
        _clients[home] = Nuvio(env)
    return _clients[home]


def writes_enabled(env=None):
    return (env or default_env()).get("NUVIO_ALLOW_WRITES", "").lower() in ("1", "true", "yes")


# --- helpers -----------------------------------------------------------------

def _profile_id(p, key="profile", default=1):
    v = p.get(key, default)
    try:
        v = int(v)
    except (TypeError, ValueError):
        raise ValueError("%s must be an integer 1-6" % key)
    if not 1 <= v <= 6:
        raise ValueError("%s must be an integer 1-6" % key)
    return v


def _backup(op, data):
    d = os.path.join(state_dir(client().env), "backups")
    os.makedirs(d, mode=0o700, exist_ok=True)
    path = os.path.join(d, "%s-%s.json" % (time.strftime("%Y%m%dT%H%M%S"), op))
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
    return path


def _confirm(op, p, preview):
    """Return None if p carries a valid token for this exact call, else a preview response."""
    args = {k: v for k, v in p.items() if k != "confirm_token"}
    fp = hashlib.sha256(json.dumps([op, args], sort_keys=True).encode()).hexdigest()
    now = time.time()
    for t in [t for t, (_, exp) in _pending.items() if exp < now]:
        del _pending[t]
    token = p.get("confirm_token")
    if token and _pending.get(token, (None,))[0] == fp:
        del _pending[token]
        return None
    new = secrets.token_hex(4)
    _pending[new] = (fp, now + CONFIRM_TTL)
    return _ok(confirmation_required=True, preview=preview, confirm_token=new,
               expires_in_seconds=CONFIRM_TTL,
               note="Show the preview to the user. Call again with the same arguments plus "
                    "confirm_token only after they approve.")


def _profile_rows(profiles):
    return [{k: pr.get(k) for k in PROFILE_FIELDS}
            for pr in profiles if 1 <= pr.get("profile_index", 0) <= 6]


def _slim(item):
    return {k: item.get(k) for k in LIBRARY_FIELDS}


def _ok(**kw):
    return json.dumps({"success": True, **kw})


def _err(e):
    return json.dumps({"success": False, "error": str(e)})


def _tool(fn):
    def handler(params, **kwargs):
        del kwargs
        try:
            return fn(params or {})
        except Exception as e:  # noqa: BLE001 - tools must return, never raise
            return _err(e)
    return handler


# --- read tools --------------------------------------------------------------

def nuvio_status(p):
    c = client()
    user = c.user() or {}
    # no account email: answers get relayed to voice and Slack
    return _ok(plugin_version=VERSION, api_url=c.base, signed_in=bool(user),
               writes_enabled=writes_enabled(c.env), overview=c.rpc("get_sync_overview"))


def nuvio_list_profiles(p):
    return _ok(profiles=_profile_rows(client().profiles()))


def nuvio_get_library(p):
    profile = _profile_id(p)
    items = client().library(profile)
    q = (p.get("query") or "").lower()
    ctype = p.get("content_type")
    hits = [i for i in items if (not q or q in (i.get("name") or "").lower())
            and (not ctype or i.get("content_type") == ctype)]
    limit = int(p.get("limit", 100))
    return _ok(profile=profile, total_in_library=len(items), matches=len(hits),
               items=[_slim(i) for i in hits[:limit]])


def nuvio_list_addons(p):
    profile = _profile_id(p)
    rows = client().addons(profile)
    return _ok(profile=profile, addons=[{k: a.get(k) for k in ("url", "name", "enabled", "sort_order")}
                                         for a in rows])


def nuvio_get_watch_history(p):
    profile = _profile_id(p)
    rows = client().watched(profile, int(p.get("limit", 50)))
    return _ok(profile=profile, items=[{k: r.get(k) for k in
               ("content_id", "content_type", "title", "season", "episode", "watched_at")}
               for r in rows])


def nuvio_list_avatars(p):
    return _ok(avatars=[{k: a.get(k) for k in ("id", "display_name", "category")}
                        for a in client().rpc("get_avatar_catalog") or [] if a.get("is_active")])


# --- write tools -------------------------------------------------------------

def nuvio_add_library_items(p):
    profile = _profile_id(p)
    items = p.get("items") or []
    if not items:
        raise ValueError("items is required")
    for i in items:
        if not i.get("content_id") or i.get("content_type") not in ("movie", "series"):
            raise ValueError("each item needs content_id and content_type 'movie' or 'series'")
    c = client()
    existing = {(i["content_id"], i["content_type"]) for i in c.library(profile)}
    # Skip items already present so a sparse upsert cannot blank their metadata.
    new = [i for i in items if (i["content_id"], i["content_type"]) not in existing]
    skipped = [i["content_id"] for i in items if i not in new]
    now = int(time.time() * 1000)
    new = [{**i, "added_at": i.get("added_at", now)} for i in new]
    if new:
        _backup("add-library-p%d" % profile, new)
        c.upsert_library(profile, new)
    return _ok(profile=profile, added=[i["content_id"] for i in new], already_present=skipped)


def nuvio_remove_library_items(p):
    profile = _profile_id(p)
    keys = [{"content_id": k["content_id"], "content_type": k["content_type"]}
            for k in p.get("keys") or []]
    if not keys:
        raise ValueError("keys is required")
    c = client()
    lib = {(i["content_id"], i["content_type"]): i for i in c.library(profile)}
    found = [lib[(k["content_id"], k["content_type"])] for k in keys
             if (k["content_id"], k["content_type"]) in lib]
    if not found:
        return _ok(profile=profile, removed=[], note="none of the keys are in this library")
    pending = _confirm("remove_library_items", p,
                       {"profile": profile, "will_remove": [_slim(i) for i in found]})
    if pending:
        return pending
    backup = _backup("remove-library-p%d" % profile, found)
    c.delete_library(profile, [{"content_id": i["content_id"], "content_type": i["content_type"]}
                               for i in found])
    return _ok(profile=profile, removed=[i["content_id"] for i in found], backup=backup)


def nuvio_create_profile(p):
    name = (p.get("name") or "").strip()
    if not name:
        raise ValueError("name is required")
    c = client()
    rows = _profile_rows(c.profiles())
    if not rows:
        # Accounts that never created a profile have no rows; the app's implicit
        # profile 1 would be at risk in a full-replace push, so leave it to the app.
        raise RuntimeError("this account has no profile records yet; create the first "
                           "extra profile in the Nuvio app, then retry")
    used = {r["profile_index"] for r in rows}
    free = [i for i in range(1, 7) if i not in used]
    if not free:
        raise ValueError("account already has 6 profiles")
    new = {"profile_index": free[0], "name": name,
           "avatar_color_hex": p.get("avatar_color_hex", "#1E88E5"),
           "uses_primary_addons": bool(p.get("uses_primary_addons", False))}
    if p.get("avatar_id"):
        new["avatar_id"] = p["avatar_id"]
    _backup("profiles", rows)
    c.push_profiles(rows + [new])
    return _ok(created=new)


def nuvio_update_profile(p):
    profile = _profile_id(p)
    changes = {k: p[k] for k in ("name", "avatar_color_hex", "avatar_id", "avatar_url",
                                 "uses_primary_addons") if k in p}
    if not changes:
        raise ValueError("nothing to update")
    c = client()
    rows = _profile_rows(c.profiles())
    target = next((r for r in rows if r["profile_index"] == profile), None)
    if target is None:
        raise ValueError("profile %d does not exist" % profile)
    _backup("profiles", rows)
    target.update(changes)
    c.push_profiles(rows)
    return _ok(updated=target)


def nuvio_delete_profile(p):
    profile = _profile_id(p)
    if profile == 1:
        raise ValueError("profile 1 is the primary profile and cannot be deleted")
    c = client()
    target = next((r for r in _profile_rows(c.profiles()) if r["profile_index"] == profile), None)
    if target is None:
        raise ValueError("profile %d does not exist" % profile)
    library = c.library(profile)
    addons = c.addons(profile)
    pending = _confirm("delete_profile", p, {
        "profile": target, "library_items": len(library), "addons": len(addons),
        "warning": "Deletes the profile and ALL its addons, collections, library, "
                   "watch progress and watch history."})
    if pending:
        return pending
    backup = _backup("delete-profile-p%d" % profile, {
        "profile": target, "library": library, "addons": addons,
        "watched": c.watched(profile, 100000)})
    c.delete_profile(profile)
    return _ok(deleted=target, backup=backup)


def _addon_rows(c, profile):
    return [{k: a.get(k) for k in ("url", "name", "enabled", "sort_order")}
            for a in c.addons(profile)]


def nuvio_add_addon(p):
    profile = _profile_id(p)
    url = (p.get("url") or "").strip()
    if not url.startswith(("https://", "http://")):
        raise ValueError("url must be an http(s) addon manifest URL")
    c = client()
    rows = _addon_rows(c, profile)
    if any(a["url"] == url for a in rows):
        return _ok(profile=profile, note="addon already installed", url=url)
    new = {"url": url, "name": p.get("name"), "enabled": bool(p.get("enabled", True)),
           "sort_order": max([a["sort_order"] or 0 for a in rows], default=-1) + 1}
    _backup("addons-p%d" % profile, rows)
    c.push_addons(profile, rows + [new])
    return _ok(profile=profile, added=new)


def nuvio_remove_addon(p):
    profile = _profile_id(p)
    url = p.get("url")
    c = client()
    rows = _addon_rows(c, profile)
    target = next((a for a in rows if a["url"] == url), None)
    if target is None:
        raise ValueError("addon %s is not installed on profile %d" % (url, profile))
    pending = _confirm("remove_addon", p, {"profile": profile, "will_remove": target})
    if pending:
        return pending
    backup = _backup("addons-p%d" % profile, rows)
    c.push_addons(profile, [a for a in rows if a is not target])
    return _ok(profile=profile, removed=target, backup=backup)


# --- registration ------------------------------------------------------------

PROFILE = {"type": "integer", "description": "Profile index 1-6. Default 1."}
CONFIRM = {"type": "string", "description": "Token from the preview call. Omit on the first call."}
KEY = {"type": "object", "properties": {
    "content_id": {"type": "string", "description": "e.g. 'tmdb:550' or 'tt0137523'"},
    "content_type": {"type": "string", "enum": ["movie", "series"]}},
    "required": ["content_id", "content_type"]}
ITEM = {"type": "object", "properties": {
    **KEY["properties"],
    "name": {"type": "string"}, "poster": {"type": "string"},
    "release_info": {"type": "string"}, "description": {"type": "string"},
    "genres": {"type": "array", "items": {"type": "string"}}},
    "required": ["content_id", "content_type"]}


def _schema(name, description, properties=None, required=None):
    return {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties or {},
                           "required": required or []}}


READ_TOOLS = [
    (_schema("nuvio_status", "Check the Nuvio connection: signed-in account, whether writes "
             "are enabled, and per-profile counts of addons, library items and history."),
     nuvio_status),
    (_schema("nuvio_list_profiles", "List the account's profiles (index 1-6, name, avatar, "
             "whether it shares profile 1's addons)."), nuvio_list_profiles),
    (_schema("nuvio_get_library", "Get a profile's library (saved/bookmarked titles). "
             "Optionally filter by title substring or type.",
             {"profile": PROFILE,
              "query": {"type": "string", "description": "Case-insensitive title substring."},
              "content_type": {"type": "string", "enum": ["movie", "series"]},
              "limit": {"type": "integer", "description": "Max items returned. Default 100."}}),
     nuvio_get_library),
    (_schema("nuvio_list_addons", "List a profile's installed addons in display order.",
             {"profile": PROFILE}), nuvio_list_addons),
    (_schema("nuvio_get_watch_history", "Get a profile's most recently watched titles.",
             {"profile": PROFILE,
              "limit": {"type": "integer", "description": "Max rows. Default 50."}}),
     nuvio_get_watch_history),
    (_schema("nuvio_list_avatars", "List avatar IDs usable as a profile's avatar_id."),
     nuvio_list_avatars),
]

WRITE_TOOLS = [
    (_schema("nuvio_add_library_items", "Add titles to a profile's library. Titles already "
             "in the library are left untouched.",
             {"profile": PROFILE, "items": {"type": "array", "items": ITEM}}, ["items"]),
     nuvio_add_library_items),
    (_schema("nuvio_remove_library_items", "Remove titles from a profile's library. Two-step: "
             "the first call returns a preview and confirm_token; repeat with the token after "
             "the user approves.",
             {"profile": PROFILE, "keys": {"type": "array", "items": KEY},
              "confirm_token": CONFIRM}, ["keys"]),
     nuvio_remove_library_items),
    (_schema("nuvio_create_profile", "Create a profile in the first free slot (max 6).",
             {"name": {"type": "string"},
              "avatar_color_hex": {"type": "string", "description": "e.g. '#FF5722'"},
              "avatar_id": {"type": "string", "description": "From nuvio_list_avatars."},
              "uses_primary_addons": {"type": "boolean",
                                      "description": "Share profile 1's addons."}},
             ["name"]), nuvio_create_profile),
    (_schema("nuvio_update_profile", "Rename a profile or change its avatar or addon sharing.",
             {"profile": PROFILE, "name": {"type": "string"},
              "avatar_color_hex": {"type": "string"}, "avatar_id": {"type": "string"},
              "avatar_url": {"type": "string"}, "uses_primary_addons": {"type": "boolean"}},
             ["profile"]), nuvio_update_profile),
    (_schema("nuvio_delete_profile", "Delete a profile and ALL its data (library, addons, "
             "history). Profile 1 cannot be deleted. Two-step confirmation like "
             "nuvio_remove_library_items.",
             {"profile": PROFILE, "confirm_token": CONFIRM}, ["profile"]),
     nuvio_delete_profile),
    (_schema("nuvio_add_addon", "Install an addon on a profile by its manifest URL.",
             {"profile": PROFILE, "url": {"type": "string", "description": "manifest.json URL"},
              "name": {"type": "string"}, "enabled": {"type": "boolean"}}, ["url"]),
     nuvio_add_addon),
    (_schema("nuvio_remove_addon", "Uninstall an addon from a profile. Two-step confirmation "
             "like nuvio_remove_library_items.",
             {"profile": PROFILE, "url": {"type": "string"}, "confirm_token": CONFIRM}, ["url"]),
     nuvio_remove_addon),
]


def tools(env=None):
    return READ_TOOLS + (WRITE_TOOLS if writes_enabled(env) else [])


def register(ctx):
    for schema, fn in tools():
        ctx.register_tool(name=schema["name"], toolset="nuvio", schema=schema,
                          handler=_tool(fn), description=schema["description"])
