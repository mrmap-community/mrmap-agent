import datetime
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("watchdog", ROOT / "docker/watchdog/watchdog.py")
wd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wd)


class WatchdogTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.state = Path(self.directory.name) / "attempt"
        self.now = 1800000000
        self.api = Mock(side_effect=self.respond)
        self.pause = False
        self.workflow_state = "active"
        self.recent_age = None
        self.active = None
        self.posts = []

    def respond(self, method, path, body=None):
        if method == "POST":
            self.posts.append((path, body))
            return {}
        if path == wd.VARIABLE:
            return {"value": "false" if self.pause else "true"}
        if path == wd.WORKFLOW:
            return {"state": self.workflow_state}
        if path.endswith("branch=main&per_page=1"):
            when = self.now - self.recent_age if self.recent_age is not None else None
            return {"workflow_runs": [] if when is None else [{
                "created_at": datetime.datetime.fromtimestamp(when, datetime.timezone.utc)
                .strftime("%Y-%m-%dT%H:%M:%SZ")
            }]}
        for status in wd.ACTIVE:
            if path.endswith("status=" + status + "&per_page=1"):
                return {"workflow_runs": [{"id": 13}] if self.active == status else []}
        raise AssertionError("Unexpected endpoint")

    def tick(self, mode="dispatch"):
        return wd.tick(self.api, self.state, self.now, mode)

    def test_paused_no_other_calls(self):
        self.pause = True
        self.assertEqual(self.tick(), "paused")
        self.api.assert_called_once_with("GET", wd.VARIABLE)
        self.assertFalse(self.posts)

    def test_recent_dispatcher(self):
        self.recent_age = wd.STALE - 1
        self.assertEqual(self.tick(), "recent dispatcher")
        self.assertFalse(self.posts)

    def test_disabled_workflow(self):
        self.workflow_state = "disabled_manually"
        self.assertEqual(self.tick(), "workflow disabled")
        self.assertFalse(self.posts)

    def test_all_active_states_including_older_runs(self):
        for status in wd.ACTIVE:
            with self.subTest(status=status):
                self.active = status
                self.assertEqual(self.tick(), "dispatcher active")
        self.assertFalse(self.posts)

    def test_observe_never_mutates(self):
        self.assertEqual(self.tick("observe"), "would dispatch (observe only)")
        self.assertFalse(self.state.exists())
        self.assertFalse(self.posts)

    def test_stale_dispatcher_dispatches_only_default_branch_no_retry_inputs(self):
        self.recent_age = wd.STALE
        self.assertIn("dispatch requested", self.tick())
        self.assertEqual(self.posts, [(wd.WORKFLOW + "/dispatches", {"ref": "main"})])
        self.assertEqual(wd.last_attempt(self.state), self.now)

    def test_no_history_dispatches_and_cooldown_survives_restart(self):
        self.tick()
        self.assertEqual(self.tick(), "dispatch cooldown")
        self.now += wd.STALE
        self.assertIn("dispatch requested", self.tick())
        self.assertEqual(len(self.posts), 2)

    def test_ambiguous_post_not_replayed(self):
        def timeout(method, path, body=None):
            if method == "POST":
                raise TimeoutError()
            return self.respond(method, path, body)
        self.api.side_effect = timeout
        with self.assertRaises(TimeoutError):
            self.tick()
        self.api.side_effect = self.respond
        self.assertEqual(self.tick(), "dispatch cooldown")
        self.assertFalse(self.posts)

    def test_pause_between_scan_and_post(self):
        checks = iter(["true", "false"])
        def changed(method, path, body=None):
            if path == wd.VARIABLE:
                return {"value": next(checks)}
            return self.respond(method, path, body)
        self.api.side_effect = changed
        self.assertEqual(self.tick(), "paused")
        self.assertFalse(self.posts)

    def test_missing_variable_fails_closed(self):
        self.api.side_effect = HTTPError("", 404, "", {}, None)
        with self.assertRaises(HTTPError):
            self.tick()
        self.assertEqual(self.api.call_count, 1)
        self.assertFalse(self.posts)

    def test_malformed_state_fails_closed(self):
        self.state.write_text("invalid")
        with self.assertRaises(ValueError):
            self.tick()
        self.assertFalse(self.posts)

    def test_rate_limit_backoff(self):
        error = HTTPError("", 429, "", {"Retry-After": "3600"}, None)
        self.assertEqual(wd.error_delay(error, self.now), 3600)
        error = HTTPError("", 403, "", {"X-RateLimit-Remaining": "0",
                                        "X-RateLimit-Reset": str(self.now + 1800)}, None)
        self.assertEqual(wd.error_delay(error, self.now), 1801)
        self.assertEqual(wd.error_delay(TimeoutError(), self.now), wd.POLL)

    def test_token_scoped_to_controller_actions_and_variables(self):
        app = wd.GitHub("Iv1.test", "123")
        with patch.object(wd, "jwt", return_value="jwt"), patch.object(
            app, "request", return_value={"token": "token"}
        ) as request:
            self.assertEqual(app.installation_token(), "token")
            self.assertEqual(app.installation_token(), "token")
        request.assert_called_once_with(
            "POST", "/app/installations/123/access_tokens", "jwt",
            {"repositories": ["mrmap-agent"], "permissions": {"actions": "write", "actions_variables": "read"}},
        )

    def test_compose_credential_and_state_isolation(self):
        import yaml
        config = yaml.safe_load((ROOT / "compose.watchdog.yaml").read_text())
        self.assertEqual(set(config["services"]), {"watchdog"})
        service = config["services"]["watchdog"]
        self.assertEqual(service["secrets"], ["watchdog_key"])
        self.assertTrue(service["read_only"])
        self.assertEqual(service["cap_drop"], ["ALL"])
        self.assertEqual(service["container_name"], "mrmap-dispatch-watchdog")
        self.assertNotIn("privileged", service)
        self.assertNotIn("network_mode", service)
        self.assertEqual(service["volumes"][0]["read_only"], True)
        self.assertEqual(service["volumes"][1], "watchdog_state:/var/lib/mrmap-watchdog")
        self.assertIn(":-observe", service["environment"]["WATCHDOG_MODE"])


if __name__ == "__main__":
    unittest.main()
