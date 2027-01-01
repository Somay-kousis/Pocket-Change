"""What somebody gets who installs this, and what is checked before anybody does.

`pip install .` left most of the code behind. Three top-level folders were named by
hand, so agent.nodes and the rest were missing, and so was eval, which GET /facts
imports. Every test here runs from the checkout, where nothing is ever missing, so
nothing noticed.
"""

from __future__ import annotations

import ast
import re
import shutil
import socket
import subprocess
import sys
import time
import tomllib
import zipfile
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())
PROJECT = PYPROJECT["project"]
SHIPPED = ("pocketchange", "agent", "merchant", "eval")
MODULES = sorted(path for top in SHIPPED for path in (ROOT / top).rglob("*.py"))

# Where the name on PyPI is not the name in the code.
IMPORTED_AS = {"biscuit-python": "biscuit_auth", "pynacl": "nacl"}
# Starlette brings it and says which versions it works with. A second range here
# could only disagree with that one.
COMES_ALONG = {"anyio"}
# Not part of the gateway. Each is started by a command of its own, and needs the extra
# that is named here.
BY_ITSELF = {"mcp_server.py": "mcp"}


def names(requirements: list[str]) -> set[str]:
    return {re.split(r"[<>=!~\[; ]", r)[0] for r in requirements}


def imported(statements) -> set[str]:
    """First part of every absolute import among these."""
    statements = list(statements)
    found = {alias.name for s in statements if isinstance(s, ast.Import) for alias in s.names}
    found |= {s.module for s in statements if isinstance(s, ast.ImportFrom) and not s.level}
    return {name.partition(".")[0] for name in found}


def outside(found: set[str]) -> set[str]:
    return found - sys.stdlib_module_names - set(SHIPPED) - COMES_ALONG


# --- what has to be there ------------------------------------------------------


def test_nothing_the_gateway_needs_to_start_is_called_optional():
    """Biscuit was an extra, and every token is made with it."""
    always = {IMPORTED_AS.get(name, name) for name in names(PROJECT["dependencies"])}
    for path in (ROOT / "pocketchange").rglob("*.py"):
        extra = BY_ITSELF.get(path.name)
        also = names(PROJECT["optional-dependencies"][extra]) if extra else set()
        assert outside(imported(ast.parse(path.read_text()).body)) <= always | also, path.name


def test_nothing_is_installed_that_nobody_imports():
    """pyjwt was, and eight holes in it were published within a month."""
    used = {name for path in MODULES for name in imported(ast.walk(ast.parse(path.read_text())))}
    declared = {IMPORTED_AS.get(name, name) for name in names(PROJECT["dependencies"])}
    assert declared <= used


def test_every_dependency_says_what_it_was_tried_with():
    loose = [r for group in (PROJECT["dependencies"], *PROJECT["optional-dependencies"].values())
             for r in group if not re.search(r"[>=]=\d", r)]
    assert not loose, "any version at all would be accepted"
    assert "biscuit-python==0.4.0" in PROJECT["dependencies"], "0.5 is another interface"


def test_every_folder_with_code_in_it_is_one_the_wheel_takes():
    """packages.find wants an __init__.py, and a name it was told to look for."""
    assert PYPROJECT["tool"]["setuptools"]["packages"]["find"]["include"] == [
        f"{top}*" for top in SHIPPED]
    bare = {str(path.parent.relative_to(ROOT)) for path in MODULES
            if not (path.parent / "__init__.py").exists()}
    assert not bare, "these would be left out"
    ours = {path.parent.name for path in ROOT.glob("*/*.py")}
    reached = {name for path in MODULES for name in imported(ast.walk(ast.parse(path.read_text())))}
    assert reached & ours <= set(SHIPPED)


@pytest.mark.parametrize("page", ["README.md", "CONTRIBUTING.md", "docs/operations.md"])
def test_every_extra_a_page_asks_for_exists(page):
    asked = re.findall(r'\.\[([\w,]+)\]', (ROOT / page).read_text())
    assert {name for group in asked for name in group.split(",")} <= set(
        PROJECT["optional-dependencies"])


# --- the wheel itself ----------------------------------------------------------
#
# These fetch packages, so they are left out of an ordinary run, which is
# offline. CI asks for them by name: pytest -m online.


@pytest.fixture(scope="module")
def elsewhere(tmp_path_factory) -> Path:
    """A folder with an installed wheel in it, and this checkout nowhere in sight."""
    place = tmp_path_factory.mktemp("elsewhere")
    source = shutil.copytree(ROOT, place / "source", ignore=shutil.ignore_patterns(
        ".*", "node_modules", "build", "dist", "*.egg-info", "__pycache__"))
    subprocess.run([sys.executable, "-m", "venv", place / "env"], check=True)
    pip = [place / "env" / "bin" / "python", "-m", "pip", "--quiet"]
    subprocess.run([*pip, "wheel", "--no-deps", "-w", place, source], check=True)
    shutil.rmtree(source)
    subprocess.run([*pip, "install", next(place.glob("*.whl"))], check=True)
    return place


@pytest.mark.online
def test_the_wheel_holds_every_module_and_nothing_else(elsewhere):
    with zipfile.ZipFile(next(elsewhere.glob("*.whl"))) as wheel:
        held = {name for name in wheel.namelist() if ".dist-info/" not in name}
    assert held == {path.relative_to(ROOT).as_posix() for path in MODULES}


@pytest.mark.online
def test_an_installed_gateway_starts_and_answers(elsewhere):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = str(probe.getsockname()[1])
    # -I: nothing is taken from this checkout by way of a folder or a variable.
    gateway = subprocess.Popen(
        [elsewhere / "env" / "bin" / "python", "-I", "-m", "uvicorn", "pocketchange.gateway:app",
         "--port", port], cwd=elsewhere, env={"POCKETCHANGE_EPHEMERAL_KEYS": "1"},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        facts = _answer(f"http://127.0.0.1:{port}/facts", gateway)
    finally:
        gateway.kill()
    assert facts["rail"] == "fake"
    assert facts["sok"]["total"], "read from eval, which was not there"


@pytest.mark.online
def test_the_command_is_installed_and_runs(elsewhere):
    done = subprocess.run([elsewhere / "env" / "bin" / "pocketchange", "vectors"], cwd=elsewhere,
                          env={}, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def _answer(url: str, server: subprocess.Popen) -> dict:
    """Ask until something is listening, or until it is clear that nothing will be."""
    for _ in range(120):
        try:
            return httpx.get(url, timeout=10).json()
        except httpx.ConnectError:
            if server.poll() is not None:
                break
            time.sleep(0.25)
    server.kill()
    raise AssertionError(server.communicate()[0][-2_000:])


# --- what was locked -----------------------------------------------------------


def test_the_image_installs_what_the_lock_file_says():
    """requirements.txt is written from uv.lock. Changing one and not the other
    would test one set of packages and deploy another."""
    locked = {p["name"]: p["version"]
              for p in tomllib.loads((ROOT / "uv.lock").read_text())["package"]}
    wanted = re.findall(r"^([\w.-]+)==([^\s;\\]+)(.*?)(?=^\S|\Z)",
                        (ROOT / "requirements.txt").read_text(), re.M | re.S)
    assert len(wanted) > 20
    assert [name for name, version, _ in wanted if locked[name] != version] == []
    assert [name for name, _, rest in wanted if "--hash=sha256:" not in rest] == []
    for needed in (*PROJECT["dependencies"], *PROJECT["optional-dependencies"]["gcp"],
                   *PROJECT["optional-dependencies"]["agent"]):
        assert names([needed]) <= {name for name, *_ in wanted}


# --- what runs on every change -------------------------------------------------


WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))


def test_the_checks_are_there():
    assert [path.name for path in WORKFLOWS] == [
        "audit.yml", "ci.yml", "release.yml", "weekly.yml"]


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_a_workflow_is_trusted_with_as_little_as_possible(path):
    """A workflow runs other people's code next to a token for this repository."""
    text = path.read_text()
    assert re.search(r"^permissions: \{\}$", text, re.M), "nothing unless a job asks for it"
    assert re.search(r"^concurrency:$", text, re.M)
    assert text.count("timeout-minutes:") == text.count("runs-on:") > 0
    assert "secrets." not in text and "pull_request_target" not in text
    for action, rest in re.findall(r"uses: (\S+)(.*)", text):
        # A tag can be moved to other code after we looked at it. 76 tags of one
        # popular action were, in one day.
        assert action.startswith("./") or (
            re.search(r"@[0-9a-f]{40}$", action) and re.match(r" # v\d", rest)), action


def test_nothing_is_released_that_was_not_checked():
    jobs = re.split(r"^  (\w+):$", (ROOT / ".github/workflows/release.yml").read_text(), flags=re.M)
    job = dict(zip(jobs[1::2], jobs[2::2], strict=True))
    assert "uses: ./.github/workflows/ci.yml" in job["checks"]
    assert re.search(r"^    needs: checks$", job["build"], re.M)
    assert re.search(r"^    needs: build$", job["publish"], re.M)


def test_the_python_versions_that_are_promised_are_the_ones_that_are_tested():
    tested = re.search(r"python: \[(.+)\]", (ROOT / ".github/workflows/ci.yml").read_text())
    versions = re.findall(r"\d\.\d+", tested.group(1))
    assert PROJECT["requires-python"] == f">={versions[0]},<3.{int(versions[-1][2:]) + 1}"
    assert [c for c in PROJECT["classifiers"] if "Python :: 3." in c] == [
        f"Programming Language :: Python :: {v}" for v in versions]
