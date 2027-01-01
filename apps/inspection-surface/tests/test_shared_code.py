"""Surface Inspection runs the code of Assembly Inspection. The package is put together here the
way `market/packaging/build.py` does it, and the tests of the shared code run on the result."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).parents[1]
REPO_DIR = APP_DIR.parents[1]
sys.path.insert(0, str(REPO_DIR / "market" / "packaging"))
try:
    from build import package_members
finally:
    sys.path.pop(0)

MANIFEST = json.loads((APP_DIR / "manifest.json").read_text(encoding="utf-8"))
OWN_FILES = {"README.md", "icon.png", "manifest.json", "placeholder.rknn", "tests/test_shared_code.py"}


@pytest.fixture(scope="module")
def package(tmp_path_factory):
    """The files of the package, in a copy of the repository as far as the tests need it."""
    repo = tmp_path_factory.mktemp("repo")
    for name in ("kit", "market", "sdk"):
        (repo / name).symlink_to(REPO_DIR / name)
    app = repo / "apps" / APP_DIR.name
    for name, source in package_members(str(APP_DIR), MANIFEST).items():
        (app / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, app / name)
    return app


def test_folder_holds_only_what_differs():
    found = {str(p.relative_to(APP_DIR)) for p in APP_DIR.rglob("*")
             if p.is_file() and "__pycache__" not in p.parts and "wheels" not in p.parts}
    assert found == OWN_FILES


def test_package_has_no_model(package):
    """The placeholder is only there because the firmware asks for a bundled .rknn."""
    assert "x-bundled-model" not in MANIFEST and not (package / "models").exists()
    assert [p.name for p in package.rglob("*.rknn")] == ["placeholder.rknn"]
    assert [a["file"] for a in MANIFEST["artifacts"]] == ["placeholder.rknn"]
    assert (package / "placeholder.rknn").stat().st_size < 64 * 1024        # not a model


def test_settings_differ_only_where_the_apps_do():
    base = json.loads((REPO_DIR / "apps" / MANIFEST["x-shares-app"] / "manifest.json")
                      .read_text(encoding="utf-8"))

    def keys(manifest):
        return [i["key"] for g in manifest["config_schema"]["groups"] for i in g["items"]]

    assert [k for k in keys(base) if k not in ("model_path", "assembly_file")] == keys(MANIFEST)
    for key in ("compatibility", "python", "health", "instances", "permissions", "resources",
                "x-workflow-ui", "entry", "type"):
        assert MANIFEST[key] == base[key], key


def test_status_ports_differ():
    """The App Center reads each app through its own port, also while both run."""
    def port(app):
        manifest = json.loads((REPO_DIR / "apps" / app / "manifest.json").read_text())
        return next(i["default"] for g in manifest["config_schema"]["groups"]
                    for i in g["items"] if i["key"] == "port")

    assert port(APP_DIR.name) != port(MANIFEST["x-shares-app"])


def test_shared_tests_pass_for_this_app(package):
    repo = package.parents[1]
    env = {**os.environ, "PYTHONPATH": f"{repo}{os.pathsep}{repo / 'market'}",
           "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests",
         "--ignore", "tests/test_shared_code.py"],
        cwd=package, env=env, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stdout[-4000:]
