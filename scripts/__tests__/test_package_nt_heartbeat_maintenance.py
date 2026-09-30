import hashlib
import json
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
import package_nt_heartbeat_maintenance as package


REF = "a" * 40
ARTIFACTS = {path: (f"artifact:{path}\n".encode()) for path in package.FILES}


def fake_git(monkeypatch, *, dirty=b""):
    def run(*args, cwd=package.ROOT):
        if args[:2] == ("status", "--porcelain=v1"):
            return dirty
        if args[:2] == ("rev-parse", "--verify"):
            return (REF + "\n").encode()
        if args[:2] == ("merge-base", "--is-ancestor"):
            return b""
        if args[:2] == ("show", "--format="):
            return ARTIFACTS[args[-1].split(":", 1)[1]]
        raise AssertionError(args)
    monkeypatch.setattr(package, "_git", run)


def test_bundle_is_commit_pinned_and_manifest_hashes_all_fixed_files(tmp_path, monkeypatch):
    fake_git(monkeypatch)
    output = tmp_path / "ralph-nt-heartbeat-maintenance.zip"
    package.build(REF, output)
    with zipfile.ZipFile(output) as bundle:
        names = set(bundle.namelist())
        root = package.BUNDLE_ROOT + "/"
        assert names == {root + path for path in package.FILES} | {root + "manifest.json"}
        manifest = json.loads(bundle.read(root + "manifest.json"))
        assert manifest == {"ref": REF, "files": {path: hashlib.sha256(ARTIFACTS[path]).hexdigest() for path in package.FILES}}
        for path in package.FILES:
            assert bundle.read(root + path) == ARTIFACTS[path]


def test_dirty_worktree_is_rejected_before_output(tmp_path, monkeypatch):
    fake_git(monkeypatch, dirty=b" M scripts/secret.txt\n")
    output = tmp_path / "ralph-nt-heartbeat-maintenance.zip"
    with pytest.raises(package.PackageError, match="clean"):
        package.build(REF, output)
    assert not output.exists()


def test_malicious_ref_and_existing_output_are_rejected(tmp_path, monkeypatch):
    fake_git(monkeypatch)
    output = tmp_path / "ralph-nt-heartbeat-maintenance.zip"
    with pytest.raises(package.PackageError, match="40 lowercase"):
        package.build("HEAD;rm -rf /", output)
    output.write_bytes(b"existing")
    with pytest.raises(package.PackageError, match="overwrite"):
        package.build(REF, output)


def test_unmerged_commit_cannot_be_packaged(tmp_path, monkeypatch):
    fake_git(monkeypatch)
    original = package._git
    def git(*args, **kwargs):
        if args[:2] == ("merge-base", "--is-ancestor"):
            raise package.PackageError("not an ancestor")
        return original(*args, **kwargs)
    monkeypatch.setattr(package, "_git", git)
    output = tmp_path / "ralph-nt-heartbeat-maintenance.zip"
    with pytest.raises(package.PackageError, match="merged"):
        package.build(REF, output)
    assert not output.exists()
