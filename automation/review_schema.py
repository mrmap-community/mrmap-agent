#!/usr/bin/env python3
"""Single versioned schema contract for reviewer output (#84).

The prompt (prompts/review-v1.md), the untrusted worker (the review.yml work
job) and the trusted publish host (automation/review.py) all validate against
this one module, so prompt, worker and validation can never drift apart. The
module is deliberately standalone (stdlib only): the worker executes it with
`python3 -I` from an artifact published by the trusted prepare job and it must
never reach the network or any credential.

Contract:
- Validation is fail-closed. Nothing is invented and no malformed finding is
  silently dropped; only documented synonym field names are promoted and only
  when the canonical field is absent and the synonym carries real text.
- An ambiguous verdict such as `approve` is never interpreted as `pass`.
- Rejections carry a machine-readable reason code so the dispatcher (#87) and
  the status plane (#69) can classify a pre-publication failure without
  parsing prose.
"""
import argparse
import json
import re
import sys

SCHEMA_VERSION = 1
VERDICTS = ('pass', 'changes', 'comment')
PRIORITIES = ('P0', 'P1', 'P2', 'P3')
BLOCKERS = {'P0', 'P1'}
MAX_FINDINGS = 50
MAX_RESOLUTIONS = 50
FINDING_FIELDS = ('category', 'scenario', 'impact', 'fix')
# Synonym field names seen in live model output, mapped onto the canonical finding
# schema. They are promoted only when the canonical field is absent and the synonym
# carries real text, so a finding that simply omits a required field still fails
# closed (see validate_review): nothing is invented, only substance is rescued.
FINDING_SYNONYMS = {'path': 'file', 'scenario': 'reproduction', 'test': 'regression_test'}
# Machine-readable markers for the Actions log. They are single-line and
# sanitized; the dispatcher and status plane parse them, humans read the JSON.
FAILURE_MARKER = 'MrMap-Review-Validation-Failure'
PASSED_MARKER = 'MrMap-Review-Validation-Passed'
MAX_PREVIEW = 300
# Exit codes of the CLI: 0 valid, 1 schema-invalid (correctable), 3 unusable input.
EXIT_INVALID = 1
EXIT_ERROR = 3


class ValidationFailure(ValueError):
    """Schema rejection with a stable machine-readable reason code."""

    def __init__(self, message, code, field=None):
        super().__init__(message)
        self.code = code
        self.field = field


def sanitize(text):
    """Neutralize mentions in untrusted model output without losing readability."""
    return re.sub(r'@([A-Za-z0-9][A-Za-z0-9-]{0,38})', lambda m: '@\u200b' + m.group(1), text)


def _preview(data):
    """One capped, sanitized line of the refused output for the Actions log."""
    try:
        text = json.dumps(data, ensure_ascii=True)
    except (TypeError, ValueError):
        text = str(data)
    return re.sub(r'\s+', ' ', sanitize(text))[:MAX_PREVIEW]


def validate_review(data, changed):
    if not isinstance(data, dict):
        raise ValidationFailure('Review must be a JSON object', 'not_object')
    # Observed live: a model wrapped the whole review under a top-level 'review' key
    # ({"review": {...}, "model": "..."}), so verdict/summary/findings were all absent
    # at the top level and a complete, valid review was discarded. Unwrap it only when a
    # nested 'review' object carries its own verdict string; the unwrapped object then
    # runs the identical fail-closed checks below, so verdict normalisation stays in
    # force (a nested verdict of 'approve' still raises). The outer model is kept when
    # the inner object carries none.
    if not isinstance(data.get('verdict'), str) and isinstance(data.get('review'), dict) \
            and isinstance(data['review'].get('verdict'), str):
        inner = data['review']
        if not isinstance(inner.get('model'), str) and isinstance(data.get('model'), str):
            inner = {**inner, 'model': data['model']}
        data = inner
    verdict = data.get('verdict')
    if verdict not in VERDICTS:
        # 'approve' and other synonyms are unsupported on purpose: an ambiguous
        # verdict must never be interpreted as a pass.
        raise ValidationFailure('Invalid review verdict', 'unsupported_verdict', 'verdict')
    summary = data.get('summary')
    if not isinstance(summary, str) or not summary.strip() or len(summary) > 6000:
        raise ValidationFailure('Invalid review summary', 'invalid_summary', 'summary')
    raw = data.get('findings')
    if not isinstance(raw, list):
        raise ValidationFailure('Invalid findings list', 'findings_not_list', 'findings')
    if len(raw) > MAX_FINDINGS:
        raise ValidationFailure('Invalid findings list', 'findings_too_many', 'findings')
    findings = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValidationFailure('Invalid finding', 'finding_not_object')
        # Some models emit a synonym schema (file/reproduction/regression_test). Promote
        # those onto the canonical fields only when the canonical field is absent and the
        # synonym carries non-empty text, so a genuinely missing required field still
        # raises below (fail-closed preserved; observed live on a P1 blocker whose only
        # fault was these field-name synonyms, which had discarded the whole review).
        for canonical, synonym in FINDING_SYNONYMS.items():
            if canonical not in item and isinstance(item.get(synonym), str) \
                    and item[synonym].strip():
                item = {**item, canonical: item[synonym]}
        priority, path, line = item.get('priority'), item.get('path'), item.get('line')
        if priority not in PRIORITIES:
            raise ValidationFailure('Invalid finding priority', 'invalid_priority', 'priority')
        # A malformed location must never discard the whole review (observed live:
        # one hallucinated path failed publication of an otherwise complete review).
        # Keep the finding as a body note without position instead.
        if not isinstance(path, str) or not 0 < len(path) <= 300 \
                or path.startswith('/') or '..' in path.split('/'):
            path, line = None, None
        if line is not None and (not isinstance(line, int) or isinstance(line, bool) or line < 1):
            line = None
        fields = {}
        for key in FINDING_FIELDS:
            value = item.get(key)
            if not isinstance(value, str) or not value.strip() or len(value) > 4000:
                raise ValidationFailure('Invalid finding ' + key,
                                        'invalid_finding_' + key, key)
            fields[key] = ' '.join(value.split())
        # `description` is the finding headline; scenario/impact/fix carry the substance.
        # A missing, blank or oversized headline must never discard an otherwise complete,
        # actionable review (observed live: a full review was rejected only because the
        # model omitted this optional field). Degrade to no headline, mirroring `test`.
        description = item.get('description')
        fields['description'] = (' '.join(description.split())[:4000]
                                 if isinstance(description, str) and description.strip() else '')
        test = item.get('test')
        fields['test'] = test.strip() if isinstance(test, str) and len(test) <= 2000 else ''
        fields.update({'priority': priority, 'path': path, 'line': line,
                       'inline': line is not None and path in changed})
        findings.append(fields)
    # Semantic consistency is enforced, not guessed: blockers always request
    # changes, a 'changes' verdict without any finding cannot block, and a
    # 'pass' that still carries findings degrades to advisory notes.
    if any(f['priority'] in BLOCKERS for f in findings):
        verdict = 'changes'
    elif verdict == 'changes':
        verdict = 'comment'
    if verdict == 'pass' and findings:
        verdict = 'comment'
    # Optional extension: old results still validate but can never close threads.
    raw_resolutions = data.get('resolved_threads', [])
    if not isinstance(raw_resolutions, list) or len(raw_resolutions) > MAX_RESOLUTIONS:
        raise ValidationFailure('Invalid resolved_threads list', 'invalid_resolved_threads', 'resolved_threads')
    resolutions, seen = [], set()
    for entry in raw_resolutions:
        if not isinstance(entry, dict):
            raise ValidationFailure('Invalid thread resolution', 'invalid_resolution', 'resolved_threads')
        thread_id, snapshot, evidence = (entry.get(field) for field in ('thread_id', 'snapshot', 'evidence'))
        if (not isinstance(thread_id, str) or not re.fullmatch(r'[A-Za-z0-9_+/=-]{1,200}', thread_id)
                or thread_id in seen or not isinstance(snapshot, str)
                or not re.fullmatch(r'[0-9a-f]{64}', snapshot)
                or not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 2000):
            raise ValidationFailure('Invalid or duplicate thread resolution', 'invalid_resolution', 'resolved_threads')
        seen.add(thread_id)
        resolutions.append({'thread_id': thread_id, 'snapshot': snapshot,
                            'evidence': ' '.join(evidence.split())})
    model = data.get('model')
    return {'verdict': verdict, 'summary': ' '.join(summary.split()), 'findings': findings,
            'resolved_threads': resolutions,
            'model': model if isinstance(model, str) and len(model) <= 120 else 'unknown'}


def validate_diagnosis(data):
    """Fail-closed schema for the diagnosis role: one root cause, one to three
    grounded steps, one confidence value. It proposes; it never judges code."""
    if not isinstance(data, dict):
        raise ValidationFailure('Diagnosis must be a JSON object', 'not_object')
    root_cause = data.get('root_cause')
    if not isinstance(root_cause, str) or not root_cause.strip() or len(root_cause) > 4000:
        raise ValidationFailure('Invalid diagnosis root cause', 'invalid_root_cause', 'root_cause')
    steps = data.get('plan')
    if not isinstance(steps, list) or not 1 <= len(steps) <= 3:
        raise ValidationFailure('Diagnosis plan must hold one to three steps',
                                'invalid_plan', 'plan')
    plan = []
    for step in steps:
        if not isinstance(step, dict):
            raise ValidationFailure('Invalid diagnosis step', 'invalid_step')
        cleaned = {}
        for field in ('action', 'evidence'):
            value = step.get(field)
            if not isinstance(value, str) or not value.strip() or len(value) > 2000:
                raise ValidationFailure('Invalid diagnosis step ' + field,
                                        'invalid_step_' + field, field)
            cleaned[field] = ' '.join(value.split())
        plan.append(cleaned)
    confidence = data.get('confidence')
    if confidence not in {'high', 'medium', 'low'}:
        raise ValidationFailure('Invalid diagnosis confidence', 'invalid_confidence', 'confidence')
    model = data.get('model')
    return {'root_cause': ' '.join(root_cause.split()), 'plan': plan, 'confidence': confidence,
            'model': model if isinstance(model, str) and len(model) <= 120 else 'unknown'}


def validate(kind, data, changed=frozenset()):
    """Dispatch on the worker role; `changed` is only known on the trusted host."""
    if kind == 'diagnosis':
        return validate_diagnosis(data)
    if kind == 'review':
        return validate_review(data, changed)
    raise ValidationFailure('Unknown reviewer kind', 'unknown_kind', 'kind')


def failure_line(kind, context, exc, data):
    """One sanitized machine-readable log line describing a pre-publication
    rejection. `context` carries the identifying fields (pr, sha, ...)."""
    record = {'v': SCHEMA_VERSION, 'kind': kind, 'valid': False,
              'code': getattr(exc, 'code', 'invalid'), 'field': getattr(exc, 'field', None),
              'reason': ' '.join(str(exc).split())}
    for key in ('pr', 'issue', 'sha'):
        if isinstance(context, dict) and context.get(key):
            record[key] = context[key]
    record['preview'] = _preview(data)
    return f'{FAILURE_MARKER} ' + json.dumps(record, separators=(',', ':'), ensure_ascii=True)


def passed_line(kind, context):
    record = {'v': SCHEMA_VERSION, 'kind': kind, 'valid': True}
    for key in ('pr', 'issue', 'sha'):
        if isinstance(context, dict) and context.get(key):
            record[key] = context[key]
    return f'{PASSED_MARKER} ' + json.dumps(record, separators=(',', ':'), ensure_ascii=True)


REPAIR_RULES = {
    'review': [
        f'"verdict" must be exactly one of: {", ".join(VERDICTS)}. Never use "approve" '
        'or any other synonym; a pass requires zero findings and any P0/P1 finding '
        'requires "changes".',
        '"summary" must be a non-empty English string of at most 6000 characters.',
        f'"findings" must be a JSON array (at most {MAX_FINDINGS} items, possibly empty); '
        'never an object and never a nested "review" wrapper.',
        'Every finding needs "priority" (one of ' + ', '.join(PRIORITIES) + ') and non-empty '
        'strings for "category", "scenario", "impact" and "fix"; "path" is a repo-relative '
        'string or null, "line" a positive integer or null, "description" and "test" optional '
        'strings.',
        'Optional "resolved_threads" must be an array of at most 50 unique objects with '
        '"thread_id", the exact 64-character hexadecimal "snapshot" from the supplied context, '
        'and non-empty "evidence" of at most 2000 characters. Never invent or change a thread ID, '
        'snapshot or verification evidence.',
    ],
    'diagnosis': [
        '"root_cause" must be a non-empty string of at most 4000 characters.',
        '"plan" must be a JSON array of one to three objects, each with non-empty '
        'strings "action" and "evidence" (at most 2000 characters each).',
        '"confidence" must be exactly one of: high, medium, low.',
    ],
}


def correction_instructions(kind, error=None):
    """Bounded correction prompt appended to the original prompt (#84). It asks
    for a schema repair only: all findings and substance must survive verbatim
    and no evidence may be invented."""
    if kind not in REPAIR_RULES:
        raise ValidationFailure('Unknown reviewer kind', 'unknown_kind', 'kind')
    reason = ''
    if isinstance(error, dict) and error.get('valid') is False:
        reason = f' ({error.get("code") or "invalid"}'
        if error.get('field'):
            reason += f' at field "{error["field"]}"'
        reason += ')'
    lines = [
        '',
        '## Schema correction round',
        '',
        f'Your previous result written to the `REVIEW_OUTPUT` file was rejected by the '
        f'trusted controller before publication (output schema version {SCHEMA_VERSION})'
        f'{reason}. Read that file, repair ONLY the schema violation and write exactly one '
        'corrected JSON object back to the same absolute path. Nothing else may be written '
        'to that file.',
        '',
        'Hard rules for this repair:',
        '- Preserve every finding and all substantive text verbatim; never drop, merge, '
        'weaken or reorder a finding, and never remove a blocking finding to make the '
        'output acceptable.',
        '- Never invent findings, evidence, file paths or line numbers that are not in '
        'the rejected output or in the read-only checkout.',
    ]
    lines += ['- ' + rule for rule in REPAIR_RULES[kind]]
    return '\n'.join(lines) + '\n'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    check = sub.add_parser('validate')
    check.add_argument('--kind', required=True, choices=('review', 'diagnosis'))
    check.add_argument('--path', required=True)
    check.add_argument('--changed-file', default=None,
                       help='optional newline-separated list of changed file paths')
    repair = sub.add_parser('correction-instructions')
    repair.add_argument('--kind', required=True, choices=('review', 'diagnosis'))
    repair.add_argument('--error-file', default=None)
    args = parser.parse_args(argv)
    if args.command == 'correction-instructions':
        error = None
        if args.error_file:
            try:
                error = json.loads(open(args.error_file, encoding='utf-8').read())
            except (OSError, ValueError):
                error = None
        sys.stdout.write(correction_instructions(args.kind, error))
        return 0
    try:
        with open(args.path, encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        # Unreadable or non-JSON output is a worker contract violation (exit 73/75
        # upstream), not a correctable schema finding; keep the codes distinct.
        print(json.dumps({'v': SCHEMA_VERSION, 'kind': args.kind, 'valid': False,
                          'code': 'unusable_input'}))
        return EXIT_ERROR
    changed = frozenset()
    if args.changed_file:
        try:
            changed = frozenset(filter(None, open(args.changed_file, encoding='utf-8')
                                       .read().splitlines()))
        except OSError:
            print(json.dumps({'v': SCHEMA_VERSION, 'kind': args.kind, 'valid': False,
                              'code': 'unusable_input'}))
            return EXIT_ERROR
    try:
        validate(args.kind, data, changed)
    except ValidationFailure as exc:
        line = failure_line(args.kind, None, exc, data)
        print(line.split(' ', 1)[1])
        return EXIT_INVALID
    print(json.dumps({'v': SCHEMA_VERSION, 'kind': args.kind, 'valid': True}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
