import base64
import json
import unittest
from unittest.mock import patch

from fleet import GitHub, jwt, runner_name, runner_labels, validate


class FleetTests(unittest.TestCase):
    def test_jwt(self):
        token = jwt("client", 1000, lambda data: b"signature")
        h, payload, signature = token.split(".")
        decoded = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        self.assertEqual(decoded, {"iat": 940, "exp": 1540, "iss": "client"})
        self.assertEqual(signature, "c2lnbmF0dXJl")

    def test_name_and_protocol(self):
        with patch("fleet.socket.gethostname", return_value="0123456789ab"):
            self.assertEqual(runner_name(), "mrmap-runner-docker-0123456789ab")
        with patch("fleet.socket.gethostname", return_value="shared"):
            with self.assertRaises(RuntimeError):
                runner_name()
        for bad in ["runner01", "mrmap-runner-docker-../../", None]:
            with self.assertRaises(ValueError):
                validate({"action": "remove", "name": bad})
        self.assertEqual(validate({"action": "ping"}), ("ping", None))

    def test_profile_labels(self):
        name = "mrmap-runner-docker-0123456789ab"
        self.assertEqual(runner_labels("mrmap-agent", "provider-a", name),
                         ("mrmap-agent", "opencode", name, "mrmap-profile-provider-a"))
        self.assertNotIn("mrmap-agent", runner_labels("mrmap-agent-pilot", "provider-b", name))
        for bad in ["", "PROVIDER-A", "a,b", "a/b", "a" * 41]:
            with self.assertRaises(ValueError):
                runner_labels("mrmap-agent", bad, name)

    def test_app_token_scope_and_cache(self):
        github = GitHub("Iv1.test", "123")
        with patch("fleet.sign", return_value=b"signature"), patch.object(
            github, "request", side_effect=[{"token": "installation"}, {"token": "one"}, {"token": "two"}]
        ) as request:
            self.assertEqual(github.registration(), "one")
            self.assertEqual(github.registration(), "two")
            self.assertEqual(request.call_count, 3)
            args = request.call_args_list[0].args
            self.assertEqual(args[1], "/app/installations/123/access_tokens")
            self.assertEqual(args[3], {"repositories": ["mrmap-agent"], "permissions": {"administration": "write"}})

    def test_remove_exact_name_and_refuse_busy(self):
        github = GitHub("client", "123")
        github.token, github.refresh_at = "installation", float("inf")
        name = "mrmap-runner-docker-0123456789ab"
        with patch.object(github, "request", side_effect=[
            {"runners": [{"id": 4, "name": "mrmap-runner-01", "busy": False},
                         {"id": 5, "name": name, "busy": False, "status": "offline"}]}, {}
        ]) as request:
            github.remove(name)
            self.assertEqual(request.call_args.args[1], "/repos/mrmap-community/mrmap-agent/actions/runners/5")
        with patch.object(github, "request", return_value={"runners": [{"id": 5, "name": name, "busy": True}]}) as request:
            with self.assertRaises(RuntimeError):
                github.remove(name)
            self.assertEqual(request.call_count, 1)


if __name__ == "__main__":
    unittest.main()
