"""The timing script. It runs the real gateway, so it has to be unable to buy anything."""

from __future__ import annotations

import pytest

from eval import latency
from pocketchange import running
from pocketchange import gateway, razorpay_client


@pytest.fixture
def keys_in_the_environment(monkeypatch):
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_x")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "x")
    monkeypatch.setattr(latency, "ROUNDS", 3)
    asked = []
    monkeypatch.setattr(razorpay_client.RazorpayClient, "create_order",
                        lambda self, **kw: asked.append(kw))
    return asked


def test_it_orders_nothing_when_there_are_keys(keys_in_the_environment):
    latency.measure()
    assert keys_in_the_environment == []
    assert len(running.state.rail.orders) == 3


def test_both_figures_are_measured_and_called_what_they_are(keys_in_the_environment, capsys):
    got = latency.measure()
    assert got["rules"] > 0 and got["around_a_judge"] > 0
    assert len(running.state.monitor.seen) == 3      # a judge was really asked, every time
    latency.main()
    said = capsys.readouterr().out
    assert "around a judge" in said and "not a model's own time" in said
