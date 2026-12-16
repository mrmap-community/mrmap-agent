import importlib.util
import unittest
from pathlib import Path

path = Path(__file__).resolve().parents[1] / "docker/grounded-docs/license_policy.py"
spec = importlib.util.spec_from_file_location("license_policy", path)
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


class SchemaSignaturesTests(unittest.TestCase):
    def test_namespace_and_quotes(self):
        for prefix in ("xs", "xsd", "schema", ""):
            with self.subTest(prefix=prefix):
                p = prefix + ":" if prefix else ""
                ns = "xmlns:" + prefix if prefix else "xmlns"
                raw = f"<{p}schema {ns}='http://www.w3.org/2001/XMLSchema'><{p}element name='WMS_Capabilities'/><{p}element name='Point'/><{p}element name='ExceptionReport'/><{p}attribute name='exceptionCode'/></{p}schema>"
                result = policy.signature_text(raw)
                for term in ("WMS_Capabilities", "WMS Capabilities", "Point", "ExceptionReport", "exception Code"):
                    self.assertIn(term, result)

    def test_empty_schema_fails_closed(self):
        with self.assertRaises(ValueError):
            policy.signature_text('<schema xmlns="http://www.w3.org/2001/XMLSchema"/>')
