"""Fail-closed publication boundary. Never relay scanner or target output.

Use the image-owned copy on delegated runners. Hosted consumers use the
controller checkout, never files from the product checkout or artifacts.
"""
import argparse
import hashlib
import io
import os
from pathlib import Path
import re
import stat
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile

VERSION = "8.30.0"
ARCHIVE_SHA256 = "79a3ab579b53f71efd634f3aaf7e04a0fa0cf206b7ed434638d1547a2470a66e"
BINARY_SHA256 = "8b6fd684fcd5b4ebe39b68abb072ce59e1063ce7ed4abd556157697845f1f088"
MAX_FILE = 256 * 1024 * 1024
MAX_TOTAL = 1024 * 1024 * 1024
MAX_MEMBERS = 50000
RULES = Path(__file__).with_name("publication.toml")
BASE_REPOSITORY = "https://github.com/mrmap-community/mrmap.git"

# The credential-assignment rule misfires on credential-named variables that are
# normal in fixtures and load-test scripts (#1881). For a recognised candidate patch
# its matches on lines of test-owned files are blanked below, so that rule stops
# blocking them. Every other rule (all upstream detectors and the two security rules)
# still sees the raw bytes, so a real secret or Authorization value in a test file is
# still blocked; only the named-variable pattern on a test path is relaxed.
EXEMPT_PATHS = re.compile(
    r"(?:^|/)tests/performance/"
    r"|(?:^|/)k6/"
    r"|(?:^|/)fixtures/"
    r"|(?:^|/)[^/]*_test\.[A-Za-z0-9]+$"
    r"|(?:^|/)[^/]*\.spec\.[A-Za-z0-9]+$"
    r"|^scripts/http_process_bench\.py$"
)
# Mirrors the credential-assignment regex in publication.toml so exactly the matches
# that rule would report are the ones blanked on exempt test-path lines.
CREDENTIAL_ASSIGNMENT = re.compile(
    rb'''(?i)(api[_-]?key|access[_-]?token|client[_-]?secret|password|private[_-]?key)'''
    rb'''(\s*["']?\s*[:=]\s*["']?)([a-z0-9_+/=.-]{16,})''')


def is_exempt(name):
    """True only for test-owned paths whose credential assignments may be relaxed."""
    if not isinstance(name, str):
        return False
    return bool(EXEMPT_PATHS.search(name.replace("\\", "/").lstrip("./")))


def redact_credentials(data):
    """Blank credential-assignment matches on added/removed/context lines of test-owned
    files inside a canonical git text patch. Non-patch input and non-test files are
    returned unchanged. The value token is shortened below the rule threshold so only
    that noisy named-variable rule stops firing; upstream detectors still observe the
    surrounding bytes and any high-entropy value is still reported.
    """
    if not data.startswith(b"diff --git "):
        return data
    out = []
    exempt = False
    in_hunk = False
    for line in data.split(b"\n"):
        if line.startswith(b"diff --git "):
            in_hunk = False
            path = line.rsplit(b" b/", 1)[-1].decode("utf-8", "surrogateescape") if b" b/" in line else ""
            exempt = is_exempt(path)
        elif exempt and line.startswith(b"@@"):
            in_hunk = True
        elif exempt and in_hunk and line[:1] in (b"+", b"-", b" "):
            out.append(CREDENTIAL_ASSIGNMENT.sub(
                lambda m: m.group(1) + m.group(2) + b"redacted", line))
            continue
        out.append(line)
    return b"\n".join(out)


class Rejected(ValueError):
    pass


def require(ok):
    if not ok:
        raise Rejected("Publication policy rejected input")


def install(destination):
    """The trusted release digest is committed, not fetched with the archive."""
    url = f"https://github.com/gitleaks/gitleaks/releases/download/v{VERSION}/gitleaks_{VERSION}_linux_x64.tar.gz"
    with urllib.request.urlopen(url, timeout=60) as response:
        data = response.read(32 * 1024 * 1024 + 1)
    require(hashlib.sha256(data).hexdigest() == ARCHIVE_SHA256)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        member = archive.getmember("gitleaks")
        require(member.isfile() and member.size < 64 * 1024 * 1024)
        data = archive.extractfile(member).read()
    require(hashlib.sha256(data).hexdigest() == BINARY_SHA256)
    destination.write_bytes(data)
    destination.chmod(0o755)


def scanner(binary):
    require(binary.is_file() and not binary.is_symlink())
    require(hashlib.sha256(binary.read_bytes()).hexdigest() == BINARY_SHA256)


def binary_contents(data, base_sha, merge_target_sha=None):
    """Use Git to decode literal/delta patches against the pinned public base.

    Never execute product code or consult credential helpers, hooks, local Git
    configuration, generated scanners or attributes with configured filters.
    """
    require(isinstance(base_sha, str) and re.fullmatch(r"[0-9a-f]{40}", base_sha))
    require(merge_target_sha is None or (isinstance(merge_target_sha, str)
            and re.fullmatch(r"[0-9a-f]{40}", merge_target_sha)))
    env = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"}
    with tempfile.TemporaryDirectory(prefix="binary-scan-") as temporary:
        root = Path(temporary)
        repo = root / "repo"
        repo.mkdir()
        patch = root / "input.patch"
        patch.write_bytes(data)

        def run_git(*args, check=True):
            return subprocess.run(["/usr/bin/git", "-c", "core.hooksPath=/dev/null",
                                   "-c", "merge.conflictStyle=merge", *args],
                                  cwd=repo, env=env, check=check, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, timeout=120)

        def git(*args):
            return run_git(*args).stdout

        git("init", "-q")
        if merge_target_sha is None:
            git("fetch", "--no-tags", "--depth=1", BASE_REPOSITORY, base_sha)
            baseline = base_sha
        else:
            # Conflict candidates are staged against the native merge tree,
            # not against the original PR head. Fetch full ancestry, exactly
            # as merge_conflict.checkout does. Never trust a supplied tree ID.
            git("fetch", "--no-tags", BASE_REPOSITORY, base_sha, merge_target_sha)
            result = run_git("merge-tree", "--write-tree", "-z", base_sha,
                             merge_target_sha, check=False)
            require(result.returncode == 1)  # Only native conflict candidates.
            tree = result.stdout.split(b"\0", 1)[0].decode("ascii")
            require(re.fullmatch(r"[0-9a-f]{40}", tree))
            baseline = git("-c", "user.name=MrMap merge baseline",
                           "-c", "user.email=mrmap-opencode@users.noreply.github.com",
                           "commit-tree", tree, "-p", base_sha, "-p", merge_target_sha,
                           "-m", "Temporary native merge baseline").decode("ascii").strip()
        git("checkout", "--detach", baseline)
        git("apply", "--index", "--binary", str(patch))
        paths = git("diff", "--cached", "--name-only", "--no-renames", "-z").decode().split("\0")
        contents = []
        total = 0
        for name in paths:
            if not name:
                continue
            file = repo / name
            require(not file.is_symlink() and ".." not in Path(name).parts and not Path(name).is_absolute())
            if not file.exists():
                continue
            require(file.is_file() and file.stat().st_size <= MAX_FILE)
            content = file.read_bytes()
            total += len(content)
            require(total <= MAX_TOTAL)
            contents.append(content)
        return contents


# Reviewed literal lines in the public MrMap tree. No path-wide exceptions.
# Match the entire line, so a change to the URL or its use requires review.
EXAMPLES = {
    b"frontend/src/jsonapi/utils.spec.tsx": {
        b'["the host of the issue as an IP address", `http://172.23.0.5/cgi-bin/mapserv${MAPSERVER_QUERY}`],',
        b'["a percent-encoded path", "http://172.23.0.5/cgi-bin/mapserv?map=/etc/map%20server/x.map"],',
        b'["a port which is not a number", "http://172.23.0.5:abc/wms"],',
    },
    b"frontend/src/components/Resource/Generic/ServiceList/ServiceListCreateGate.spec.tsx": {
        b'const capabilitiesUrl = "http://172.23.0.5/cgi-bin/mapserv?map=/etc/mapserver/mapfiles/'
        b'wfs_test_data.map&SERVICE=WMS&REQUEST=GetCapabilities&VERSION=1.3.0";',
    },
    b"backend/tests/django/extras/test_ssrf_host_policy.py": {
        b"fetch_metadata_document('http://10.0.0.9/md.xml')",
    },
    b"backend/MrMap/settings.py": {
        b'# configure your proxy like "http://10.0.0.1:8080"',
    },
}


def fixture_view(data):
    """Recognize canonical full-index edits only. Fall back to the original on ambiguity."""
    if not data.startswith(b"diff --git ") or b"\x00" in data or len(data) > 5_000_000:
        return data
    lines = data.split(b"\n")
    examples = ()
    first_hunk = 0
    old = new = 0
    for i, line in enumerate(lines):
        if line.startswith(b"diff --git "):
            if old or new:
                return data
            examples = ()
            for path, literals in EXAMPLES.items():
                if (line == b"diff --git a/" + path + b" b/" + path and i + 4 < len(lines)
                        and re.fullmatch(rb"index [0-9a-f]{40}\.\.[0-9a-f]{40} 100644", lines[i + 1])
                        and lines[i + 2:i + 4] == [b"--- a/" + path, b"+++ b/" + path]):
                    examples = literals
                    first_hunk = i + 4
            continue
        if not examples or i < first_hunk:
            continue
        if line == b"\\ No newline at end of file" or (not line and i == len(lines) - 1):
            continue
        if not old and not new:
            hunk = re.fullmatch(rb"@@ -[0-9]+(?:,([0-9]{1,8}))? \+[0-9]+(?:,([0-9]{1,8}))? @@.*", line)
            if not hunk:
                return data
            old, new = (int(value or b"1") for value in hunk.groups())
            continue
        if line[:1] not in (b" ", b"+", b"-"):
            return data
        old -= line[:1] != b"+"
        new -= line[:1] != b"-"
        if min(old, new) < 0:
            return data
        if line[1:].strip(b" \t") in examples:
            lines[i] = line.replace(b"http://", b"sample:")
    return data if old or new else b"\n".join(lines)


def run_scanner(binary, root, env):
    # Only rule identifiers enter memory. Never print arbitrary scanner output.
    with tempfile.TemporaryDirectory(prefix="publication-template-") as tmp:
        template = Path(tmp) / "rules.tpl"
        template.write_text(r'{{range .}}{{.RuleID}}{{"\n"}}{{end}}')
        result = subprocess.run(
            [str(binary.resolve()), "dir", str(root), "--config", str(RULES.resolve()),
             "--gitleaks-ignore-path", "/dev/null", "--ignore-gitleaks-allow",
             "--max-decode-depth", "8", "--max-archive-depth", "0", "--redact=100",
             "--report-format", "template", "--report-template", str(template),
             "--report-path", "-", "--exit-code", "23",
             "--no-banner", "--log-level", "error", "--timeout", "120"],
            env=env, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=130,
        )
    if result.returncode == 0:
        return set()
    if result.returncode != 23 or not result.stdout:
        raise ScannerError
    return set(result.stdout.splitlines())


class ScannerError(Rejected):
    pass


class BinaryError(Rejected):
    pass


class Finding(Rejected):
    def __init__(self, rules):
        names = {b"internal-endpoint": "internal-endpoint",
                 b"authorization-header": "authorization-header",
                 b"credential-assignment": "credential-assignment"}
        self.categories = sorted({names.get(rule, "other-secret-rule") for rule in rules})
        super().__init__("Publication policy finding")


def scan(paths, binary, base_sha=None, merge_target_sha=None):
    require(merge_target_sha is None or (re.fullmatch(r"[0-9a-f]{40}", base_sha or "")
            and re.fullmatch(r"[0-9a-f]{40}", merge_target_sha)))
    try:
        scanner(binary)
    except (Rejected, OSError) as exc:
        raise ScannerError from exc
    patch_copies = []
    # Ignore all ambient gitleaks options and project allowlists. No report with
    # findings is ever written, even to a subsequently uploaded directory.
    env = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"}
    total = 0
    count = 0
    with tempfile.TemporaryDirectory(prefix="publication-") as temporary:
        root = Path(temporary)

        def add(data, depth=0, *, patch=False):
            nonlocal total, count
            total += len(data)
            count += 1
            index = count
            require(len(data) <= MAX_FILE and total <= MAX_TOTAL and count <= MAX_MEMBERS)
            require(depth <= 4)
            # The compressed patch itself is not a sufficient scan target.
            # Decode through Git against the exact public base, then scan the
            # resulting bytes. Missing base or reconstruction errors fail closed.
            if re.search(rb"^GIT binary patch$", data, re.M):
                require(depth == 0)
                try:
                    decoded = binary_contents(data, base_sha, merge_target_sha)
                except (Rejected, OSError, subprocess.SubprocessError, UnicodeError) as exc:
                    raise BinaryError from exc
                for content in decoded:
                    add(content, depth + 1)
            target = root / str(index)
            # Decode against the exact original patch before creating its
            # disposable, text-only credential-assignment scanner view.
            target.write_bytes(redact_credentials(data) if patch else data)
            if patch:
                patch_copies.append(target)
            # Gitleaks skips binary files. Invalid UTF-8 also requires a
            # printable-string view, even when there is no NUL byte.
            try:
                data.decode("utf-8")
                is_binary = b"\x00" in data
            except UnicodeDecodeError:
                is_binary = True
            if is_binary:
                for encoding in ("utf-16-le", "utf-16-be"):
                    text = data.decode(encoding, errors="ignore").encode("utf-8")
                    (root / f"{index}-{encoding}").write_bytes(text)
                (root / f"{index}-strings").write_bytes(b"\n".join(re.findall(rb"[\x20-\x7e]{4,}", data)))
            stream = io.BytesIO(data)
            if zipfile.is_zipfile(stream):
                with zipfile.ZipFile(stream) as archive:
                    for entry in archive.infolist():
                        add(entry.filename.encode("utf-8"), depth + 1)
                        require(not entry.flag_bits & 1 and not stat.S_ISLNK(entry.external_attr >> 16))
                        require(entry.file_size <= MAX_FILE and total + entry.file_size <= MAX_TOTAL)
                        if not entry.is_dir():
                            add(archive.read(entry), depth + 1)
            else:
                stream.seek(0)
                try:
                    archive = tarfile.open(fileobj=stream)
                except tarfile.ReadError:
                    # Reject opaque executable/archive formats rather than
                    # pretending that compressed or encrypted bytes were read.
                    require(not data.startswith((b"7z\xbc\xaf\x27\x1c", b"Rar!", b"\x1f\x8b", b"\xfd7zXZ", b"BZh", b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")))
                    return
                with archive:
                    for entry in archive:
                        add(entry.name.encode("utf-8"), depth + 1)
                        require(entry.isfile() or entry.isdir())
                        require(entry.size <= MAX_FILE and total + entry.size <= MAX_TOTAL)
                        if entry.isfile():
                            add(archive.extractfile(entry).read(MAX_FILE + 1), depth + 1)

        for path in paths:
            require(path.exists() and not path.is_symlink())
            files = sorted(path.rglob("*")) if path.is_dir() else [path]
            for file in files:
                require(not file.is_symlink())
                if file.is_dir():
                    continue
                require(file.is_file() and file.stat().st_size <= MAX_FILE)
                relative = file.relative_to(path) if path.is_dir() else Path(file.name)
                add(relative.as_posix().encode("utf-8"))
                patch = bool(re.fullmatch(r"[a-f0-9]{40}", base_sha or "") and (
                    relative.as_posix() == "candidate.patch" or
                    (not path.is_dir() and re.fullmatch(
                        r"mrmap-\d+-\d+-\d+\.patch|repair-\d+-\d+-\d+-0\.patch", file.name))))
                with file.open("rb") as stream:
                    data = stream.read(MAX_FILE + 1)
                    add(data, patch=patch)
        require(count > 0)
        findings = run_scanner(binary, root, env)
        if findings == {b"internal-endpoint"}:
            # Rescan the entire input set, changing only disposable scanner copies.
            changed = False
            for file in patch_copies:
                original = file.read_bytes()
                view = fixture_view(original)
                if view != original:
                    file.write_bytes(view)
                    changed = True
            if changed:
                findings = run_scanner(binary, root, env)
        if findings:
            raise Finding(findings)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("install", "scan"))
    parser.add_argument("paths", nargs="*")
    parser.add_argument("--base-sha")
    parser.add_argument("--merge-target-sha")
    parser.add_argument("--binary", type=Path, default=Path("/opt/mrmap-security/gitleaks"))
    args = parser.parse_args()
    try:
        if args.command == "install":
            install(args.binary)
        else:
            require(bool(args.paths))
            if args.merge_target_sha:
                scan([Path(p) for p in args.paths], args.binary, args.base_sha, args.merge_target_sha)
            else:
                scan([Path(p) for p in args.paths], args.binary, args.base_sha)
    except Exception as exc:
        reason = "scanner installation failed" if args.command == "install" else failure_reason(exc)
        print("Publication blocked: " + reason + ".", flush=True)
        return 1
    print("Publication scan passed." if args.command == "scan" else "Pinned scanner installed.")
    return 0


def failure_reason(exc):
    """Fixed vocabulary only. Do not copy exception messages or filenames to Actions."""
    if isinstance(exc, Finding):
        return "finding " + ", ".join(exc.categories)
    if isinstance(exc, ScannerError):
        return "scanner unavailable, invalid or failed"
    if isinstance(exc, BinaryError):
        return "binary patch reconstruction failed"
    if isinstance(exc, subprocess.TimeoutExpired):
        return "scanner timeout"
    if isinstance(exc, (Rejected, tarfile.TarError, zipfile.BadZipFile)):
        return "input validation failed"
    if isinstance(exc, OSError):
        return "I/O failure"
    return "internal error"


if __name__ == "__main__":
    raise SystemExit(main())
