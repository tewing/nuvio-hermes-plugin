"""Minimal client for the Nuvio Server API (https://nuvio.tv/docs/server-api).

Stdlib only. Handles sign-in, rotating refresh tokens (persisted to a 0600
file so a restart does not need the password), and one retry on 401.
"""

import json
import os
import urllib.error
import urllib.request

DEFAULT_API_URL = "https://api.nuvio.tv"


class NuvioError(RuntimeError):
    pass


def _urllib_transport(method, url, headers, body):
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class _ProfileEnv:
    """Env lookups through Hermes's profile secret scope. A multiplexed gateway serves several
    profiles from one process, so os.environ holds only the pod-wide env, never a profile's keys."""

    def __init__(self, get_secret, get_hermes_home):
        self._get, self._home = get_secret, get_hermes_home

    def get(self, name, default=None):
        if name == "HERMES_HOME":  # per-profile home (delegated routes override it)
            return str(self._home())
        return self._get(name, default)


def default_env():
    try:
        from agent.secret_scope import get_secret
        from hermes_constants import get_hermes_home
    except ImportError:  # outside Hermes (tests, scripts)
        return os.environ
    return _ProfileEnv(get_secret, get_hermes_home)


def state_dir(env):
    d = env.get("NUVIO_STATE_DIR")
    if not d:
        home = env.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
        d = os.path.join(home, "nuvio")
    return d


class Nuvio:
    def __init__(self, env=None, transport=None):
        self.env = default_env() if env is None else env
        self.base = self.env.get("NUVIO_API_URL", DEFAULT_API_URL).rstrip("/")
        # Nuvio's public "publishable key", copied from https://nuvio.tv/docs/server-api.
        self.key = self.env.get("NUVIO_API_KEY")
        self.client_id = self.env.get("NUVIO_CLIENT_ID", "nuvio-hermes-plugin")
        self.state = state_dir(self.env)
        self.transport = transport or _urllib_transport
        self.access = None

    # --- token storage ------------------------------------------------------

    def _token_file(self):
        return os.path.join(self.state, "refresh_token")

    def _saved_refresh(self):
        try:
            with open(self._token_file()) as f:
                return f.read().strip() or None
        except OSError:  # missing or unreadable (e.g. owned by another user): sign in again
            return None

    def _save_refresh(self, token):
        # Best effort: a failed save only costs a password sign-in after restart.
        try:
            os.makedirs(self.state, mode=0o700, exist_ok=True)
            fd = os.open(self._token_file(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(token)
        except OSError:
            pass

    # --- http ---------------------------------------------------------------

    def _raw(self, method, path, body=None, auth=True):
        if not self.key:
            raise NuvioError("NUVIO_API_KEY is not set: copy the publishable key from "
                             "https://nuvio.tv/docs/server-api")
        headers = {"apikey": self.key, "Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = "Bearer " + self.access
        data = json.dumps(body).encode() if body is not None else None
        status, raw = self.transport(method, self.base + path, headers, data)
        text = raw.decode() if raw else ""
        try:
            parsed = json.loads(text) if text.strip() else None
        except json.JSONDecodeError:
            parsed = text
        return status, parsed

    def _auth(self, grant, body):
        status, data = self._raw("POST", "/auth/v1/token?grant_type=" + grant, body, auth=False)
        if status != 200 or not isinstance(data, dict) or "access_token" not in data:
            return False
        self.access = data["access_token"]
        if data.get("refresh_token"):
            self._save_refresh(data["refresh_token"])
        return True

    def login(self):
        # Saved token wins over env: env refresh tokens go stale after first rotation.
        for token in (self._saved_refresh(), self.env.get("NUVIO_REFRESH_TOKEN")):
            if token and self._auth("refresh_token", {"refresh_token": token}):
                return
        email, password = self.env.get("NUVIO_EMAIL"), self.env.get("NUVIO_PASSWORD")
        if email and password and self._auth("password", {"email": email, "password": password}):
            return
        raise NuvioError(
            "Nuvio sign-in failed: set NUVIO_EMAIL + NUVIO_PASSWORD or a valid NUVIO_REFRESH_TOKEN"
        )

    def call(self, method, path, body=None):
        if self.access is None:
            self.login()
        status, data = self._raw(method, path, body)
        if status == 401:
            self.access = None
            self.login()
            status, data = self._raw(method, path, body)
        if status >= 400:
            msg = (data.get("message") or data.get("msg")) if isinstance(data, dict) else data
            raise NuvioError("Nuvio API %s %s -> %s: %s" % (method, path, status, msg))
        return data

    def rpc(self, fn, body=None):
        return self.call("POST", "/rest/v1/rpc/" + fn, body if body is not None else {})

    # --- reads --------------------------------------------------------------

    def user(self):
        return self.call("GET", "/auth/v1/user")

    def profiles(self):
        return self.rpc("sync_pull_profiles") or []

    def addons(self, profile):
        return self.call(
            "GET", "/rest/v1/addons?select=*&profile_id=eq.%d&order=sort_order" % profile
        ) or []

    def library(self, profile, page=500):
        items, offset = [], 0
        while True:
            rows = self.rpc("sync_pull_library",
                            {"p_profile_id": profile, "p_limit": page, "p_offset": offset}) or []
            items.extend(rows)
            if len(rows) < page:
                return items
            offset += page

    def watched(self, profile, limit):
        return self.rpc("sync_pull_watched_items",
                        {"p_profile_id": profile, "p_page": 1, "p_page_size": limit}) or []

    # --- writes -------------------------------------------------------------

    def push_profiles(self, profiles):
        # Full replace over slots 1..6: callers must send the complete list.
        return self.rpc("sync_push_profiles",
                        {"p_client_max_profiles": 6, "p_profiles": profiles})

    def push_addons(self, profile, addons):
        # Full replace for this profile: callers must send the complete list.
        return self.rpc("sync_push_addons", {"p_profile_id": profile, "p_addons": addons})

    def upsert_library(self, profile, items):
        for i in range(0, len(items), 500):
            self.rpc("sync_push_library_items", {"p_profile_id": profile,
                     "p_origin_client_id": self.client_id, "p_items": items[i:i + 500]})

    def delete_library(self, profile, keys):
        for i in range(0, len(keys), 500):
            self.rpc("sync_delete_library_items", {"p_profile_id": profile,
                     "p_origin_client_id": self.client_id, "p_keys": keys[i:i + 500]})

    def delete_profile(self, profile):
        return self.rpc("sync_delete_profile_data", {"p_profile_id": profile})
