"""Exercise real Git trees without commits, remotes or package downloads."""
import json
import shutil
import subprocess

import pytest

from market.packaging.check_app_versions import check_versions, main


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()


def tree(repo):
    git(repo, "add", "-A")
    return git(repo, "write-tree")


def manifest(folder, version="1.9.9", sequence=3, app_id="cvsprout-capture"):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "manifest.json").write_text(json.dumps({
        "id": app_id, "version": version, "release": {"sequence": sequence},
        "package": {"exclude": ["tests", "README.md", "dev/scripts", "images/*.svg"]},
    }))


@pytest.fixture
def sample(tmp_path):
    git(tmp_path, "init", "--quiet")
    folder = tmp_path / "apps/cvsprout-link"
    manifest(folder)
    (folder / "app.py").write_text("# original\n")
    return tmp_path, folder, tree(tmp_path)


@pytest.mark.parametrize("version,sequence,expected", [
    ("1.10.0", 4, []),
    ("2.0.0", 4, []),
    ("1.9.9", 3, ["version", "release.sequence"]),
    ("1.9.9-rc1", 4, ["version"]),
    ("1.9.9+build2", 4, ["version"]),
    ("1.9.8", 4, ["version"]),
    ("2.0", 4, ["version"]),
    ("2.0.0invalid", 4, ["version"]),
    ("1.10.0", 3, ["release.sequence"]),
    ("1.10.0", 2, ["release.sequence"]),
    ("1.10.0", "4", ["release.sequence"]),
])
def test_both_version_core_and_sequence_must_advance(sample, version, sequence, expected):
    repo, app, base = sample
    (app / "app.py").write_text("# changed\n")
    manifest(app, version, sequence)
    errors = check_versions(repo, base, tree(repo))
    if expected:
        assert len(errors) == 1 and errors[0].startswith("cvsprout-capture:")
        assert [key for key in ["version", "release.sequence"] if key in errors[0]] == expected
    else:
        assert errors == []


def test_manifest_only_change_is_packaged_and_reported_by_cli(sample, monkeypatch, capsys):
    repo, app, base = sample
    path = app / "manifest.json"
    data = json.loads(path.read_text())
    data["resources"] = {"limits": {"memory_mb": 384}}
    path.write_text(json.dumps(data))
    monkeypatch.chdir(repo)
    assert main(["--base", base, "--head", tree(repo)]) == 1
    assert "cvsprout-capture" in capsys.readouterr().err
    manifest(app, "1.10.0", 4)
    assert main(["--base", base, "--worktree"]) == 0


def test_builder_exclusions_and_unrelated_files_do_not_require_bumps(sample):
    repo, app, base = sample
    for name in ("README.md", "tests/test_app.py", "dev/scripts/tool",
                 "images/icon.svg", "nested/build/out", ".cache/file", "x.log", "run.pid"):
        path = app / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("development")
    (repo / "apps/test_helpers.py").write_text("# shared tests")
    (repo / "README.md").write_text("documentation")
    assert check_versions(repo, base, tree(repo)) == []
    (app / "images/icon.png").write_bytes(b"shipped")
    assert check_versions(repo, base, tree(repo))


def test_rename_matches_by_id_and_compares_package_relative_paths(sample):
    repo, app, base = sample
    renamed = app.rename(repo / "apps/new-source")
    assert check_versions(repo, base, tree(repo)) == []
    (renamed / "app.py").rename(renamed / "main.py")
    assert check_versions(repo, base, tree(repo))[0].startswith("cvsprout-capture:")


def test_app_add_delete_and_duplicate_ids(sample):
    repo, app, base = sample
    other = repo / "apps/other"
    manifest(other)
    with pytest.raises(ValueError, match="duplicate"):
        check_versions(repo, base, tree(repo))
    manifest(other, app_id="other")
    shutil.rmtree(app)
    assert check_versions(repo, base, tree(repo)) == []


def test_multi_app_comparison_reports_only_apps_still_missing_bumps(sample):
    repo, app, _ = sample
    other = repo / "apps/second-app"
    manifest(other, app_id="other")
    base = tree(repo)
    for folder in (app, other):
        (folder / "app.py").write_text("# changed\n")
    assert len(check_versions(repo, base, tree(repo))) == 2
    manifest(other, "1.10.0", 4, app_id="other")
    errors = check_versions(repo, base, tree(repo))
    assert len(errors) == 1 and errors[0].startswith("cvsprout-capture:")


def test_worktree_includes_untracked_staged_and_deleted_payloads_without_staging(sample):
    repo, app, base = sample
    extra = app / "new file.py"
    extra.write_text("content")
    assert check_versions(repo, base, None)
    assert git(repo, "write-tree") == base
    git(repo, "add", "--", extra)
    assert check_versions(repo, base, None)
    extra.unlink()
    assert check_versions(repo, base, None) == []
    (app / "app.py").unlink()
    assert check_versions(repo, base, None)
    assert check_versions(repo, base, tree(repo))


def test_executable_bit_changes_are_packaged(sample):
    repo, app, base = sample
    git(repo, "update-index", "--chmod=+x", "apps/cvsprout-link/app.py")
    assert check_versions(repo, base, git(repo, "write-tree"))


def test_a_change_of_the_shared_app_needs_a_bump_of_both(sample):
    repo, app, _ = sample
    other = repo / "apps/second-app"
    manifest(other, app_id="other")
    value = json.loads((other / "manifest.json").read_text())
    value["x-shares-app"] = app.name
    (other / "manifest.json").write_text(json.dumps(value))
    base = tree(repo)
    (app / "app.py").write_text("# changed\n")
    errors = check_versions(repo, base, tree(repo))
    assert sorted(e.split(":")[0] for e in errors) == ["cvsprout-capture", "other"]
