"""Offline tests against a fake Nuvio backend. Run: python3 -m unittest discover tests"""

import importlib.util
import json
import pathlib
import sys
import tempfile
import unittest
from urllib.parse import urlparse, parse_qs

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "nuvio_plugin", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
plugin = importlib.util.module_from_spec(spec)
sys.modules["nuvio_plugin"] = plugin
spec.loader.exec_module(plugin)
Nuvio = sys.modules["nuvio_plugin.client"].Nuvio
ProfileEnv = sys.modules["nuvio_plugin.client"]._ProfileEnv
HOME = plugin.default_env().get("HERMES_HOME")


class FakeNuvio:
    def __init__(self):
        self.profiles = [{"profile_index": 1, "name": "Main", "user_id": "u"},
                         {"profile_index": 2, "name": "Kids", "user_id": "u"}]
        self.library = {1: [{"content_id": "tmdb:550", "content_type": "movie", "name": "Fight Club",
                             "poster": "p.jpg"}]}
        self.addons = {1: [{"url": "https://a/manifest.json", "name": "A", "enabled": True,
                            "sort_order": 0}]}
        self.calls = []
        self.refresh_ok = {"r0"}
        self.expire_next = False

    def __call__(self, method, url, headers, body):
        u = urlparse(url)
        path, q = u.path, parse_qs(u.query)
        b = json.loads(body) if body else {}
        self.calls.append((method, path, b))
        if path == "/auth/v1/token":
            if q["grant_type"] == ["password"] and b.get("password") == "pw":
                return self._tokens()
            if q["grant_type"] == ["refresh_token"] and b["refresh_token"] in self.refresh_ok:
                self.refresh_ok.discard(b["refresh_token"])  # rotation: single use
                return self._tokens()
            return 400, b'{"message":"bad"}'
        if headers.get("Authorization") != "Bearer access" or self.expire_next:
            self.expire_next = False
            return 401, b'{"message":"JWT expired"}'
        fn = path.rsplit("/", 1)[-1]
        if fn == "sync_pull_profiles":
            return self._json(self.profiles)
        if fn == "sync_push_profiles":
            self.profiles = b["p_profiles"]
            return 204, b""
        if fn == "sync_pull_library":
            rows = self.library.get(b["p_profile_id"], [])
            return self._json(rows[b["p_offset"]:b["p_offset"] + b["p_limit"]])
        if fn == "sync_push_library_items":
            self.library.setdefault(b["p_profile_id"], []).extend(b["p_items"])
            return 204, b""
        if fn == "sync_delete_library_items":
            keys = {(k["content_id"], k["content_type"]) for k in b["p_keys"]}
            self.library[b["p_profile_id"]] = [i for i in self.library[b["p_profile_id"]]
                                               if (i["content_id"], i["content_type"]) not in keys]
            return 204, b""
        if path == "/rest/v1/addons":
            return self._json(self.addons.get(int(q["profile_id"][0].split(".")[1]), []))
        if fn == "sync_push_addons":
            self.addons[b["p_profile_id"]] = b["p_addons"]
            return 204, b""
        if fn == "sync_pull_watched_items":
            return self._json([])
        if fn == "sync_delete_profile_data":
            self.profiles = [p for p in self.profiles if p["profile_index"] != b["p_profile_id"]]
            return 204, b""
        return 404, b'{"message":"unknown"}'

    def _tokens(self):
        new = "r%d" % len(self.calls)
        self.refresh_ok.add(new)
        return self._json({"access_token": "access", "refresh_token": new})

    @staticmethod
    def _json(obj):
        return 200, json.dumps(obj).encode()


def call(fn, **params):
    return json.loads(plugin._tool(fn)(params))


class PluginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.fake = FakeNuvio()
        env = {"NUVIO_API_KEY": "k", "NUVIO_EMAIL": "e@x", "NUVIO_PASSWORD": "pw", "NUVIO_STATE_DIR": self.tmp}
        plugin._clients[HOME] = Nuvio(env=env, transport=self.fake)
        plugin._pending.clear()

    def test_read_only_by_default(self):
        names = {s["name"] for s, _ in plugin.tools({})}
        self.assertNotIn("nuvio_delete_profile", names)
        self.assertIn("nuvio_delete_profile",
                      {s["name"] for s, _ in plugin.tools({"NUVIO_ALLOW_WRITES": "true"})})

    def test_refresh_token_persisted_and_401_retry(self):
        call(plugin.nuvio_list_profiles)
        saved = pathlib.Path(self.tmp, "refresh_token").read_text()
        # New client with no password must sign in from the saved rotated token.
        plugin._clients[HOME] = Nuvio(env={"NUVIO_API_KEY": "k", "NUVIO_STATE_DIR": self.tmp}, transport=self.fake)
        self.fake.expire_next = True
        r = call(plugin.nuvio_list_profiles)
        self.assertTrue(r["success"], r)
        self.assertNotEqual(saved, pathlib.Path(self.tmp, "refresh_token").read_text())

    def test_create_profile_keeps_existing(self):
        r = call(plugin.nuvio_create_profile, name="Guest")
        self.assertEqual(r["created"]["profile_index"], 3)
        self.assertEqual([p["name"] for p in self.fake.profiles], ["Main", "Kids", "Guest"])
        push = [c for c in self.fake.calls if c[1].endswith("sync_push_profiles")][0][2]
        self.assertEqual(push["p_client_max_profiles"], 6)

    def test_update_profile(self):
        call(plugin.nuvio_update_profile, profile=2, name="Teens")
        self.assertEqual([p["name"] for p in self.fake.profiles], ["Main", "Teens"])

    def test_profile_1_cannot_be_deleted(self):
        r = call(plugin.nuvio_delete_profile, profile=1)
        self.assertFalse(r["success"])
        self.assertEqual(len(self.fake.profiles), 2)

    def test_delete_profile_needs_matching_token(self):
        r = call(plugin.nuvio_delete_profile, profile=2)
        self.assertTrue(r["confirmation_required"])
        self.assertEqual(len(self.fake.profiles), 2)
        bad = call(plugin.nuvio_delete_profile, profile=2, confirm_token="nope")
        self.assertTrue(bad["confirmation_required"])
        r = call(plugin.nuvio_delete_profile, profile=2, confirm_token=bad["confirm_token"])
        self.assertIn("deleted", r)
        self.assertEqual(len(self.fake.profiles), 1)
        # Tokens are single use.
        again = call(plugin.nuvio_delete_profile, profile=2, confirm_token=bad["confirm_token"])
        self.assertFalse(again["success"])

    def test_token_bound_to_arguments(self):
        r = call(plugin.nuvio_remove_library_items,
                 keys=[{"content_id": "tmdb:550", "content_type": "movie"}])
        r2 = call(plugin.nuvio_delete_profile, profile=2, confirm_token=r["confirm_token"])
        self.assertTrue(r2["confirmation_required"])
        self.assertEqual(len(self.fake.profiles), 2)

    def test_add_library_skips_existing(self):
        r = call(plugin.nuvio_add_library_items, items=[
            {"content_id": "tmdb:550", "content_type": "movie"},
            {"content_id": "tmdb:1396", "content_type": "series", "name": "Breaking Bad"}])
        self.assertEqual(r["added"], ["tmdb:1396"])
        self.assertEqual(r["already_present"], ["tmdb:550"])
        self.assertEqual(self.fake.library[1][0]["poster"], "p.jpg")

    def test_remove_library_with_backup(self):
        key = [{"content_id": "tmdb:550", "content_type": "movie"}]
        t = call(plugin.nuvio_remove_library_items, keys=key)["confirm_token"]
        r = call(plugin.nuvio_remove_library_items, keys=key, confirm_token=t)
        self.assertEqual(r["removed"], ["tmdb:550"])
        self.assertEqual(self.fake.library[1], [])
        self.assertEqual(json.loads(pathlib.Path(r["backup"]).read_text())[0]["name"], "Fight Club")

    def test_addons_full_list_pushed(self):
        call(plugin.nuvio_add_addon, url="https://b/manifest.json")
        self.assertEqual([a["url"] for a in self.fake.addons[1]],
                         ["https://a/manifest.json", "https://b/manifest.json"])
        t = call(plugin.nuvio_remove_addon, url="https://a/manifest.json")["confirm_token"]
        call(plugin.nuvio_remove_addon, url="https://a/manifest.json", confirm_token=t)
        self.assertEqual([a["url"] for a in self.fake.addons[1]], ["https://b/manifest.json"])

    def test_unreadable_token_file_falls_back_to_password(self):
        import os
        call(plugin.nuvio_list_profiles)
        tok = pathlib.Path(self.tmp, "refresh_token")
        tok.write_text("stale")
        os.chmod(tok, 0)
        plugin._clients[HOME] = Nuvio(env={"NUVIO_API_KEY": "k", "NUVIO_EMAIL": "e@x",
                                    "NUVIO_PASSWORD": "pw", "NUVIO_STATE_DIR": self.tmp},
                               transport=self.fake)
        self.assertTrue(call(plugin.nuvio_list_profiles)["success"])

    def test_create_profile_refused_without_profile_rows(self):
        self.fake.profiles = []
        r = call(plugin.nuvio_create_profile, name="Kids")
        self.assertIn("no profile records", r["error"])
        self.assertFalse(any(c[1].endswith("sync_push_profiles") for c in self.fake.calls))

    def test_missing_api_key_is_clear(self):
        plugin._clients[HOME] = Nuvio(env={"NUVIO_EMAIL": "e@x", "NUVIO_PASSWORD": "pw"},
                               transport=self.fake)
        r = call(plugin.nuvio_list_profiles)
        self.assertIn("NUVIO_API_KEY", r["error"])

    def test_profile_env_reads_scope_and_home(self):
        scope = {"NUVIO_API_KEY": "media-key", "NUVIO_ALLOW_WRITES": "true"}
        env = ProfileEnv(lambda n, d=None: scope.get(n, d), lambda: pathlib.Path("/data/profiles/media"))
        c = Nuvio(env=env, transport=self.fake)
        self.assertEqual(c.key, "media-key")
        self.assertEqual(c.state, "/data/profiles/media/nuvio")
        self.assertTrue(plugin.writes_enabled(env))
        self.assertFalse(plugin.writes_enabled(ProfileEnv(lambda n, d=None: d, lambda: "/h")))

    def test_library_search(self):
        r = call(plugin.nuvio_get_library, query="fight")
        self.assertEqual(r["matches"], 1)
        self.assertEqual(call(plugin.nuvio_get_library, query="zzz")["matches"], 0)


if __name__ == "__main__":
    unittest.main()
