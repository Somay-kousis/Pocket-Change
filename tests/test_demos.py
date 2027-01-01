"""The demos the README tells people to run.

Two of them stopped working when tokens were tied to keys, and nothing noticed,
because nothing ran them. The README says "if you run one thing, run
demo_funnel.py", so it had better run.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pocketchange import running
from pocketchange import gateway, razorpay_client

ROOT = Path(__file__).resolve().parent.parent
OFFLINE = [["scripts/demo_funnel.py"], ["scripts/demo_injection.py"], ["scripts/demo_trust.py"],
           ["scripts/demo_delegation.py"], ["-m", "eval.funnel"], ["-m", "eval.vectors"],
           ["-m", "eval.latency"]]


@pytest.mark.parametrize("command", OFFLINE, ids=lambda c: c[-1].split("/")[-1])
def test_it_runs_offline_and_says_so_when_something_is_wrong(command, tmp_path):
    clean = {k: v for k, v in os.environ.items()
             if not k.startswith(("GOOGLE", "GEMINI", "RAZORPAY", "LANGFUSE", "TAVILY"))}
    done = subprocess.run(
        [sys.executable, *command], cwd=ROOT, capture_output=True, text=True, timeout=60,
        env={**clean, "POCKETCHANGE_NO_DOTENV": "1", "POCKETCHANGE_KEY_DIR": str(tmp_path)})
    assert done.returncode == 0, done.stdout[-1_500:] + done.stderr[-1_500:]
    assert "FAIL" not in done.stdout


@pytest.mark.parametrize("script,runs", [
    ("demo_replan", "run_errand"), ("demo_agent", "run_single_agent"),
    ("sweep_shapes", "run_single_agent")])
def test_a_demo_with_a_real_model_still_has_a_rail_that_buys_nothing(script, runs, monkeypatch):
    """These need a key for the model, and a machine with that one often has the other.
    Stopped where the model would start, which is after everything is set up."""
    class Reached(BaseException):
        pass

    async def stop(*_, **__):
        raise Reached

    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_x")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "x")
    asked = []
    monkeypatch.setattr(razorpay_client.RazorpayClient, "create_order",
                        lambda self, **kw: asked.append(kw))
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    module = importlib.import_module(script)
    monkeypatch.setattr(module, runs, stop)
    with pytest.raises(Reached):
        asyncio.run(module.main())
    assert isinstance(running.state.rail, razorpay_client.FakeRail) and asked == []
