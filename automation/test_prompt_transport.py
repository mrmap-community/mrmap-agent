import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import agent
import yaml

spec = importlib.util.spec_from_file_location('transport', Path(__file__).resolve().parents[1] / 'docker/runner/prompt_transport.py')
transport = importlib.util.module_from_spec(spec)
spec.loader.exec_module(transport)


class PromptTransport(unittest.TestCase):
    def test_workflow_decodes_json_digest_at_both_consumers(self):
        workflow = Path(__file__).resolve().parents[1] / '.github/workflows/task.yml'
        jobs = yaml.safe_load(workflow.read_text())['jobs']
        for name in ('work', 'repair'):
            with self.subTest(job=name):
                digests = [step['env']['PROMPT_DIGEST'] for step in jobs[name]['steps']
                           if 'PROMPT_DIGEST' in step.get('env', {})]
                self.assertEqual(digests, ['${{ fromJSON(needs.prepare.outputs.prompt_digest) }}'])

    def test_roundtrip_and_tamper_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key, cert = root / 'key.pem', root / 'cert.pem'
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:3072', '-nodes', '-days', '1',
                            '-subj', '/CN=prompt-test', '-keyout', str(key), '-out', str(cert)],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            secret = 'private prompt ' + os.urandom(16).hex()
            envelope, plain = root / 'prompt.cms', root / 'prompt.txt'
            digest = transport.encrypt(secret, envelope, cert.read_text())
            self.assertNotIn(secret.encode(), envelope.read_bytes())
            output = root / 'github-output'
            with patch.dict(os.environ, {'GITHUB_OUTPUT': str(output)}):
                agent.output('prompt_digest', digest)
            name, encoded_digest = output.read_text().strip().split('=', 1)
            self.assertEqual(name, 'prompt_digest')
            self.assertNotEqual(encoded_digest, digest)
            with self.assertRaises(ValueError):
                transport.decrypt(envelope, plain, encoded_digest, key)
            transport.decrypt(envelope, plain, json.loads(encoded_digest), key)
            self.assertEqual(plain.read_text(), secret)
            self.assertEqual(plain.stat().st_mode & 0o777, 0o600)
            envelope.write_bytes(envelope.read_bytes() + b'altered')
            with self.assertRaises(ValueError):
                transport.decrypt(envelope, plain, digest, key)
