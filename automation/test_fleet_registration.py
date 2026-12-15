import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import patch, call

spec = importlib.util.spec_from_file_location(
    "fleet", Path(__file__).resolve().parents[1] / "docker/runner/fleet.py"
)
fleet = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fleet)


class FleetRegistrationTests(unittest.TestCase):
    def github(self, scope):
        with patch.dict(os.environ, {"RUNNER_REGISTRATION_SCOPE": scope}):
            return fleet.GitHub("client", "123")

    def test_registration_endpoints(self):
        for scope, base in (
            ("repository", "/repos/mrmap-community/mrmap-agent"),
            ("organization", "/orgs/mrmap-community"),
        ):
            with self.subTest(scope=scope):
                gh = self.github(scope)
                with patch.object(gh, "installation_token", return_value="app"), patch.object(
                    gh, "request", return_value={"token": "registration"}
                ) as request:
                    self.assertEqual(gh.registration(), "registration")
                    request.assert_called_once_with(
                        "POST", base + "/actions/runners/registration-token", "app"
                    )

    def test_organization_token_permissions(self):
        gh = self.github("organization")
        with patch.object(fleet, "jwt", return_value="jwt"), patch.object(
            gh, "request", return_value={"token": "app"}
        ) as request:
            self.assertEqual(gh.installation_token(), "app")
            request.assert_called_once_with(
                "POST", "/app/installations/123/access_tokens", "jwt",
                {"permissions": {"organization_self_hosted_runners": "write"}},
            )

    def test_cleanup_only_lists_production_group(self):
        gh = self.github("organization")
        name = "mrmap-runner-docker-123456abcdef"
        with patch.object(gh, "installation_token", return_value="app"), patch.object(
            gh, "request", side_effect=[{"runners": [{"name": name, "id": 9, "busy": False, "status": "offline"}]}, {}]
        ) as request:
            gh.remove(name)
            self.assertEqual(request.call_args_list, [
                call("GET", "/orgs/mrmap-community/actions/runner-groups/4/runners?per_page=100&page=1", "app"),
                call("DELETE", "/orgs/mrmap-community/actions/runners/9", "app"),
            ])

    def test_busy_runner_not_removed(self):
        gh = self.github("organization")
        name = "mrmap-runner-docker-123456abcdef"
        with patch.object(gh, "installation_token", return_value="app"), patch.object(
            gh, "request", return_value={"runners": [{"name": name, "id": 9, "busy": True}]}
        ) as request:
            with self.assertRaises(RuntimeError):
                gh.remove(name)
            self.assertEqual(request.call_count, 1)

    def test_invalid_scope_rejected(self):
        with self.assertRaises(ValueError):
            self.github("invalid")

    def test_foreign_name_never_reaches_api(self):
        gh = self.github("organization")
        with patch.object(gh, "request") as request:
            with self.assertRaises(ValueError):
                gh.remove("foreign-runner")
            request.assert_not_called()

    def test_absent_runner_never_removed(self):
        for scope in ("organization", "repository"):
            gh = self.github(scope)
            with patch.object(gh, "installation_token", return_value="app"), patch.object(
                gh, "request", return_value={"runners": [{"name": "foreign", "id": 9, "busy": False, "status": "offline"}]}
            ) as request:
                gh.remove("mrmap-runner-docker-123456abcdef")
                self.assertEqual(request.call_count, 1)

    def test_repository_token_scope_preserved(self):
        gh = self.github("repository")
        with patch.object(fleet, "jwt", return_value="jwt"), patch.object(
            gh, "request", return_value={"token": "app"}
        ) as request:
            gh.installation_token()
            self.assertEqual(request.call_args.args[3], {
                "repositories": ["mrmap-agent"], "permissions": {"administration": "write"}})

    def test_idle_online_runner_is_not_removed(self):
        gh = self.github("organization")
        name = "mrmap-runner-docker-123456abcdef"
        with patch.object(gh, "installation_token", return_value="app"), patch.object(
            gh, "request", return_value={"runners": [{"name": name, "id": 9, "busy": False, "status": "online"}]}
        ) as request:
            with self.assertRaises(RuntimeError):
                gh.remove(name)
            self.assertEqual(request.call_count, 1)
