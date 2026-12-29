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

    def test_checkout_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            repo = work / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "source.py").write_text("def f():\n    return 1\n")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@invalid",
                            "commit", "-q", "-m", "init"], cwd=repo, check=True)
            cfg = work / "opencode.json"
            cfg.write_text('{"mcp":{"servers":{"orm-lens":{}}}}')
            with mock.patch.dict(os.environ, {"SERENA_CHECKOUT": "1"}):
                pilot.configure(repo, work)
                pilot.exclude_from_publish(repo)  # idempotent excludes
            self.assertFalse((work / "navigation-source").exists())
            project = json.loads((repo / ".serena" / "project.yml").read_text())
            self.assertTrue(project["read_only"])
            self.assertEqual(project["fixed_tools"], pilot.exposed_tools())
            command = json.loads(cfg.read_text())["mcp"]["servers"]["serena"]["command"]
            self.assertEqual(command[command.index("--project") + 1], str(repo))
            exclude = (repo / ".git" / "info" / "exclude").read_text()
            self.assertEqual(exclude.count(".serena/"), 1)
            # Nothing the pilot created may reach the publish diff.
            self.assertEqual(subprocess.check_output(
                ["git", "status", "--porcelain"], cwd=repo), b"")

    def test_edit_tools_gate(self):
        for checkout, enabled in ((False, False), (True, True)):
            with self.subTest(checkout=checkout):
                with tempfile.TemporaryDirectory() as tmp:
                    work = Path(tmp).resolve()
                    repo = work / "repo"
                    subprocess.run(["git", "init", "-q", str(repo)], check=True)
                    (repo / "source.py").write_text("def f():\n    return 1\n")
                    subprocess.run(["git", "add", "."], cwd=repo, check=True)
                    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@invalid",
                                    "commit", "-q", "-m", "init"], cwd=repo, check=True)
                    cfg = work / "opencode.json"
                    cfg.write_text('{"mcp":{"servers":{"orm-lens":{}}}}')
                    env = {"SERENA_EDIT_TOOLS": "1"}
                    if checkout:
                        env["SERENA_CHECKOUT"] = "1"
                    with mock.patch.dict(os.environ, env, clear=False):
                        os.environ.pop("SERENA_CHECKOUT", None)
                        os.environ.update(env)
                        pilot.configure(repo, work)
                        expected = set(pilot.exposed_tools(checkout))
                    root = repo if checkout else work / "navigation-source"
                    project = json.loads((root / ".serena" / "project.yml").read_text())
                    self.assertEqual(project["read_only"], not enabled)
                    self.assertEqual(set(project["fixed_tools"]) & set(pilot.EDIT_TOOLS),
                                     set(pilot.EDIT_TOOLS) if enabled else set())
                    self.assertEqual(set(project["fixed_tools"]), expected)
                    # The edit decision rule rides the connection prompt only
                    # with the edit canary on; with it off the prompt stays the
                    # neutralization text alone.
                    prompt = json.loads((work / "navigation-home" / "prompt_templates" / "connection_prompt.yml").read_text())
                    prompt = prompt["prompts"]["connection_prompt"]
                    self.assertEqual("replace_symbol_body" in prompt, enabled)
                    self.assertIn("Use only the tools listed", prompt)

    def test_checkout_mode_in_shared_cache_worktree(self):
        # The runner reuses one bare clone and checks each job out as a linked
        # worktree; info/exclude only takes effect from the common dir.
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            cache = work / "repository.git"
            subprocess.run(["git", "init", "-q", "--bare", str(cache)], check=True)
            seed = work / "seed"
            subprocess.run(["git", "init", "-q", str(seed)], check=True)
            (seed / "source.py").write_text("def f():\n    return 1\n")
            subprocess.run(["git", "add", "."], cwd=seed, check=True)
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@invalid",
                            "commit", "-q", "-m", "init"], cwd=seed, check=True)
            subprocess.run(["git", "-C", str(seed), "push", "-q", str(cache), "HEAD:master"],
                           check=True)
            repo = work / "repo"
            subprocess.run(["git", "worktree", "add", "-q", "--detach", str(repo), "master"],
                           cwd=cache, check=True)
            self.assertTrue((repo / ".git").is_file())
            cfg = work / "opencode.json"
            cfg.write_text('{"mcp":{"servers":{"orm-lens":{}}}}')
            with mock.patch.dict(os.environ, {"SERENA_CHECKOUT": "1"}):
                pilot.configure(repo, work)
            self.assertEqual(subprocess.check_output(
                ["git", "status", "--porcelain"], cwd=repo), b"")
            # git add -A (the publish step) must not see the pilot's files.
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            staged = subprocess.check_output(
                ["git", "diff", "--cached", "--name-only"], cwd=repo).decode()
            self.assertEqual(staged, "")
            self.assertIn(".serena/", (cache / "info" / "exclude").read_text())

    def test_checkout_falls_back_when_serena_tracked(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            repo = work / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "source.py").write_text("test")
            (repo / ".serena").mkdir()
            (repo / ".serena" / "project.yml").write_text("mine")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@invalid",
                            "commit", "-q", "-m", "init"], cwd=repo, check=True)
            cfg = work / "opencode.json"
            cfg.write_text('{"mcp":{"servers":{"orm-lens":{}}}}')
            with mock.patch.dict(os.environ, {"SERENA_CHECKOUT": "1"}):
                pilot.configure(repo, work)
            self.assertTrue((work / "navigation-source").exists())
            self.assertEqual((repo / ".serena" / "project.yml").read_text(), "mine")
            command = json.loads(cfg.read_text())["mcp"]["servers"]["serena"]["command"]
            self.assertEqual(command[command.index("--project") + 1],
                             str(work / "navigation-source"))
            self.assertEqual(subprocess.check_output(
                ["git", "status", "--porcelain"], cwd=repo), b"")
