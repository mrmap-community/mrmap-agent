"""Exercise the actual workflow shell model-selection statements with fake envs."""
import os
from pathlib import Path
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]


class ModelSelectionTests(unittest.TestCase):
    def test_model_precedence_in_all_workflows(self):
        expected = {"task.yml": (1, 2, 0), "preflight.yml": (0, 1, 0),
                    "smoke.yml": (5, 4, 0), "review.yml": (0, 0, 1)}
        for path, counts in expected.items():
            text = (ROOT / ".github/workflows" / path).read_text()
            for role, count in zip(("BUILD", "REPAIR", "REVIEW"), counts):
                statements = re.findall(r'^\s*(AGENT_MODEL="\$\{MRMAP_RUNNER_' + role + r'_MODEL:.*")$', text, re.M)
                self.assertEqual(len(statements), count, (path, role))
                for statement in statements:
                    for variables, model in [
                        ({"AGENT_MODEL": "legacy/coder"}, "legacy/coder"),
                        ({"AGENT_MODEL": "legacy/coder", "MRMAP_RUNNER_MODEL": "local/coder"}, "local/coder"),
                        ({"AGENT_MODEL": "legacy/coder", "MRMAP_RUNNER_MODEL": "local/coder",
                          "MRMAP_RUNNER_" + role + "_MODEL": "local/special"}, "local/special"),
                    ]:
                        result = subprocess.check_output(
                            ["bash", "-ec", statement + '; printf "%s" "$AGENT_MODEL"'],
                            env={"PATH": os.defpath, **variables}, text=True,
                        )
                        self.assertEqual(result, model)

    def test_all_production_agent_paths_check_delegated_config(self):
        for path, count in (("task.yml", 2), ("preflight.yml", 1), ("review.yml", 1)):
            text = (ROOT / ".github/workflows" / path).read_text()
            self.assertEqual(text.count('if gh auth token >/dev/null 2>&1; then'), count)
            self.assertEqual(text.count('test -r /etc/opencode/opencode.json'), count)
            self.assertEqual(text.count('test ! -w /etc/opencode/opencode.json'), count)
            self.assertEqual(text.count('test ! -S /var/run/docker.sock'), count)
            self.assertEqual(text.count('Refusing delegated execution with a MUI code-generation credential.'), count)
            self.assertEqual(
                text.count(
                    'jq \'.mcp.servers = ((.mcp.servers // {}) | '
                    'with_entries(select(.key == "orm-lens" or .key == "playwright")))\' '
                    'opencode.json > "$work/opencode.json"'
                ), count
            )
            self.assertEqual(text.count('mui-mcp_generateReactCode:*'), count)



if __name__ == "__main__":
    unittest.main()
