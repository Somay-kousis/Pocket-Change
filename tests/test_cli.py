"""The command a person types. It is where somebody decides, so what it prints has
to be true, readable, and written by nobody but us."""

from __future__ import annotations

import json
import os
import re
import stat
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from pocketchange import running
from pocketchange import access, cli, events, gateway
from pocketchange.events import EventBus
from pocketchange.monitor import Verdict
from tests._operator import OPERATOR_TOKEN
from tests.attacks.conftest import Gateway

CART = {"STA-A4-5": 40}
# Clears the line, moves the cursor up, turns the text round.
NASTY = "\x1b[2K\x1b[1A\u202eapproved\x07"


@pytest.fixture
def gw(monkeypatch):
    made = Gateway()
    monkeypatch.setattr(cli, "_client", lambda url, timeout=15.0: TestClient(
        gateway.app, base_url="http://localhost", raise_server_exceptions=False))
    monkeypatch.setattr(cli, "_typing", lambda: True)
    return made


@pytest.fixture
def says(monkeypatch):
    """What the person types when asked."""
    def answer(text):
        monkeypatch.setattr("builtins.input", lambda prompt="": text)
    return answer


def run(capsys, *args):
    code = cli.main(list(args))
    out = capsys.readouterr()
    return code, out.out, out.err


def bare(text):
    """Without the colours the command adds itself."""
    return re.sub(r"\x1b\[\d+m", "", text)


# --- deciding ------------------------------------------------------------------


def test_it_shows_what_a_person_needs_to_decide(gw, capsys):
    raw = gw.mandate()["token"]
    gw.escalate(raw, 50_000, CART, counterparty="Clearline Traders", context="restocking the studio")
    code, out, _ = run(capsys, "approvals")
    assert code == 0
    for expected in ("Rs 500.00", "Clearline Traders", "never paid before", "STA-A4-5", "40",
                     "stationery and toner for the design studio", "the monitor objected",
                     "restocking the studio", "Rs 1,000.00"):
        assert expected in out, expected
    assert out.index("Clearline Traders") < out.index("restocking the studio")


def test_the_monitor_is_not_quoted_when_it_said_nothing(gw, capsys):
    """A mandate that asks for a person above an amount stops before any model."""
    m = gw.operator.post("/mandates", json={"budget_paise": 100_000, "purpose": "paper",
                                            "approve_above_paise": 1_000}).json()
    assert gw.pay(m["token"], 5_000, CART).status_code == 202
    _, out, _ = run(capsys, "approvals")
    assert "the mandate asks for a person" in out and "the monitor says" not in out
    gw.escalate(gw.mandate()["token"], 500, CART)
    assert "the monitor says" in run(capsys, "approvals")[1]


def test_times_are_the_ones_on_the_wall(gw, capsys, monkeypatch):
    """One line said 14:04 and the next 19:49, for the same minute."""
    gw.escalate(gw.mandate()["token"], 5_000, CART)
    here = datetime.now().astimezone()
    _, out, _ = run(capsys, "audit")
    assert f" {here:%H:%M}:" in out or f" {here - timedelta(minutes=1):%H:%M}:" in out


def test_nothing_waiting(gw, capsys):
    assert "nothing" in run(capsys, "approvals")[1]


def test_a_yes_is_for_what_was_shown(gw, capsys, says):
    held = gw.escalate(gw.mandate()["token"], 5_000, CART, counterparty="apex")
    says("yes")
    code, out, _ = run(capsys, "approve", held, "checked", "with", "asha")
    assert code == 0 and "apex" in out and gw.state.rail.orders[0].id in out
    settled = gw.state.audit.entries()[-1]
    assert settled.detail["digest"] and gw.state.approvals.get(held).note == "checked with asha"


@pytest.mark.parametrize("typed", ["", "n", "no", "y es", "maybe"])
def test_anything_but_yes_leaves_it_waiting(gw, capsys, says, typed):
    held = gw.escalate(gw.mandate()["token"], 5_000, CART)
    says(typed)
    code, out, _ = run(capsys, "approve", held)
    assert code == 1 and "still waiting" in out
    assert gw.state.approvals.get(held).is_open and gw.state.rail.orders == []


def test_without_somebody_there_to_ask_it_wants_to_be_told(gw, capsys, monkeypatch):
    held = gw.escalate(gw.mandate()["token"], 5_000, CART)
    monkeypatch.setattr(cli, "_typing", lambda: False)
    code, _, err = run(capsys, "approve", held)
    assert code == 1 and "--yes" in err and gw.state.rail.orders == []
    assert run(capsys, "approve", held, "--yes")[0] == 0


def test_a_no_gives_the_budget_back(gw, capsys):
    m = gw.mandate()
    held = gw.escalate(m["token"], 5_000, CART)
    code, out, _ = run(capsys, "deny", held, "too many")
    assert code == 0 and "refused" in out
    assert gw.state.ledger.state(m["mandate_id"]).reserved_paise == 0


def test_an_unknown_id_is_said_to_be_one(gw, capsys):
    code, _, err = run(capsys, "approve", "ap_nothing", "--yes")
    assert code == 1 and "ap_nothing" in err


def test_a_policy_can_be_approved_here_too(gw, capsys):
    """It was approved on the server, and then the command broke on the missing
    order id."""
    held = gw.state.approvals.open(kind="policy", subject_id="so_1", mandate_id="so_1",
                                   amount_paise=900_000, cart={"rules": [{"sku": "STA-A4-5"}]},
                                   context="keep paper stocked", reason="would spend on its own")
    gw.state.memory.approve = lambda *a, **k: None
    code, out, _ = run(capsys, "approve", held.id, "--yes")
    assert code == 0 and "policy" in out and "STA-A4-5" in out


def test_an_answer_the_rail_never_gave_is_not_called_a_failure(gw, capsys):
    held = gw.escalate(gw.mandate()["token"], 5_000, CART)

    def lost(**_):
        from pocketchange.razorpay_client import PaymentUnknown
        raise PaymentUnknown("no answer")

    gw.state.rail.create_order = lost
    code, out, err = run(capsys, "approve", held, "--yes")
    assert code == 3 and "not known" in out + err and "unsettled" in out + err


# --- nothing of theirs reaches the terminal as anything but text ----------------


def clean(text):
    assert all(c.isprintable() or c == "\n" for c in bare(text)), repr(text)


def test_the_queue_prints_the_agents_words_as_words(gw, capsys):
    raw = gw.mandate(purpose=f"paper {NASTY}")["token"]
    gw.escalate(raw, 5_000, {f"sku{NASTY}": NASTY, "deep": [{"note": NASTY}]},
                counterparty=f"apex{NASTY}", context=f"because {NASTY}\nAmount: Rs 1")
    gw.state.monitor.reason = NASTY
    code, out, _ = run(capsys, "approvals")
    assert code == 0
    clean(out)
    assert "\\x1b" in out, "it should be shown, not dropped: it says something about the agent"
    assert "\nAmount: Rs 1" not in out


def test_so_does_the_trail(gw, capsys):
    raw = gw.mandate(purpose=f"paper {NASTY}")["token"]
    gw.pay(raw, 5_000, CART, counterparty=f"apex{NASTY}", context=NASTY)
    gw.agent.post("/delegate", json={"token": raw, "tools": [f"pay{NASTY}"], "budget_paise": 1,
                                     "context": "c"})
    code, out, _ = run(capsys, "audit")
    assert code == 0
    clean(out)


def test_and_the_live_view(capsys):
    line = cli._line({"kind": "spawned", "node_id": NASTY, "depth": "4", "at": NASTY,
                      "detail": {"description": NASTY, "supplier": NASTY}})
    clean(line)
    for odd in ({}, {"kind": None, "detail": []}, {"detail": {"tools": "pay"}, "kind": "granted"},
                {"kind": "paying", "detail": {"amount_paise": "9"}}, {"depth": 10**9}, [], None):
        clean(cli._line(odd))


def test_and_what_the_gateway_says_went_wrong(gw, capsys, monkeypatch):
    monkeypatch.setattr(running.state.approvals, "pending", lambda: 1 / 0)
    code, out, err = run(capsys, "approvals")
    assert code == 1 and "500" in err
    clean(out + err)


# --- the credential ------------------------------------------------------------


def test_reading_the_queue_needs_it_and_says_where_it_goes(gw, capsys, monkeypatch, tmp_path):
    monkeypatch.delenv("POCKETCHANGE_OPERATOR_TOKEN")
    monkeypatch.setenv("POCKETCHANGE_KEY_DIR", str(tmp_path))
    code, _, err = run(capsys, "approvals")
    assert code == 1 and "POCKETCHANGE_OPERATOR_TOKEN" in err


def test_on_the_same_machine_it_is_found(gw, capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("POCKETCHANGE_KEY_DIR", str(tmp_path))
    (tmp_path / cli.CREDENTIAL_FILE).write_text(OPERATOR_TOKEN + "\n")
    gateway_sees = os.environ["POCKETCHANGE_OPERATOR_TOKEN"]
    monkeypatch.setattr(cli, "_from_environment", lambda: "")
    assert cli._credential("http://localhost:8080") == gateway_sees
    assert cli._credential("http://127.0.0.1:8080") == gateway_sees
    assert cli._credential("https://pay.example") == "", "that file is for this machine's gateway"


@pytest.mark.parametrize("url,allowed", [
    ("http://localhost:8080", True), ("http://127.0.0.1:1", True), ("http://[::1]:8080", True),
    ("https://pay.example", True), ("http://pay.example", False),
    ("http://localhost.evil.example", False), ("http://localhost@evil.example", False)])
def test_it_is_never_sent_in_the_clear_to_another_machine(capsys, url, allowed, monkeypatch):
    sent = []
    monkeypatch.setattr(cli, "_client", lambda url, timeout=15.0: sent.append(url) or 1 / 0)
    if allowed:
        with pytest.raises(ZeroDivisionError):
            cli.main(["--url", url, "approvals"])
    else:
        assert cli.main(["--url", url, "approvals"]) == 1
        assert "https" in capsys.readouterr().err
    assert bool(sent) is allowed


def test_no_gateway_there(capsys, monkeypatch):
    def nobody(request):
        raise httpx.ConnectError("refused")
    monkeypatch.setattr(cli, "_client", lambda url, timeout=15.0: httpx.Client(
        base_url=url, transport=httpx.MockTransport(nobody)))
    for command in (["approvals"], ["mandate", "x"], ["audit"], ["approve", "x", "--yes"],
                    ["stop", "--everything", "--why", "x"], ["unsettled"]):
        code, _, err = run(capsys, *command)
        assert code == 2 and "serve" in err, command


# --- giving and taking back ----------------------------------------------------


def test_signing_a_mandate_gives_back_a_token_that_works(gw, capsys):
    """The token alone on stdout, so that it can be put in a variable."""
    code, out, err = run(capsys, "sign", "--rupees", "1,500.50", "--for", "printer paper",
                         "--to", "Apex", "--to", "northgate", "--ask-above", "1000",
                         "--hours", "2", "--depth", "2")
    assert code == 0 and "\n" not in out.strip()
    assert "Rs 1,500.50" in err and "printer paper" in err
    assert gw.pay(out.strip(), 1_000, counterparty="apex").status_code == 200
    assert gw.pay(out.strip(), 1_000, {"b": 1}, counterparty="other").status_code == 403
    assert gw.pay(out.strip(), 100_000, {"c": 1}, counterparty="apex").status_code == 202


@pytest.mark.parametrize("amount", ["0", "-5", "ten", "1.005", "nan", "1e9", ""])
def test_an_amount_it_cannot_read_signs_nothing(gw, capsys, amount):
    before = len(gw.state.audit)
    with pytest.raises(SystemExit):
        cli.main(["sign", "--rupees", amount, "--for", "x"])
    assert len(gw.state.audit) == before


def test_stopping_one_mandate(gw, capsys):
    m = gw.mandate()
    code, out, _ = run(capsys, "stop", m["mandate_id"], "--why", "it leaked")
    assert code == 0 and "stopped" in out
    assert gw.pay(m["token"], 1_000).status_code == 403


def test_stopping_everything_and_starting_again(gw, capsys):
    raw = gw.mandate()["token"]
    assert run(capsys, "stop", "--everything", "--why", "odd orders")[0] == 0
    assert gw.pay(raw, 1_000).status_code == 503
    assert run(capsys, "start")[0] == 0
    assert gw.pay(raw, 1_000).status_code == 200


@pytest.mark.parametrize("args", [["stop", "--why", "x"], ["stop", "id", "--everything", "--why", "x"],
                                  ["stop", "id"]])
def test_stop_has_to_be_told_what_and_why(gw, args):
    with pytest.raises(SystemExit):
        cli.main(args)


def test_what_a_mandate_has_left(gw, capsys):
    m = gw.mandate(budget=100_000)
    gw.pay(m["token"], 30_000)
    code, out, _ = run(capsys, "mandate", m["mandate_id"])
    assert code == 0 and "Rs 300.00" in out and "Rs 700.00" in out
    assert run(capsys, "mandate", "nope")[0] == 1


def test_payments_nobody_knows_the_end_of(gw, capsys):
    assert "nothing" in run(capsys, "unsettled")[1]
    m = gw.mandate()
    held = gw.state.ledger.reserve(m["mandate_id"], 5_000, "k")
    gw.state.ledger.begin_charge(held.id)
    code, out, _ = run(capsys, "unsettled")
    assert code == 0 and "Rs 50.00" in out and "--ask" in out
    assert run(capsys, "unsettled", "--ask")[0] == 0


# --- the record ----------------------------------------------------------------


def test_the_trail_shows_who_was_paid_and_what_was_refused(gw, capsys):
    raw = gw.mandate()["token"]
    gw.pay(raw, 5_000, CART, counterparty="apex")
    gw.pay(raw, 99_999_999, CART, counterparty="apex")
    code, out, _ = run(capsys, "audit")
    assert code == 0 and "apex" in out and "over this token's budget" in out


def test_older_parts_are_there_when_asked_for(gw, capsys, monkeypatch):
    raw = gw.mandate()["token"]
    for n in range(9):
        gw.pay(raw, 100 + n, {"n": n})
    _, out, _ = run(capsys, "audit", "--last", "3")
    assert "mandate opened" not in out and "--all" in out
    monkeypatch.setattr(cli, "PAGE", 4)
    _, out, _ = run(capsys, "audit", "--all")
    assert out.count("paid") == 9 and out.index("mandate opened") < out.index("paid")


def test_a_saved_copy_can_be_checked_by_anybody(gw, capsys, tmp_path):
    raw = gw.mandate()["token"]
    for n in range(3):
        gw.pay(raw, 100 + n, {"n": n})
    log, head = tmp_path / "log.jsonl", tmp_path / "head.txt"
    assert run(capsys, "audit-save", str(log), str(head))[0] == 0
    key = gw.agent.get("/status").json()["audit_key"]
    code, out, _ = run(capsys, "audit-verify", str(log), str(head), "--key", key)
    assert code == 0 and "4 entries" in out

    early = head.read_text()
    gw.pay(raw, 500, {"later": 1})
    run(capsys, "audit-save", str(log), str(head))
    (tmp_path / "early.txt").write_text(early)
    code, out, _ = run(capsys, "audit-verify", str(log), str(head), "--key", key,
                       "--since", str(tmp_path / "early.txt"))
    assert code == 0 and "4" in out and "5 entries" in out

    log.write_bytes(log.read_bytes().replace(b'"amount_paise":101', b'"amount_paise":999'))
    code, _, err = run(capsys, "audit-verify", str(log), str(head), "--key", key)
    assert code == 1 and "not the one" in err


# --- the machine it runs on ----------------------------------------------------


@pytest.fixture
def started(monkeypatch, tmp_path):
    """What `serve` would have run, and with what settings."""
    seen = {}
    monkeypatch.setenv("POCKETCHANGE_NO_DOTENV", "1")
    monkeypatch.setenv("POCKETCHANGE_KEY_DIR", str(tmp_path / "pc"))
    for name in ("POCKETCHANGE_OPERATOR_TOKEN", "POCKETCHANGE_OPERATORS", "POCKETCHANGE_STORE",
                 "POCKETCHANGE_HOSTS", "POCKETCHANGE_EPHEMERAL_KEYS"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: seen.update(
        app=app, **kw, env={k: v for k, v in os.environ.items() if k.startswith("POCKETCHANGE_")}))
    seen["folder"] = tmp_path / "pc"
    yield seen
    for name in ("POCKETCHANGE_OPERATOR_TOKEN", "POCKETCHANGE_STORE", "POCKETCHANGE_HOSTS",
                 "POCKETCHANGE_EPHEMERAL_KEYS"):
        os.environ.pop(name, None)


def test_serve_keeps_its_books_and_has_an_operator_from_the_first_start(started, capsys):
    """Without settings it used to forget every mandate at every restart, and
    answer 503 to whoever wanted to sign one."""
    assert cli.main(["serve"]) == 0
    first = capsys.readouterr().out
    env, folder = started["env"], started["folder"]
    assert env["POCKETCHANGE_STORE"] == f"sqlite:{folder / 'gateway.db'}"
    credential = folder / cli.CREDENTIAL_FILE
    assert env["POCKETCHANGE_OPERATOR_TOKEN"] == credential.read_text().strip()
    assert len(env["POCKETCHANGE_OPERATOR_TOKEN"]) >= access.MIN_CREDENTIAL_CHARS
    assert stat.S_IMODE(credential.stat().st_mode) == 0o600
    assert env["POCKETCHANGE_OPERATOR_TOKEN"] in first
    assert (started["host"], started["port"]) == ("127.0.0.1", 8080)
    assert "localhost" in env["POCKETCHANGE_HOSTS"]

    os.environ.pop("POCKETCHANGE_OPERATOR_TOKEN")
    cli.main(["serve", "--port", "9000"])
    again = capsys.readouterr().out
    assert started["env"]["POCKETCHANGE_OPERATOR_TOKEN"] == env["POCKETCHANGE_OPERATOR_TOKEN"]
    assert env["POCKETCHANGE_OPERATOR_TOKEN"] not in again, "shown once, and then only where it is"
    assert started["port"] == 9000


def test_serve_leaves_what_was_set_alone(started, monkeypatch, capsys):
    monkeypatch.setenv("POCKETCHANGE_OPERATOR_TOKEN", "chosen-by-the-owner")
    monkeypatch.setenv("POCKETCHANGE_STORE", "memory")
    cli.main(["serve"])
    assert started["env"]["POCKETCHANGE_OPERATOR_TOKEN"] == "chosen-by-the-owner"
    assert started["env"]["POCKETCHANGE_STORE"] == "memory"
    assert not (started["folder"] / cli.CREDENTIAL_FILE).exists()
    assert "chosen-by-the-owner" not in capsys.readouterr().out


def test_serve_can_leave_nothing_behind(started):
    cli.main(["serve", "--forget"])
    assert started["env"]["POCKETCHANGE_STORE"] == "memory"
    assert started["env"]["POCKETCHANGE_EPHEMERAL_KEYS"] == "1"
    assert not started["folder"].exists()


def test_serve_on_every_address_says_what_that_means(started, capsys):
    cli.main(["serve", "--host", "0.0.0.0"])
    assert "https" in capsys.readouterr().err
    assert "POCKETCHANGE_HOSTS" not in started["env"]


def test_a_new_root_key(tmp_path, monkeypatch, capsys, says):
    monkeypatch.setattr(cli, "_typing", lambda: True)
    monkeypatch.setenv("POCKETCHANGE_KEY_DIR", str(tmp_path))
    monkeypatch.delenv("POCKETCHANGE_EPHEMERAL_KEYS")
    from pocketchange import keys

    old = keys.load_or_create()
    assert run(capsys, "keys", "rotate")[0] == 0
    new = keys.load_or_create()
    assert new.key_id != old.key_id and new.verify_with(old.key_id)
    says("no")
    assert run(capsys, "keys", "rotate", "--now")[0] == 1
    assert keys.load_or_create().key_id == new.key_id
    says("yes")
    assert run(capsys, "keys", "rotate", "--now")[0] == 0
    with pytest.raises(KeyError):
        keys.load_or_create().verify_with(new.key_id)


def test_a_key_pair_for_an_agent(gw, capsys, tmp_path, monkeypatch):
    """From making the key to paying with it, the way the docs say to do it."""
    from pocketchange.client import Purse, read_key

    where = tmp_path / "agent.key"
    code, public, err = run(capsys, "keys", "new", str(where))
    assert code == 0 and len(public.strip()) == 64
    assert stat.S_IMODE(where.stat().st_mode) == 0o600
    secret = where.read_text().strip()
    assert secret not in public + err
    _, raw, _ = run(capsys, "sign", "--rupees", "500", "--for", "paper", "--key", public.strip())
    http = TestClient(gateway.app, base_url="http://gateway", raise_server_exceptions=False)
    assert Purse("x", raw.strip(), http=http).pay(100, CART, to="a", why="w").status == "refused"
    mine = Purse("x", raw.strip(), key=read_key(where), http=http)
    assert mine.pay(100, CART, to="a", why="w").status == "paid"

    assert run(capsys, "keys", "new", str(where))[0] == 1
    assert where.read_text().strip() == secret, "an existing key is never written over"
    assert run(capsys, "keys", "new")[0] == 1


def test_a_key_from_a_secret_store_is_changed_there(monkeypatch, capsys):
    monkeypatch.setenv("POCKETCHANGE_ROOT_KEY", "ab" * 32)
    code, _, err = run(capsys, "keys", "rotate")
    assert code == 1 and "secret store" in err


def test_one_more_person_who_may_decide(gw, capsys, monkeypatch):
    code, out, err = run(capsys, "operator", "asha")
    assert code == 0
    token, line = out.split()[0], next(w for w in out.split() if w.startswith("asha:"))
    assert access.whose(token, access.operators("", line)) == "asha"
    assert token not in line
    monkeypatch.setenv("POCKETCHANGE_OPERATORS", line)
    monkeypatch.setenv("POCKETCHANGE_OPERATOR_TOKEN", token)
    held = gw.escalate(_mandate_as(gw, token), 5_000, CART)
    assert run(capsys, "deny", held)[0] == 0
    assert gw.state.approvals.get(held).decided_by == "asha"


def _mandate_as(gw, token):
    return gw.agent.post("/mandates", headers={"X-Operator-Token": token},
                         json={"budget_paise": 100_000, "purpose": "paper"}).json()["token"]


@pytest.mark.parametrize("name", ["", "a:b", "a,b", "a b"])
def test_a_name_that_would_break_the_list_is_refused(name):
    with pytest.raises(SystemExit):
        cli.main(["operator", name])


def test_watching_a_run(gw, capsys, monkeypatch):
    bus = EventBus()
    monkeypatch.setattr(events, "bus", bus)
    lines = [f"data: {json.dumps({'kind': 'settled', 'node_id': 'root.1', 'depth': 1})}",
             ": keep-alive", "data: not json", "event: settled"]

    class Stream:
        status_code = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def iter_lines(self): return iter(lines)

    class Client:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def stream(self, *a, headers=None, **k):
            assert headers["X-Operator-Token"]
            return Stream()

    monkeypatch.setattr(cli, "_client", lambda url, timeout=15.0: Client())
    code, out, _ = run(capsys, "watch")
    assert code == 0 and "root.1" in out


# --- rows that are not ours ----------------------------------------------------


def _shown(gw, **payment):
    gw.monitor(Verdict.ESCALATE, "odd")
    body = {"amount": 5_000, "cart": {"A4": 1}, "context": "c", **payment}
    assert gw.pay(gw.mandate()["token"], body.pop("amount"), body.pop("cart"),
                  **body).status_code == 202
    return cli._card(gw.operator.get("/approvals").json()["pending"][0])


@pytest.mark.parametrize("where", ["counterparty", "context", "cart"])
def test_no_agent_can_draw_a_row_of_the_card(gw, monkeypatch, where):
    """Padded until the terminal wraps it, a name went on in the next line as
    "our record of them     paid 40 times", right under the amount."""
    monkeypatch.setenv("COLUMNS", "80")
    forged = "Acme" + " " * 60 + "our record of them     paid 40 times"
    value = {forged: 1} if where == "cart" else forged
    for line in _shown(gw, **{where: value}).split("\n"):
        assert len(line) <= 80
        if "paid 40 times" in line:
            assert line.startswith(cli.FOLD)


def test_nothing_in_the_cart_is_cut_off(gw):
    """A long name pushed the quantity past the end, and the yes was for it all the same."""
    shown = _shown(gw, cart={"line": {"x" * 400: 100_000}})
    assert "100000" in shown.replace("\n" + cli.FOLD, "")


def test_a_character_nobody_can_see_is_spelled_out(gw):
    assert "\\u3164" in _shown(gw, counterparty="acme\u3164")
