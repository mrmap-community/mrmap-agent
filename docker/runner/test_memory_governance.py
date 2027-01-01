"""Regression tests: the memory gate steps must receive the repository
variables, and the published knowledge records must stay machine-checkable.

These guard the Phase-1 findings: (a) MEMORY_* variables follow the
SONAR_RUNNERS pattern (${{ vars.X }} in the env of every job that runs the
gate), (b) records keep the governance invariants that make the CODEOWNERS
release process auditable.
"""
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ("task.yml", "review.yml", "preflight.yml")
MEMORY_VARS = ("MEMORY_RUNNERS", "MEMORY_IDENTITAET", "MEMORY_MCP_URL", "MEMORY_MCP_HOST")
STATUSES = {"kandidat", "validiert", "aktiv", "umstritten", "ersetzt", "zurueckgezogen"}
EVIDENZ = {"A", "B", "C", "D"}
MEMORY_TYPES = {"episodisch", "semantisch", "prozedural", "transaktiv"}


class WorkflowVariablePassing(unittest.TestCase):
    def gate_jobs(self, name):
        path = ROOT / ".github" / "workflows" / name
        text = path.read_text()
        self.assertIn("memory_gate.py", text, f"{name} must call the gate")
        try:
            import yaml
        except ImportError:
            yaml = None
        if yaml is None:
            # Fallback without PyYAML: textual pattern presence per file.
            for var in MEMORY_VARS:
                self.assertIn(f"{var}: ${{{{ vars.{var} }}}}", text,
                              f"{name} passes {var}")
            return
        doc = yaml.safe_load(text)
        checked = 0
        for jobname, job in (doc.get("jobs") or {}).items():
            steps = job.get("steps") or []
            if not any("memory_gate.py" in (s.get("run") or "") for s in steps):
                continue
            checked += 1
            env = dict(job.get("env") or {})
            for step in steps:
                if "memory_gate.py" in (step.get("run") or ""):
                    env.update(step.get("env") or {})
            for var in MEMORY_VARS:
                self.assertEqual(
                    env.get(var), f"${{{{ vars.{var} }}}}",
                    f"{name}:{jobname} must pass {var} like SONAR_RUNNERS",
                )
        self.assertGreater(checked, 0, f"{name} has no gate job")

    def test_task_workflows_pass_memory_variables(self):
        self.gate_jobs("task.yml")

    def test_review_workflow_passes_memory_variables(self):
        self.gate_jobs("review.yml")

    def test_preflight_workflow_passes_memory_variables(self):
        self.gate_jobs("preflight.yml")


class MemoryRecordInvariants(unittest.TestCase):
    def records(self):
        files = sorted((ROOT / "memory" / "records").glob("*.json"))
        self.assertTrue(files, "memory/records must exist")
        return {f.name: json.loads(f.read_text()) for f in files}

    def test_required_fields_and_enums(self):
        for name, r in self.records().items():
            for field in ("schema", "id", "title", "project", "repository", "scope",
                          "roles", "domains", "memory_type", "trigger_conditions",
                          "lesson", "applicability_constraints", "evidence",
                          "supporting_cases", "source_agent_roles", "confidence",
                          "evidence_quality", "first_observed_at", "last_observed_at",
                          "available_at", "status", "freigabe", "gedaechnis_notiz"):
                self.assertIn(field, r, f"{name}:{field}")
            self.assertEqual(r["schema"], "mrmap-memory-record/1", name)
            self.assertEqual(r["project"], "mrmap", name)
            self.assertIn(r["status"], STATUSES, name)
            self.assertIn(r["evidence_quality"], EVIDENZ, name)
            self.assertIn(r["memory_type"], MEMORY_TYPES, name)
            self.assertTrue(r["roles"] and r["domains"], name)
            # Quellenpflicht: ohne Belege kein Record.
            self.assertTrue(r["evidence"] and r["supporting_cases"], name)
            self.assertTrue(r["trigger_conditions"], name)
            for date in (r["first_observed_at"], r["last_observed_at"], r["available_at"]):
                self.assertRegex(date, r"^\d{4}-\d{2}-\d{2}$", name)
            self.assertLessEqual(r["first_observed_at"], r["last_observed_at"], name)

    def test_derived_note_matches_record(self):
        for name, r in self.records().items():
            note = r["gedaechnis_notiz"]
            self.assertTrue(note["content"].strip(), name)
            self.assertIn(f"evidenz:{r['evidence_quality']}", note["tags"], name)
            self.assertIn(f"typ:{r['memory_type']}", note["tags"], name)
            self.assertIn(f"status:{r['status']}", note["tags"], name)
            for role in r["roles"]:
                self.assertIn(f"rolle:{role}", note["tags"], name)

    def test_index_matches_records(self):
        index = json.loads((ROOT / "memory" / "index.json").read_text())
        listed = {e["id"] for e in index["records"]}
        self.assertEqual(listed, {r["id"] for r in self.records().values()},
                         "index and records must agree")
        for entry in index["records"]:
            self.assertTrue((ROOT / "memory" / entry["datei"]).exists(), entry["id"])


if __name__ == "__main__":
    unittest.main()
