"""Check release progression for apps whose packaged files changed.

    python market/packaging/check_app_versions.py --base HEAD~1 --head HEAD
    python market/packaging/check_app_versions.py --base HEAD --worktree

Compare Git file identities, including executable bits, without building packages
or downloading assets. External asset pins are part of the packaged manifest.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

if __package__:
    from . import build, publish_app
else:
    import build
    import publish_app


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args])


def _tree(repo, revision, *, worktree=False):
    files = defaultdict(dict)
    for record in _git(repo, "ls-tree", "-rz", revision, "--", "apps/").split(b"\0"):
        if not record:
            continue
        info, path = os.fsdecode(record).split("\t", 1)
        mode, kind, oid = info.split()
        parts = path.split("/", 2)
        if kind == "blob" and len(parts) == 3:
            files[parts[1]][parts[2]] = (mode, oid)
    if worktree:
        # Include staged, unstaged and untracked files, without changing the index.
        changed = _git(repo, "diff", "--no-renames", "--name-only", "-z", revision, "--", "apps/")
        added = _git(repo, "ls-files", "--others", "--exclude-standard", "-z", "--", "apps/")
        for raw in set((changed + added).split(b"\0")):
            path = os.fsdecode(raw)
            parts = path.split("/", 2)
            if len(parts) != 3:
                continue
            _, folder, relative = parts
            source = repo / path
            if source.is_symlink():
                files[folder][relative] = ("120000", os.readlink(source))
            elif source.is_file():
                mode = "100755" if source.stat().st_mode & 0o111 else "100644"
                files[folder][relative] = (mode, _git(repo, "hash-object", "--", path).decode().strip())
            else:
                files[folder].pop(relative, None)
    return files


def _included(path, exclude):
    parts = path.split("/")
    for i, name in enumerate(parts[:-1]):
        if build._skip_dir(name, "/".join(parts[:i + 1]), exclude):
            return False
    return not build._skip_file(parts[-1], path, exclude)


def _apps(repo, revision, *, worktree=False):
    apps = {}
    tree = _tree(repo, revision, worktree=worktree)
    for folder, files in tree.items():
        if "manifest.json" not in files:
            continue
        path = f"apps/{folder}/manifest.json"
        if files["manifest.json"][0] == "120000":
            raise ValueError(f"{path} must be a regular file")
        data = ((repo / path).read_bytes() if worktree
                else _git(repo, "cat-file", "blob", files["manifest.json"][1]))
        manifest = json.loads(data)
        app_id = manifest.get("id") if isinstance(manifest, dict) else None
        if not isinstance(app_id, str) or not app_id or app_id in apps:
            raise ValueError(f"{path}: missing or duplicate app id {app_id!r}")
        exclude = (manifest.get("package") or {}).get("exclude") or ()
        # A change of the shared app changes this package too.
        everything = {**tree.get(build.shared_app(manifest), {}), **files}
        payload = {name: record for name, record in everything.items() if _included(name, exclude)}
        apps[app_id] = (manifest, payload)
    return apps


def _version_core(version):
    if isinstance(version, str) and build.manifest_contract._SEMVER_RE.fullmatch(version):
        return publish_app._semver_core(version)
    return None


def check_versions(repo: Path, base: str, head: str | None = "HEAD") -> list[str]:
    """Return one diagnostic per changed app. A null head compares the worktree."""
    previous = _apps(repo, base)
    current = _apps(repo, base if head is None else head, worktree=head is None)
    errors = []
    for app_id in sorted(previous.keys() & current.keys()):
        before, old_files = previous[app_id]
        after, new_files = current[app_id]
        if old_files == new_files:
            continue
        old_v, new_v = before.get("version"), after.get("version")
        old_core, new_core = _version_core(old_v), _version_core(new_v)
        old_seq = before.get("release", {}).get("sequence")
        new_seq = after.get("release", {}).get("sequence")
        issues = []
        if not old_core or not new_core or new_core <= old_core:
            issues.append(f"version {old_v} -> {new_v}")
        if type(old_seq) is not int or type(new_seq) is not int or new_seq <= old_seq:
            issues.append(f"release.sequence {old_seq} -> {new_seq}")
        if issues:
            errors.append(f"{app_id}: package changed. Increase {', '.join(issues)}.")
    return errors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", required=True, help="Previous commit or PR base")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--head", default="HEAD", help="New commit (default HEAD)")
    target.add_argument("--worktree", action="store_true", help="Compare local files including untracked sources")
    args = parser.parse_args(argv)
    try:
        repo = Path(os.fsdecode(_git(".", "rev-parse", "--show-toplevel").rstrip(b"\n")))
        errors = check_versions(repo, args.base, None if args.worktree else args.head)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(f"Cannot check app versions: {exc}", file=sys.stderr)
        return 1
    for message in errors:
        print(message, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
