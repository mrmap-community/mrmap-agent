import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import serena_pilot as pilot


class Pilot(unittest.TestCase):
    def test_isolated_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            repo = work / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            for name in ("source.py", "test.tsx", ".serena/project.yml", ".env", "tsconfig.json"):
                file = repo / name
                file.parent.mkdir(exist_ok=True)
                file.write_text("test")
            (repo / "linked.py").symlink_to(repo / ".env")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            (repo / "extra.py").write_text("extra")
            cfg = work / "opencode.json"
            cfg.write_text('{"mcp":{"servers":{"orm-lens":{}}}}')
            pilot.configure(repo, work)
            root = work / "navigation-source"
            self.assertEqual(sorted(p.name for p in root.glob("*.py")), ["source.py"])
            self.assertFalse((root / ".env").exists())
            project = json.loads((root / ".serena/project.yml").read_text())
            self.assertTrue(project["read_only"])
            self.assertEqual(project["language_servers"], ["python", "typescript"])
            servers = json.loads(cfg.read_text())["mcp"]["servers"]
            self.assertEqual(set(servers), {"orm-lens", "serena"})
            self.assertEqual(servers["serena"]["command"][:2], ["/usr/bin/env", "-i"])
            home = work / "navigation-home"
            prompt = json.loads((home / "prompt_templates" / "connection_prompt.yml").read_text())
            self.assertEqual(list(prompt["prompts"]), ["connection_prompt"])
            self.assertNotIn("initial_instructions", prompt["prompts"]["connection_prompt"])
            self.assertEqual(subprocess.check_output(["git", "diff"], cwd=repo), b"")

    def test_reject_unfiltered_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "opencode.json").write_text('{"mcp":{"servers":{"serena":{}}}}')
            with self.assertRaises(ValueError):
                pilot.configure(root, root)

    def test_extra_tools_gate(self):
        expected = sorted(set(pilot.TOOLS_BASE) | set(pilot.EXTRA_TOOLS))
        for enabled, tools in ((False, list(pilot.TOOLS_BASE)), (True, expected)):
            with self.subTest(enabled=enabled):
                with tempfile.TemporaryDirectory() as tmp:
                    work = Path(tmp).resolve()
                    repo = work / "repo"
                    subprocess.run(["git", "init", "-q", str(repo)], check=True)
                    (repo / "source.py").write_text("test")
                    subprocess.run(["git", "add", "."], cwd=repo, check=True)
                    cfg = work / "opencode.json"
                    cfg.write_text('{"mcp":{"servers":{"orm-lens":{}}}}')
                    env = {"SERENA_EXTRA_TOOLS": "1"} if enabled else {}
                    with mock.patch.dict(os.environ, env, clear=False):
                        if not enabled:
                            os.environ.pop("SERENA_EXTRA_TOOLS", None)
                        pilot.configure(repo, work)
                        self.assertEqual(pilot.exposed_tools(), tools)
                    project = json.loads(
                        (work / "navigation-source" / ".serena" / "project.yml").read_text())
                    serena = json.loads((work / "navigation-home" / "serena_config.yml").read_text())
                    self.assertEqual(project["fixed_tools"], tools)
                    self.assertEqual(serena["fixed_tools"], tools)
