"""Resolve a trusted evaluation and download its immutable artifact by ID."""
import datetime
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tarfile
import zipfile

REPO = "mrmap-community/mrmap-agent"
WORKFLOW = ".github/workflows/grounded-docs-eval.yml"
FILES = {"index.tar.gz", "image.txt", "mrmap-commit.txt", "dependencies.sha256", "exact-cases.tsv"}
IMAGE = re.compile(r"ghcr\.io/arabold/docs-mcp-server@sha256:[0-9a-f]{64}")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def api(path, *options):
    return json.loads(subprocess.check_output(["gh", "api", *options, f"repos/{REPO}{path}"]))


def provenance(run, run_id, workflow_id):
    require(str(run["id"]) == run_id and run["repository"]["full_name"] == REPO
            and run["head_repository"]["full_name"] == REPO and run["head_branch"] == "main"
            and run["workflow_id"] == workflow_id and run["path"] == WORKFLOW
            and run["event"] in ("schedule", "workflow_dispatch")
            and run["status"] == "completed" and run["conclusion"] == "success",
            "Untrusted evaluation run")


def artifact(run_id, prefix="grounded-index"):
    require(re.fullmatch(r"[1-9][0-9]*", run_id), "Invalid run ID")
    require(api("")["default_branch"] == "main", "Default branch changed")
    workflow = api("/actions/workflows/grounded-docs-eval.yml")
    require(workflow["path"] == WORKFLOW, "Unexpected workflow path")
    run = api(f"/actions/runs/{run_id}")
    provenance(run, run_id, workflow["id"])
    pages = api(f"/actions/runs/{run_id}/artifacts?per_page=100", "--paginate", "--slurp")
    found = [a for p in pages for a in p["artifacts"] if a["name"] == f"{prefix}-{run_id}"]
    if not found:
        return None
    require(len(found) == 1, "Ambiguous artifact")
    item = found[0]
    expires = datetime.datetime.fromisoformat(item["expires_at"].replace("Z", "+00:00"))
    require(not item["expired"] and expires > datetime.datetime.now(datetime.timezone.utc)
            and item["workflow_run"]["id"] == int(run_id)
            and item["workflow_run"]["head_sha"] == run["head_sha"]
            and re.fullmatch(r"sha256:[0-9a-f]{64}", item["digest"]), "Invalid or expired artifact")
    return item


def download(item, directory, files):
    archive = directory / "candidate.zip"
    with archive.open("wb") as target:
        subprocess.run(["gh", "api", f"repos/{REPO}/actions/artifacts/{int(item['id'])}/zip"],
                       stdout=target, check=True)
    require("sha256:" + digest(archive) == item["digest"], "Artifact digest mismatch")
    with zipfile.ZipFile(archive) as source:
        require(sorted(source.namelist()) == sorted(files), "Unexpected artifact members")
        for name in files:
            with source.open(name) as src, (directory / name).open("wb") as dest:
                shutil.copyfileobj(src, dest)
    archive.unlink()


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate(directory):
    expected = {f"{digest(directory / name)}  {name}" for name in FILES}
    require(sorted(expected) == sorted((directory / "SHA256SUMS").read_text().splitlines()),
            "Invalid checksum manifest")
    image = (directory / "image.txt").read_text().strip()
    require(IMAGE.fullmatch(image), "Unexpected image digest")
    with tarfile.open(directory / "index.tar.gz") as archive:
        for member in archive:
            path = Path(member.name)
            require(not path.is_absolute() and ".." not in path.parts
                    and (member.isfile() or member.isdir()), "Unsafe index archive")
    return image


def matches_snapshot(directory, snapshot):
    validate(directory)
    return (directory / "dependencies.sha256").read_bytes() == snapshot.read_bytes()


if __name__ == "__main__":
    run_id = sys.argv[1]
    item = artifact(run_id)
    if len(sys.argv) == 3:
        if not item:
            sys.exit(1)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            download(item, directory, FILES | {"SHA256SUMS"})
            sys.exit(0 if matches_snapshot(directory, Path(sys.argv[2])) else 1)
    if not item:
        pointer = artifact(run_id, "grounded-reuse")
        require(pointer, "No validated candidate or reuse record")
        with tempfile.TemporaryDirectory() as tmp:
            download(pointer, Path(tmp), {"run-id"})
            run_id = (Path(tmp) / "run-id").read_text().strip()
        require(artifact(run_id), "Reused candidate unavailable")
    print(run_id)
