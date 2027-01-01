"""Test-wide isolation.

Every gateway built in a test gets its own root key. Without this the persisted
key is shared, two gateways verify each other's tokens, and a forgery test
quietly stops testing forgery - which is exactly what happened when key
persistence was added: the assertion moved from 401 forged to 404 unknown
mandate and would have gone unnoticed if the suite had not been re-run.

Tests must also never write a key to the repository, or reach anything outside
it. The fixtures below say so for each test, and they came too late: importing the
gateway builds one, while pytest is still collecting, before any fixture has run.
On a machine with a .env that one called Gemini and wrote a root key into the
checkout. So the same is said here first, above every other import.
"""

import os
import sys
import threading

CREDENTIALS = (
    "GOOGLE_CLOUD_PROJECT",
    "RAZORPAY_KEY_ID",
    "RAZORPAY_KEY_SECRET",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
    # The fallback providers. Omitting these was not hypothetical: adding the
    # fallback chain immediately turned two "the model is unreachable" tests into
    # live calls to Groq, which passed for the wrong reason and put the suite back
    # on the network.
    "GROQ_API_KEY",
    "OPENROUTER_API_KEY",
    "CEREBRAS_API_KEY",
    "SAMBANOVA_API_KEY",
    "TAVILY_API_KEY",
)
os.environ["POCKETCHANGE_NO_DOTENV"] = "1"
os.environ["POCKETCHANGE_EPHEMERAL_KEYS"] = "1"
for _name in [*CREDENTIALS, *(n for n in os.environ if n.startswith("POCKETCHANGE_"))]:
    if _name not in ("POCKETCHANGE_NO_DOTENV", "POCKETCHANGE_EPHEMERAL_KEYS"):
        os.environ.pop(_name, None)

import pytest  # noqa: E402

from tests._operator import OPERATOR_TOKEN  # noqa: E402


@pytest.fixture(autouse=True)
def ephemeral_keys(monkeypatch):
    monkeypatch.setenv("POCKETCHANGE_EPHEMERAL_KEYS", "1")


@pytest.fixture(autouse=True)
def operator_credential(monkeypatch):
    """The gateway refuses operator routes when this is unset, so set it."""
    monkeypatch.setenv("POCKETCHANGE_OPERATOR_TOKEN", OPERATOR_TOKEN)


@pytest.fixture(autouse=True, scope="session")
def never_read_dotenv():
    """Stop config.load() undoing the scrubbing below.

    It is called again inside every model invocation, so clearing the
    environment was not enough: a test that believed it was offline would have
    its credentials restored from .env and quietly reach the network.
    """
    os.environ["POCKETCHANGE_NO_DOTENV"] = "1"
    yield


@pytest.fixture(autouse=True)
def no_cloud(monkeypatch):
    """No credentials in tests, so nothing reaches Firestore, Razorpay or Gemini."""
    for name in CREDENTIALS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def no_run_outlives_its_test():
    """A run goes on in a thread of its own, and the gateway's state is one for the whole
    process. So a test that started one and did not wait left it writing into the audit of
    the next test, and its payments stood in the next test's list of what can be replayed."""
    yield
    for thread in threading.enumerate():
        if thread.name.startswith("run-"):
            thread.join(timeout=20)
            assert not thread.is_alive(), "a run was still going 20 s after its test"
    runs = sys.modules.get("pocketchange.routes.runs")
    if runs:
        runs.REPLAYABLE.clear()
