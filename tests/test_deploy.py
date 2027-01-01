"""The image and the deploy script, checked without Docker, without Google and offline.

The script runs for real, against a pretend gcloud that refuses what the real one is
said to refuse (tests/support/gcloud). The Dockerfile is read, and the commands it ends
with are run from here, as if this were the image.
"""

from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from dotenv import dotenv_values

from pocketchange import running
from pocketchange.routes import runs, who
from pocketchange import access, gateway, keys, providers

ROOT = Path(__file__).resolve().parent.parent
PROJECT = "a-project"
RUN = f"pocket-change-run@{PROJECT}.iam.gserviceaccount.com"
BUILD = f"pocket-change-build@{PROJECT}.iam.gserviceaccount.com"
OPTIONAL = {name: f"value-of-{name.lower()}" for name in (
    "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "GEMINI_API_KEY", "TAVILY_API_KEY",
    "GROQ_API_KEY", "OPENROUTER_API_KEY", "CEREBRAS_API_KEY", "SAMBANOVA_API_KEY",
    "POCKETCHANGE_NOTIFY_URL")}
# Every setting there is, as the operations page lists them.
TABLE = re.findall(r"^\| `(POCKETCHANGE_[A-Z_]+)` \|",
                   (ROOT / "docs" / "operations.md").read_text(), re.M)
MADE = {"POCKETCHANGE_ROOT_KEY": "pc-root-key", "POCKETCHANGE_AUDIT_KEY": "pc-audit-key",
        "POCKETCHANGE_OPERATOR_TOKEN": "pc-operator-token"}


@dataclass
class Cloud:
    """A folder to deploy from, and everything the pretend cloud was told."""

    work: Path
    env: dict[str, str]
    state: Path = field(init=False)

    def __post_init__(self) -> None:
        self.state = self.work / "cloud"
        self.state.mkdir()

    def deploy(self, dotenv: dict[str, str] | None = None, line: str = "", **environment: str):
        """`line` goes into .env as it is, and is the second one if there is nothing else."""
        lines = {"GOOGLE_CLOUD_PROJECT": PROJECT, **(dotenv or {})}
        (self.work / ".env").write_text(
            "".join(f'{k}="{v}"\n' for k, v in lines.items()) + line)
        (self.state / "calls").write_text("")
        return subprocess.run(
            ["bash", "deploy/cloudrun.sh"], cwd=self.work, env={**self.env, **environment},
            capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)

    @property
    def calls(self) -> list[str]:
        return (self.state / "calls").read_text().splitlines()

    @property
    def grants(self) -> set[tuple[str, str, str]]:
        rows = (self.state / "grants").read_text().splitlines()
        return {(who, role, what) for who, role, what in map(str.split, rows)}

    @property
    def secrets(self) -> dict[str, str]:
        return {p.name.removeprefix("secret."): p.read_text()
                for p in self.state.glob("secret.*")}

    def flag(self, name: str) -> str:
        """What the service was deployed with."""
        deployed, = [c for c in self.calls if c.startswith("run deploy ")]
        found = re.search(rf"--{name}=(\S*)", deployed)
        assert found, f"--{name} is not there"
        return found.group(1)

    @property
    def settings(self) -> dict[str, str]:
        return dict(pair.split("=", 1) for pair in
                    self.flag("set-env-vars").removeprefix("^;^").split(";"))

    @property
    def mounted(self) -> dict[str, str]:
        """Variable -> the name of its secret."""
        return {pair.split("=")[0]: pair.split("=")[1].split(":")[0]
                for pair in self.flag("set-secrets").split(",")}


def a_cloud(work: Path) -> Cloud:
    bin_ = work / "bin"
    bin_.mkdir()
    shutil.copy(ROOT / "tests" / "support" / "gcloud", bin_ / "gcloud")
    for name, does in (("curl", 'echo "curl $*" >> "$CLOUD/calls"\n'
                                'cat >/dev/null; echo \'"billingEnabled": true\''),
                       ("sleep", ":")):
        (bin_ / name).write_text(f"#!/usr/bin/env bash\n{does}\n")
        (bin_ / name).chmod(0o755)
    shutil.copytree(ROOT / "deploy", work / "deploy")
    return Cloud(work, {"PATH": f"{bin_}:{os.environ['PATH']}", "HOME": str(work),
                        "CLOUD": str(work / "cloud")})


@pytest.fixture
def cloud(tmp_path) -> Cloud:
    return a_cloud(tmp_path)


@pytest.fixture(scope="module")
def deployed(tmp_path_factory) -> Cloud:
    """An ordinary deploy with every key, to look at and not to change."""
    cloud = a_cloud(tmp_path_factory.mktemp("deployed"))
    done = cloud.deploy(OPTIONAL)
    assert done.returncode == 0, done.stderr
    return cloud


# --- it deploys, with what there is --------------------------------------------


def test_it_asks_for_every_key_it_was_given(deployed):
    assert set(deployed.mounted) == {*MADE, *OPTIONAL}


@pytest.mark.parametrize("given", [{}, {"RAZORPAY_KEY_ID": "rzp_test_x"}], ids=["none", "one"])
def test_a_missing_optional_key_does_not_stop_it(cloud, given):
    """It asked Cloud Run for five secrets it had just skipped, after the build."""
    done = cloud.deploy(given)
    assert done.returncode == 0, done.stderr
    assert set(cloud.mounted) == {*MADE, *given}


def test_a_key_taken_out_of_dotenv_is_taken_from_the_service_too(cloud):
    cloud.deploy({"GROQ_API_KEY": "was-there"})
    cloud.deploy()
    assert "GROQ_API_KEY" not in cloud.mounted
    assert cloud.secrets["pc-groq-api-key"] == "was-there", "it is not ours to delete"


@pytest.mark.parametrize("given, key", [
    ({"GOOGLE_API_KEY": "from-cloud"}, "from-cloud"),
    ({"GOOGLE_API_KEY": "from-cloud", "GEMINI_API_KEY": "from-studio"}, "from-studio")])
def test_the_key_for_gemini_may_have_either_of_its_names(cloud, given, key):
    """config.py takes both, and the second one only if the first is not there."""
    cloud.deploy(given)
    assert cloud.secrets[cloud.mounted["GEMINI_API_KEY"]] == key


def test_a_secret_gets_a_new_version_only_when_it_changed(cloud):
    for value in ("one", "one", "two"):
        cloud.deploy({"TAVILY_API_KEY": value})
    assert (cloud.state / "versions.pc-tavily-api-key").read_text() == "x\nx\n"
    assert cloud.secrets["pc-tavily-api-key"] == "two"
    assert "TAVILY_API_KEY=pc-tavily-api-key:2" in cloud.flag("set-secrets"), (
        "by number: an instance that restarts has to come back with what it had")


# --- one gateway ---------------------------------------------------------------


def test_it_runs_one_gateway_with_room_beside_the_live_views(deployed):
    assert deployed.flag("max-instances") == deployed.flag("min-instances") == "1"
    assert int(deployed.flag("concurrency")) >= runs.MAX_STREAMS + gateway.THREADS
    assert deployed.settings["POCKETCHANGE_STORE"] == "firestore", (
        "the image keeps its books in a file, and here a file goes with the instance")


def test_the_old_gateway_is_gone_before_the_new_one_has_the_books(cloud):
    """A gateway that started while another was still writing has an old idea of where
    the audit ends. Everything it tries to write after that is refused."""
    first = cloud.deploy()
    assert first.returncode == 0 and "--no-traffic" not in " ".join(cloud.calls)

    assert cloud.deploy().returncode == 0
    steps = [" ".join(c.split()[:4]) for c in cloud.calls if c.startswith("run ")]
    assert steps[1:6] == [
        "run deploy pocket-change --no-traffic", "run services update pocket-change",
        "run services update-traffic pocket-change", "run revisions delete pocket-change-1",
        "run services update pocket-change"]
    assert [c.split("--scaling=")[1].split()[0] for c in cloud.calls if "--scaling=" in c] == [
        "0", "auto"]
    assert (cloud.state / "serving").read_text() == "pocket-change-2\n"


def test_a_hand_over_that_fails_says_how_to_get_the_service_back(cloud):
    cloud.deploy()
    done = cloud.deploy(REFUSE="run revisions delete")
    assert done.returncode != 0
    assert "--scaling=auto" in done.stderr


def test_a_new_one_that_does_not_start_may_have_written_to_the_books(cloud):
    """It starts for a trial while the old one works, and the old one can write nothing
    after that. Only starting it again helps, and nobody would guess."""
    assert "--scaling" not in cloud.deploy(REFUSE="run deploy").stderr, "there is no old one"
    cloud.deploy()
    done = cloud.deploy(REFUSE="run deploy")
    assert done.returncode != 0
    assert done.stderr.index("--scaling=0") < done.stderr.index("--scaling=auto")


def test_not_being_able_to_ask_is_not_the_same_as_nothing_there(cloud):
    """An expired login was read as "this is the first". The new one got its traffic at
    once, and the old one was never stopped."""
    cloud.deploy()
    done = cloud.deploy(REFUSE="status.traffic")
    assert done.returncode != 0 and "PERMISSION_DENIED" in done.stderr
    assert not any(c.startswith("run deploy") for c in cloud.calls)


def test_the_gateway_goes_on_working_after_it_has_answered(deployed):
    """A run goes on in the background. Without this it stops half way."""
    assert "--no-cpu-throttling" in next(c for c in deployed.calls if c.startswith("run deploy"))


def test_what_it_makes_is_hard_to_delete_and_to_open(deployed):
    made = {" ".join(c.split()[:3]): c.split() for c in deployed.calls if " create " in c}
    assert "--delete-protection" in made["firestore databases create"], "the money is counted there"
    assert "--public-access-prevention" in made["storage buckets create"]


# --- its keys ------------------------------------------------------------------


def test_the_keys_are_made_once_and_kept(cloud):
    cloud.deploy()
    made = {name: cloud.secrets[name] for name in MADE.values()}
    assert len(set(made.values())) == 3
    assert all(re.fullmatch(r"[0-9a-f]{64}", value) for value in made.values())
    cloud.deploy()
    assert {name: cloud.secrets[name] for name in MADE.values()} == made


def test_a_gateway_takes_what_the_script_made(cloud, monkeypatch):
    cloud.deploy(PUBLIC_DEMO="1")
    assert "POCKETCHANGE_EPHEMERAL_KEYS" not in cloud.settings
    monkeypatch.delenv("POCKETCHANGE_EPHEMERAL_KEYS")
    given = {**cloud.settings, **{k: cloud.secrets[v] for k, v in cloud.mounted.items()}}
    for name, value in given.items():
        if name != "GOOGLE_CLOUD_PROJECT":
            monkeypatch.setenv(name, value)
    monkeypatch.setenv("POCKETCHANGE_STORE", "memory")
    state = running.State()
    assert state.keys.kept
    assert state.keys.key_id == keys.from_env().key_id, "the same key at the next start"
    assert running.demo_settings(given) == (cloud.secrets["pc-demo-token"], True)
    operator = cloud.secrets["pc-operator-token"]
    assert access.whose(operator, who.operators()) == access.SHARED_OPERATOR


def test_no_secret_is_on_a_command_line_or_in_the_output(cloud):
    """Anybody on the machine can read a command line while it runs."""
    done = cloud.deploy(OPTIONAL, PUBLIC_DEMO="1")
    seen = "\n".join([*cloud.calls, done.stdout, done.stderr])
    assert len(cloud.secrets) == len(OPTIONAL) + len(MADE) + 1
    for name, value in {**cloud.secrets, "the access token": "pretend-access-token"}.items():
        assert value not in seen, name


# --- who may do what -----------------------------------------------------------


def test_the_service_may_read_its_own_secrets_and_nobody_elses(deployed):
    assert deployed.flag("service-account") == RUN
    assert {(role, what) for who, role, what in deployed.grants if who == RUN} == {
        ("roles/datastore.user", "project"), ("roles/aiplatform.user", "project"),
        *(("roles/secretmanager.secretAccessor", f"secret.{name}")
          for name in deployed.mounted.values())}


def test_the_build_may_write_one_repository_and_read_one_bucket(deployed):
    assert {(role, what) for who, role, what in deployed.grants if who == BUILD} == {
        ("roles/logging.logWriter", "project"),
        ("roles/artifactregistry.writer", "repository.pocket-change"),
        ("roles/storage.objectViewer", f"bucket.{PROJECT}-pocket-change-build")}
    built, = [c for c in deployed.calls if c.startswith("builds submit")]
    assert f"--service-account=projects/{PROJECT}/serviceAccounts/{BUILD}" in built


def test_the_source_is_not_put_in_a_bucket_of_somebody_elses(cloud):
    """Names are shared by the whole world, and this one can be guessed."""
    (cloud.state / f"taken.{PROJECT}-pocket-change-build").touch()
    done = cloud.deploy()
    assert done.returncode != 0 and "not available" in done.stderr
    assert not any(c.startswith("builds submit") for c in cloud.calls)


def test_nobody_else_is_given_anything(deployed):
    """Everything in a project runs as the default compute account unless told not to."""
    assert {who for who, *_ in deployed.grants} == {RUN, BUILD}
    assert "compute@developer" not in "\n".join(deployed.calls)


@pytest.mark.parametrize("role", ["datastore.user", "logging.logWriter", "secretAccessor",
                                  "artifactregistry.writer", "storage.objectViewer"])
def test_a_grant_that_is_refused_stops_it_and_says_why(cloud, role):
    """The loop used to throw the answer away and carry on."""
    done = cloud.deploy(REFUSE=role)
    assert done.returncode != 0
    assert role in done.stderr and "PERMISSION_DENIED" in done.stderr
    assert not any(c.startswith("run deploy") for c in cloud.calls)


def test_an_account_that_is_still_new_is_waited_for(cloud):
    assert cloud.deploy(SLOW="3").returncode == 0


# --- what is on ----------------------------------------------------------------


def test_it_is_a_public_demo_only_when_that_is_asked_for(cloud, deployed):
    assert "POCKETCHANGE_PUBLIC_DEMO" not in deployed.settings
    assert "POCKETCHANGE_DEMO_TOKEN" not in deployed.mounted
    assert '_DEMO_TOKEN: ""' in (deployed.state / "build").read_text()

    cloud.deploy(PUBLIC_DEMO="1")
    assert cloud.settings["POCKETCHANGE_PUBLIC_DEMO"] == "1"
    token = cloud.secrets[cloud.mounted["POCKETCHANGE_DEMO_TOKEN"]]
    assert f'_DEMO_TOKEN: "{token}"' in (cloud.state / "build").read_text()


def test_the_judge_is_named_only_if_somebody_named_one(cloud, deployed):
    assert "POCKETCHANGE_VERTEX_JUDGE_MODEL" not in deployed.settings
    cloud.deploy(JUDGE_MODEL="a-model")
    assert cloud.settings["POCKETCHANGE_VERTEX_JUDGE_MODEL"] == "a-model"


# Where things are and where it is reached, what the script makes itself, and what only
# other programs read.
STAYS_BEHIND = {f"POCKETCHANGE_{name}" for name in (
    "STORE", "KEY_DIR", "HOSTS", "NO_DOTENV",
    "ROOT_KEY", "AUDIT_KEY", "EPHEMERAL_KEYS", "OPERATOR_TOKEN", "DEMO_TOKEN", "PUBLIC_DEMO",
    "URL", "TOKEN", "TOKEN_FILE", "TOKEN_KEY_FILE", "GATEWAY", "BUDGET_RUPEES")}


def test_what_was_decided_in_dotenv_holds_when_it_is_deployed(cloud):
    """A limit on a laptop that is gone on the internet, and nobody said so. A new setting
    has to be passed on, or be put on the list above by somebody who thought about it."""
    decided = {name: f"decided,{n}" for n, name in enumerate(TABLE) if name not in STAYS_BEHIND}
    cloud.deploy({**decided, **dict.fromkeys(STAYS_BEHIND, "left-behind")})
    kept = {name: cloud.secrets[secret] for name, secret in cloud.mounted.items()}
    assert decided and decided.items() <= {**cloud.settings, **kept}.items()
    assert "left-behind" not in "\n".join([*cloud.calls, *cloud.secrets.values()])


@pytest.mark.parametrize("line", [
    "{}=1", "{}=1  ", "{}=1\r", "{}='1'", '{}="1"  \n', "{}=0\n{}=1\n",
    "#{}=0\n\n  # ${{x}}\n{}=1"])
def test_a_plain_line_means_what_it_means_to_the_gateway(cloud, line):
    line = line.replace("{}", "POCKETCHANGE_REQUIRE_HOLDER").replace("{{", "{").replace("}}", "}")
    done = cloud.deploy(line=line)
    assert done.returncode == 0, done.stderr
    assert dotenv_values(cloud.work / ".env")["POCKETCHANGE_REQUIRE_HOLDER"] == "1"
    assert cloud.settings["POCKETCHANGE_REQUIRE_HOLDER"] == "1"


def test_what_is_inside_a_value_stays_there(cloud):
    """Quotes, spaces and a # in the middle of a password were taken out or cut at."""
    cloud.deploy(line="TAVILY_API_KEY=\"it's a #1 = key\"\nGROQ_API_KEY=a#b=\\c$d\n"
                      "CEREBRAS_API_KEY='\"both\"'\n")
    read = dotenv_values(cloud.work / ".env")
    assert read["TAVILY_API_KEY"] == "it's a #1 = key" and read["GROQ_API_KEY"] == r"a#b=\c$d"
    assert cloud.secrets["pc-tavily-api-key"] == read["TAVILY_API_KEY"]
    assert cloud.secrets["pc-groq-api-key"] == read["GROQ_API_KEY"]
    assert cloud.secrets["pc-cerebras-api-key"] == read["CEREBRAS_API_KEY"] == '"both"'


def test_a_copy_of_the_example_can_be_deployed(cloud):
    done = cloud.deploy(line=(ROOT / ".env.example").read_text(), PROJECT=PROJECT)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("line", [
    "{}=hidden   # only keyed tokens", "export {}=hidden", "{} = hidden", "{}= hidden",
    "  {}=hidden",
    '{}="hidden" # quoted', '{}="hidden\\n"', "{}=hidden${HOME}", '{}="hidden\nmore"', "{}=hid den",
    "{}: hidden", "{}=hidden'", "\ufeff{}=hidden"])
def test_a_line_that_could_be_read_in_two_ways_stops_it(cloud, line):
    """`=1  # a comment` was deployed as `1#acomment`, which turned the setting off, and
    with `export` in front it was left out. Both times the script said all was well."""
    done = cloud.deploy(line=line.replace("{}", "POCKETCHANGE_REQUIRE_HOLDER"))
    assert done.returncode != 0
    assert re.search(r"line 2\b", done.stderr), "which one"
    assert "hid" not in done.stdout + done.stderr, "it may be a secret"
    assert cloud.calls == [], "before anything is made"


def test_a_value_cannot_turn_into_two_settings(cloud):
    done = cloud.deploy({"POCKETCHANGE_AUDIT_ORIGIN": "a;POCKETCHANGE_PUBLIC_DEMO=1"})
    assert done.returncode != 0 and "POCKETCHANGE_AUDIT_ORIGIN" in done.stderr
    assert not any(c.startswith("run deploy") for c in cloud.calls)


def test_its_messages_say_where_it_is(deployed):
    """From the first deploy on, when there is no service yet to ask for its address."""
    assert deployed.settings["POCKETCHANGE_URL"] == (
        "https://pocket-change-123456789012.asia-south1.run.app")


def test_what_is_deployed_is_the_image_that_was_built(deployed):
    built = re.search(r'_IMAGE: "(.+):\d{8}-\d{6}"', (deployed.state / "build").read_text())
    assert built and re.fullmatch(re.escape(built.group(1)) + r"@sha256:[0-9a-f]{64}",
                                  deployed.flag("image"))


# --- the image -----------------------------------------------------------------


DOCKERFILE = (ROOT / "Dockerfile").read_text()
# As Docker reads it: without comments, and with continued lines put back together.
INSTRUCTIONS = re.sub(r"^\s*#.*\n", "", DOCKERFILE, flags=re.M).replace("\\\n", "")
LAST_STAGE = INSTRUCTIONS[INSTRUCTIONS.rindex("FROM "):]
IMAGE_ENV = dict(re.findall(r"([A-Z_]+)=(\S+)", " ".join(
    re.findall(r"^ENV (.+)$", LAST_STAGE, re.M))))


def test_the_bases_are_named_by_digest():
    bases = re.findall(r"^FROM (\S+)", INSTRUCTIONS, re.M)
    assert len(bases) == 2
    assert all(re.search(r":\S+@sha256:[0-9a-f]{64}$", base) for base in bases), bases


def test_nothing_gets_in_without_a_hash():
    installs = [line for line in LAST_STAGE.splitlines()
                if re.search(r"\b(pip|apt|apt-get|curl|wget|npm|uv)\b", line)]
    assert len(installs) == 1, installs
    assert {"--require-hashes", "--only-binary=:all:"} <= set(installs[0].split())
    assert "npm ci " in INSTRUCTIONS, "what package-lock.json says, or nothing"


def test_it_runs_as_a_number_that_can_write_to_its_books_and_nowhere_else():
    user = re.search(r"^USER (\d+):(\d+)$", LAST_STAGE, re.M)
    assert user and "0" not in user.groups()
    assert "go=rX /app" in LAST_STAGE, "whatever the modes were in the folder it came from"
    assert re.findall(r"(?:chown|-o|--chown=)\S*.*?(/\w+)", LAST_STAGE) == ["/data"]


def test_it_keeps_its_books_and_its_keys():
    """It made itself a new root key at every start. Every restart cancelled every
    mandate, and nothing anywhere said so."""
    assert re.search(r"^VOLUME /data$", LAST_STAGE, re.M)
    assert IMAGE_ENV["POCKETCHANGE_STORE"].startswith("sqlite:/data/")
    assert IMAGE_ENV["POCKETCHANGE_KEY_DIR"].startswith("/data/")
    assert "EPHEMERAL" not in DOCKERFILE


def test_only_what_is_named_goes_into_the_image():
    rules = [r for r in (ROOT / ".dockerignore").read_text().splitlines()
             if r and not r.startswith("#")]
    assert rules[0] == "*", "everything is left out, and then some of it is not"
    let_in = {r.removeprefix("!") for r in rules if r.startswith("!")}
    wanted = {part.strip("/").split("/")[0]
              for line in re.findall(r"^COPY (?!--from)(.+)$", INSTRUCTIONS, re.M)
              for part in line.split()[:-1]}
    assert let_in == wanted
    assert "**/.env*" in rules[rules.index("!frontend"):], "vite reads those"


# What the image runs, and what it runs to see whether that is up.
COMMAND = json.loads(re.search(r"^CMD (.+)$", LAST_STAGE, re.M).group(1))
HEALTH = ["sh", "-c", re.search(r"^HEALTHCHECK .*? CMD (.+)$", LAST_STAGE, re.M).group(1)]


@pytest.fixture
def path(tmp_path) -> str:
    """A PATH on which `python` is this one, as it is in the image."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "python").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (tmp_path / "bin" / "python").chmod(0o755)
    return f"{tmp_path / 'bin'}:/usr/bin:/bin"


@contextmanager
def started(command: list[str], env: dict[str, str]):
    """A gateway, from when it answers until it is told to stop as Docker would."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        env = {**env, "PORT": str(probe.getsockname()[1])}
    process = subprocess.Popen([part.replace("$PORT", env["PORT"]) for part in command], cwd=ROOT,
                               env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{env['PORT']}", timeout=20) as client:
            for _ in range(300):
                try:
                    client.get("/status")
                    break
                except httpx.ConnectError:
                    assert process.poll() is None, process.stdout.read()[-2_000:]
                    time.sleep(0.1)
            yield client, env
    finally:
        process.terminate()
        process.wait(timeout=20)


def test_the_image_comes_back_with_its_books_its_keys_and_its_operator(tmp_path, path):
    data = tmp_path / "data"
    env = {"PATH": path, **{k: v.replace("/data", str(data)) for k, v in IMAGE_ENV.items()}}
    roots = []
    for _ in range(2):
        with started(COMMAND, env) as (client, running):
            status = client.get("/status").json()
            assert status["books"] == {"store": "sqlite", "survives_restart": True, "key": "kept"}
            roots.append(status["root_key"])
            operator = (data / "keys" / "operator.token").read_text().strip()
            asked = client.get("/approvals", headers={"X-Operator-Token": operator})
            assert asked.status_code == 200, "nobody set a token, and somebody has to sign"
            assert subprocess.run(HEALTH, env=running, timeout=20).returncode == 0
    assert roots[0] == roots[1]


@pytest.mark.parametrize("status, up", [(200, True), (421, True), (503, False)])
def test_the_health_check_knows_a_gateway_that_is_up(path, status, up):
    """421 is what it says to 127.0.0.1 when POCKETCHANGE_HOSTS gives it another name."""
    class Answer(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status if self.path == "/status" else 404)
            self.end_headers()

        def log_message(self, *_):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Answer) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        done = subprocess.run(HEALTH, env={"PATH": path, "PORT": str(server.server_port)},
                              timeout=20, capture_output=True)
        server.shutdown()
    assert (done.returncode == 0) is up, done.stderr


# --- what it can be told -------------------------------------------------------


CODE = "\n".join(p.read_text() for top in ("pocketchange", "agent", "merchant", "eval", "scripts")
                 for p in (ROOT / top).rglob("*.py"))
EXAMPLE = dict(re.findall(r"^([A-Z_]+)=(.*)$", (ROOT / ".env.example").read_text(), re.M))


def test_the_table_of_settings_and_the_code_agree():
    """A setting nobody wrote down is one nobody can turn off."""
    assert len(TABLE) == len(set(TABLE))
    assert set(TABLE) == set(re.findall(r'"(POCKETCHANGE_[A-Z_]+)"', CODE))


def test_nothing_sets_what_the_code_does_not_read(deployed):
    named = {*EXAMPLE, *IMAGE_ENV, *deployed.settings, *deployed.mounted}
    assert {name for name in named if name.startswith("POCKETCHANGE_")} <= set(TABLE)


def test_every_key_of_somebody_elses_is_in_the_example():
    read = set(re.findall(r'(?:environ\.get\(|getenv\(|environ\[)"([A-Z_]+)"', CODE))
    read |= {provider.env for provider in providers.FALLBACKS}
    another_name_for = {"GOOGLE_API_KEY": "GEMINI_API_KEY"}
    wanted = {another_name_for.get(name, name) for name in read
              if not name.startswith(("POCKETCHANGE_", "_"))}
    assert wanted <= set(EXAMPLE)
    # Only Langfuse's own library reads this one.
    assert set(EXAMPLE) - wanted - set(TABLE) == {"LANGFUSE_BASE_URL"}


def test_the_example_works_before_anybody_has_filled_it_in(tmp_path, path):
    """Empty is not the same as not there, and some code only knows the second."""
    env = {**EXAMPLE, "PATH": path, "PYTHONDONTWRITEBYTECODE": "1", "POCKETCHANGE_NO_DOTENV": "1",
           "POCKETCHANGE_KEY_DIR": str(tmp_path / "keys")}
    serve = ["python", "-m", "pocketchange.cli", "serve", "--port", "$PORT"]
    with started(serve, env) as (client, _):
        status = client.get("/status").json()
    assert status["books"] == {"store": "sqlite", "survives_restart": True, "key": "kept"}
    assert status["rail"] == "fake" and not status["capabilities"]["model"]
