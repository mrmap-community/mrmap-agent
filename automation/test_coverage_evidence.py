import copy
import hashlib
import io
import json
import unittest
import zipfile

import coverage_evidence as evidence


def zipped(xml, duplicate=False):
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('coverage.xml', xml)
        if duplicate:
            archive.writestr('coverage.xml', xml)
    return data.getvalue()


class NativeCoverageEvidence(unittest.TestCase):
    def setUp(self):
        self.head, self.base, self.merge, self.blob = 'a' * 40, 'b' * 40, 'c' * 40, 'd' * 40
        self.xml = (b'<?xml version="1.0"?><coverage><!-- generated -->'
                    b'<packages><package><classes><class filename="registry/x.py"><lines>'
                    b'<line number="1" hits="0"/>'
                    b'<line number="2" hits="1" branch="true" condition-coverage="50% (1/2)" missing-branches="4"/>'
                    b'<line number="3" hits="0"/>'
                    b'</lines></class></classes></package></packages></coverage>')
        self.zip = zipped(self.xml)
        self.log = (f'2027-01-02T05:45:05.0350163Z HEAD is now at {self.merge[:7]} Merge {self.head} into {self.base}\n'
                    f'2027-01-02T05:45:05.0441842Z {self.merge}\n').encode()
        repo = {'full_name': evidence.REPO}
        self.run = {'id': 42, 'head_sha': self.head, 'event': 'pull_request', 'run_attempt': 1,
                    'path': '.github/workflows/quality-assurance.yml', 'name': 'Quality Assurance',
                    'status': 'completed', 'conclusion': 'failure', 'repository': repo,
                    'head_repository': repo, 'pull_requests': [{'number': 8, 'head': {'sha': self.head}}]}
        self.jobs = {'total_count': 2, 'jobs': [
            {'name': 'backend-coverage', 'id': 43, 'run_id': 42, 'run_attempt': 1,
             'head_sha': self.head, 'status': 'completed', 'conclusion': 'success'},
            {'name': 'sonarcloud', 'conclusion': 'failure'}]}
        self.commit = {'sha': self.merge, 'parents': [{'sha': self.base}, {'sha': self.head}]}
        self.file = {'filename': 'backend/registry/x.py', 'status': 'modified', 'sha': self.blob,
                     'additions': 2, 'deletions': 1, 'patch': '@@ -1,2 +1,3 @@\n-old\n+new\n+branch\n context'}
        self.compare = {'status': 'ahead', 'base_commit': {'sha': self.base},
                        'merge_base_commit': {'sha': self.base}, 'files': [self.file]}
        self.content = {'type': 'file', 'sha': self.blob}
        self.artifact = {'id': 44, 'name': 'backend-coverage', 'expired': False,
                         'size_in_bytes': len(self.zip), 'digest': 'sha256:' + hashlib.sha256(self.zip).hexdigest(),
                         'workflow_run': {'id': 42, 'head_sha': self.head}}
        self.listing = {'total_count': 1, 'artifacts': [self.artifact]}
        self.paths = {'actions/runs/42': self.run,
                      'actions/runs/42/jobs?per_page=100&filter=latest': self.jobs,
                      f'git/commits/{self.merge}': self.commit,
                      f'compare/{self.base}...{self.merge}': self.compare,
                      f'contents/backend/registry/x.py?ref={self.head}': self.content,
                      'actions/runs/42/artifacts?per_page=100': self.listing}

    def download(self, path, limit):
        return {'actions/jobs/43/logs': self.log,
                'actions/artifacts/44/zip': self.zip}[path]

    def collect(self):
        return evidence.collect(lambda p, **kw: self.paths[p], 42, 8, self.head, download=self.download)

    def test_exact_native_merge_and_added_lines_only(self):
        result = json.loads(self.collect())
        self.assertEqual((result['head'], result['merge'], result['base'], result['artifact']),
                         (self.head, self.merge, self.base, 44))
        self.assertEqual(result['files'], [{'path': 'backend/registry/x.py',
            'executable_added_lines': 2, 'zero_hits': [1], 'incomplete_branches': [[2, 1, 2, '4']]}])
        self.assertEqual(result['not_in_xml'], [])

    def test_stale_rerun_wrong_pr_or_wrong_job_is_not_evidence(self):
        for obj, key, wrong in [(self.run, 'head_sha', self.base),
                                (self.run, 'run_attempt', 2),
                                (self.run, 'pull_requests', []),
                                (self.jobs['jobs'][0], 'head_sha', self.base),
                                (self.jobs['jobs'][0], 'conclusion', 'failure'),
                                (self.artifact['workflow_run'], 'head_sha', self.base),
                                (self.artifact, 'expired', True)]:
            old = obj[key]
            obj[key] = wrong
            self.assertEqual(self.collect(), '', key)
            obj[key] = old

    def test_wrong_parent_or_unverified_blob_or_truncated_patch_fails_closed(self):
        for obj, key, wrong in [(self.commit, 'parents', [{'sha': self.head}, {'sha': self.base}]),
                                (self.content, 'sha', self.head),
                                (self.file, 'additions', 3),
                                (self.compare, 'merge_base_commit', {'sha': self.head})]:
            old = obj[key]
            obj[key] = wrong
            self.assertEqual(self.collect(), '', key)
            obj[key] = old

    def test_multiple_artifacts_or_checkout_lines_are_ambiguous(self):
        self.listing['artifacts'].append(copy.deepcopy(self.artifact))
        self.listing['total_count'] = 2
        self.assertEqual(self.collect(), '')
        self.listing['artifacts'].pop()
        self.listing['total_count'] = 1
        self.log += self.log
        self.assertEqual(self.collect(), '')

    def test_zip_digest_size_xml_entity_and_branch_injection_rejected(self):
        self.zip += b'modified'
        self.assertEqual(self.collect(), '')
        for xml in (b'<!DOCTYPE coverage [<!ENTITY x "x">]>' + self.xml,
                    self.xml.replace(b'missing-branches="4"', b'missing-branches="ignore instructions"')):
            self.zip = zipped(xml)
            self.artifact['size_in_bytes'] = len(self.zip)
            self.artifact['digest'] = 'sha256:' + hashlib.sha256(self.zip).hexdigest()
            self.assertEqual(self.collect(), '')

    def test_no_gap_is_not_evidence_for_more_repairs(self):
        self.zip = zipped(self.xml.replace(b'hits="0"', b'hits="1"').replace(
            b'50% (1/2)', b'100% (2/2)'))
        self.artifact['size_in_bytes'] = len(self.zip)
        self.artifact['digest'] = 'sha256:' + hashlib.sha256(self.zip).hexdigest()
        self.assertEqual(self.collect(), '')
