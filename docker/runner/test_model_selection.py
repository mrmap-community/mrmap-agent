"""Exercise the actual workflow shell model-selection statements with fake envs."""
import os
from pathlib import Path
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]


class ModelSelectionTests(unittest.TestCase):
    def test_model_precedence_in_all_workflows(self):
        expected = {"task.yml": (1, 2), "preflight.yml": (0, 1), "smoke.yml": (3, 2)}
        for path, counts in expected.items():
            text = (ROOT / ".github/workflows" / path).read_text()
            for role, count in zip(("BUILD", "REPAIR"), counts):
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


if __name__ == "__main__":
    unittest.main()
