"""The `pocketchange` command: what a person does by hand.

  serve                             run a gateway on this machine
  sign --rupees 500 --for "paper"   give an agent a spending limit. Prints the token
  approvals                         what is waiting for a decision
  approve ID [note]                 look at one, and let it through
  deny ID [note]                    refuse it. The budget goes back
  mandate ID                        what a mandate has spent and has left
  stop ID --why "..."               withdraw a mandate and everything made from it
  stop --everything --why "..."     no payments at all, until `start`
  start                             let them through again
  unsettled [--ask]                 payments the rail never answered about
  audit [--all]                     the trail, refusals included
  audit-save LOG HEAD               a copy of it, with its signed head
  audit-verify LOG HEAD --key KEY   check a copy without asking any gateway
  watch                             a run, as it happens
  mcp                               the two tools an agent needs, over MCP
  keys new FILE                     a key pair for an agent. Prints the public half
  keys rotate [--now]               sign with a new root key
  operator NAME                     a credential for one more person
  vectors                           the register of known attacks

What changes something needs the operator's credential. It is read from
POCKETCHANGE_OPERATOR_TOKEN or, on the machine the gateway runs on, from the file
`serve` keeps it in. It is not an option on the command, because those stay in the
shell's history.

Exit codes: 0 done, 1 refused, 2 no gateway there, 3 nobody knows yet.

Everything the gateway sends is printed through text(). An agent wrote some of it,
and a terminal obeys the characters it is given: a supplier's name could clear the
line with the amount on it and write another.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx
from biscuit_auth import KeyPair

from . import access, audit_verify, holder, keys
from .intake import indian

DEFAULT_URL = "http://localhost:8080"
CREDENTIAL_FILE = "operator.token"
THIS_MACHINE = ("localhost", "127.0.0.1", "::1")
PAGE = 500

OK, REFUSED, NOBODY_THERE, NOT_KNOWN = 0, 1, 2, 3


# --- saying things -------------------------------------------------------------


def text(value: Any, most: int | None = 300) -> str:
    """Somebody else's words, as words. What a terminal would obey is spelled out
    instead, because that it is there says something."""
    shown = "".join(c if c.isprintable() and c not in BLANK
                    else c.encode("unicode_escape").decode() for c in str(value))
    return shown if most is None or len(shown) <= most else shown[:most - 1] + "…"


# Printable, python says, and nobody can see them.
BLANK = frozenset("\u034f\u115f\u1160\u17b4\u17b5\u2800\u3164\uffa0")


def _columns(c: str) -> int:
    return 0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1


def _folded(line: str, width: int) -> str:
    """One row of a card, cut to the terminal by us. Left to the terminal, the rest of a
    long value begins where our own labels do, and can be made to look like one."""
    rows, used = [""], 0
    for c in line:
        if used + _columns(c) > width:
            rows.append(FOLD)
            used = len(FOLD)
        rows[-1] += c
        used += _columns(c)
    return "\n".join(rows)


FOLD = " " * 27 + "| "


def rupees(paise: Any) -> str:
    if type(paise) is not int:
        return "-"
    whole, part = divmod(abs(paise), 100)
    return f"{'-' if paise < 0 else ''}Rs {indian(whole)}.{part:02d}"


def _complain(message: str) -> None:
    print(f"  {message}", file=sys.stderr)


def _typing() -> bool:
    """Is there somebody to ask?"""
    return sys.stdin.isatty()


def _sure(question: str) -> bool:
    return input(f"\n  {question} Type yes: ").strip().lower() == "yes"


class Failed(Exception):
    """This command is over, and this is why."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


# --- asking the gateway --------------------------------------------------------


def _client(url: str, timeout: float | None = 15.0) -> httpx.Client:
    return httpx.Client(base_url=url, timeout=timeout)


def _from_environment() -> str:
    return os.environ.get("POCKETCHANGE_OPERATOR_TOKEN", "").strip()


def _credential(url: str) -> str:
    named = _from_environment()
    if named or urlsplit(url).hostname not in THIS_MACHINE:
        return named
    try:
        return (keys._folder(None) / CREDENTIAL_FILE).read_text().strip()
    except OSError:
        return ""


def _headers(url: str) -> dict[str, str]:
    address = urlsplit(url)
    if address.scheme != "https" and address.hostname not in THIS_MACHINE:
        raise Failed(REFUSED, f"{text(url)} is another machine, and the credential would be "
                              "readable on the way there. Use https")
    found = {"X-Operator-Token": _credential(url),
             "X-Demo-Token": os.environ.get("POCKETCHANGE_DEMO_TOKEN", "").strip()}
    return {name: value for name, value in found.items() if value}


def _ask(url: str, method: str, path: str, *, timeout: float = 15.0, **sent: Any) -> httpx.Response:
    """One request. Anything but an answer we can use ends the command."""
    headers = _headers(url)
    try:
        with _client(url, timeout) as client:
            response = client.request(method, path, headers=headers, **sent)
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise Failed(NOBODY_THERE, f"no gateway at {text(url)}. Start one with: "
                                   "pocketchange serve") from exc
    except httpx.HTTPError as exc:
        # It may have arrived, and been done.
        raise Failed(NOT_KNOWN, f"the gateway did not answer ({type(exc).__name__}), so it is "
                                "not known whether it was done. Look before doing it again: "
                                "pocketchange unsettled, pocketchange audit") from exc
    if response.status_code >= 400:
        raise _refusal(response, headers)
    return response


def _refusal(response: httpx.Response, headers: dict[str, str]) -> Failed:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    said = detail
    if isinstance(detail, dict):
        said = detail.get("denied") or detail.get("reason")
        if detail.get("status") == "unsettled":
            return Failed(NOT_KNOWN, f"{text(said)}. The budget stays held, and asking again will "
                                     "not charge twice. See: pocketchange unsettled")
    hint = ""
    if response.status_code in (401, 503) and "X-Operator-Token" not in headers:
        hint = ". Set POCKETCHANGE_OPERATOR_TOKEN to the gateway's operator token"
    return Failed(REFUSED, f"refused ({response.status_code}): {text(said or 'no reason given')}{hint}")


# --- deciding ------------------------------------------------------------------


def _cart(cart: Any, indent: str) -> str:
    """What is being bought, whatever shape the agent put it in."""
    if isinstance(cart, dict) and all(isinstance(v, (int, str)) for v in cart.values()):
        lines = [f"{text(name, None)}  x {text(amount, None)}" for name, amount in cart.items()]
    else:
        lines = [text(line, None) for line in json.dumps(
            cart, indent=2, ensure_ascii=False, default=str).split("\n")]
    return f"\n{indent}".join(lines) or "nothing"


def _card(item: dict[str, Any]) -> str:
    """One waiting decision. What is ours first, what is theirs last, by name."""
    books = item.get("mandate") or {}
    amount = rupees(item.get("amount_paise"))
    if item.get("requested_paise") != item.get("amount_paise"):
        amount += f" (it asked for {rupees(item.get('requested_paise'))})"
    indent = " " * 27
    rows = [
        ("it stopped because", text(item.get("because"))),
        ("our record of them", text(item.get("payee_record"))),
        ("authorised for", text(item.get("purpose") or "not recorded")),
        ("in the cart", _cart(item.get("cart"), indent)),
    ]
    if books:
        left = books["cap_paise"] - books["committed_paise"]
        rows.append(("left on the mandate", f"{rupees(left)} of {rupees(books['cap_paise'])}"))
    if item.get("path"):
        rows.append(("handed on through", text(" > ".join(map(str, item["path"])))))
    if item.get("kind") in ("payment", "unjudged"):
        # For the other kinds the reason is ours, and "it stopped because" has it.
        rows.append(("the monitor says", f'"{text(item.get("reason"))}"'))
    rows += [
        ("the agent says", f'"{text(item.get("agent_claim"))}"'),
        ("answer before", _clock(item.get("expires_at"))),
    ]
    who = text(item.get("payee") or "nobody it named")
    if item.get("kind") == "policy":
        who = "a standing policy"
        rows = [r for r in rows if r[0] not in ("our record of them", "authorised for",
                                                "left on the mandate")]
    card = "\n".join([f"  {text(item.get('approval_id'))}   {amount}  to  {who}",
                      *(f"    {name:<22} {value}" for name, value in rows)])
    width = max(40, shutil.get_terminal_size().columns)
    return "\n".join(_folded(line, width) for line in card.split("\n"))


def _here(when: Any) -> datetime | None:
    """A time from the gateway, which speaks UTC, as the clock on the wall has it."""
    try:
        return datetime.fromisoformat(str(when)).astimezone()
    except ValueError:
        return None


def _clock(when: Any) -> str:
    at = _here(when)
    if at is None:
        return text(when)
    left = max(0, int((at - datetime.now(timezone.utc)).total_seconds()))
    return f"{at:%H:%M:%S} ({left // 60} min {left % 60} s left)"


def _waiting(url: str) -> list[dict[str, Any]]:
    return _ask(url, "GET", "/approvals").json()["pending"]


def approvals(args: argparse.Namespace) -> int:
    waiting = _waiting(args.url)
    if not waiting:
        print("\n  nothing is waiting.\n")
        return OK
    print(f"\n  {len(waiting)} waiting on you\n")
    for item in waiting:
        print(_card(item))
        print(f"    {'decide with':<22} pocketchange approve {text(item.get('approval_id'))}\n")
    return OK


def decide(args: argparse.Namespace) -> int:
    """Show it, ask, and send back what was shown along with the answer.

    The digest is of everything on the card. If the payment changed between the
    two, the gateway refuses the yes, because it was a yes to something else.
    """
    yes, note = args.command == "approve", " ".join(args.note)
    answer: dict[str, Any] = {"decision": "approve" if yes else "deny", "by": "cli", "note": note}
    if yes:
        item = next((i for i in _waiting(args.url) if i.get("approval_id") == args.id), None)
        if item is None:
            raise Failed(REFUSED, f"nothing is waiting under {text(args.id)}")
        print(f"\n{_card(item)}")
        if not args.yes:
            if not _typing():
                raise Failed(REFUSED, "nobody is there to ask. Look at it, then add --yes")
            if not _sure("Let it through?"):
                print("\n  left alone. It is still waiting.\n")
                return REFUSED
        answer["digest"] = item["digest"]
    body = _ask(args.url, "POST", f"/approvals/{args.id}", json=answer, timeout=60.0).json()
    if body.get("kind") == "policy":
        print(f"\n  the policy is {text(body['status'])}.\n")
    elif body["status"] == "approved":
        print(f"\n  paid. Order {text(body['order_id'])}, {rupees(body['remaining_paise'])} left on "
              "the mandate.\n")
    else:
        print("\n  refused. The budget it held is free again."
              + ("\n  That was the third no, so the whole mandate is stopped." if
                 body.get("mandate_stopped") else "") + "\n")
    return OK


# --- giving and taking back ----------------------------------------------------


def _paise(written: str) -> int:
    """Rupees as a person writes them. Whole paise or nothing."""
    plain = written.replace(",", "").strip()
    if not re.fullmatch(r"\d{1,12}(\.\d{1,2})?", plain):
        raise argparse.ArgumentTypeError(f"{written!r} is not an amount in rupees")
    whole, _, part = plain.partition(".")
    paise = int(whole) * 100 + int(part.ljust(2, "0") or 0)
    if paise <= 0:
        raise argparse.ArgumentTypeError("an amount has to be more than nothing")
    return paise


def sign(args: argparse.Namespace) -> int:
    wanted = {"budget_paise": args.rupees, "purpose": args.purpose, "max_depth": args.depth,
              "ttl_seconds": int(args.hours * 3600), "payees": args.to or None,
              "approve_above_paise": args.ask_above, "holder": args.key}
    made = _ask(args.url, "POST", "/mandates",
                json={k: v for k, v in wanted.items() if v is not None}).json()
    _complain(f"signed: up to {rupees(made['budget_paise'])} for {text(made['purpose'])}")
    _complain(f"until:  {_clock(made['expires'])}")
    _complain(f"id:     {text(made['mandate_id'], 400)}")
    _complain("The token is on the next line. Whoever has it can spend with it"
              + (", if they also have its key." if args.key else "."))
    print(made["token"])
    return OK


def stop(args: argparse.Namespace) -> int:
    if args.everything:
        _ask(args.url, "POST", "/freeze", json={"reason": args.why})
        print("\n  everything is stopped. Nothing is paid, handed on or approved until:"
              "\n  pocketchange start\n")
        return OK
    done = _ask(args.url, "POST", "/revoke", json={"mandate_id": args.id, "reason": args.why}).json()
    print(f"\n  stopped, with everything made from it. {done['payments_refused']} waiting payments "
          "were refused.\n")
    return OK


def start(args: argparse.Namespace) -> int:
    _ask(args.url, "DELETE", "/freeze")
    print("\n  payments go through again.\n")
    return OK


def mandate(args: argparse.Namespace) -> int:
    state = _ask(args.url, "GET", f"/mandates/{args.id}").json()
    print(f"\n  limit   {rupees(state['cap_paise'])}\n  spent   {rupees(state['committed_paise'])}"
          f"\n  held    {rupees(state['reserved_paise'])}\n  left    "
          f"{rupees(state['available_paise'])}\n")
    return OK


def unsettled(args: argparse.Namespace) -> int:
    if args.ask:
        found = _ask(args.url, "POST", "/unsettled", timeout=120.0).json()
        print("\n  " + ", ".join(f"{int(n)} {text(what)}" for what, n in found.items()) + "\n")
        return OK
    rows = _ask(args.url, "GET", "/unsettled").json()["unsettled"]
    if not rows:
        print("\n  nothing is open.\n")
        return OK
    print("\n  Asked for, and no answer yet. Their budget stays held.\n")
    for row in rows:
        print(f"  {rupees(row['amount_paise']):>16}  {text(row['phase']):<9} since "
              f"{text(row['since'], 19)}  mandate {text(row['mandate_id'], 17)}")
    print("\n  The gateway looks again by itself. To ask the rail now: pocketchange unsettled --ask\n")
    return OK


# --- the record ----------------------------------------------------------------


DECISIONS = {"allowed": "yes ", "denied": "NO  ", "escalated": "ASK ", "unsettled": "??? "}


def audit(args: argparse.Namespace) -> int:
    parts, before = [], None
    while True:
        asked = {"limit": PAGE if args.all else args.last}
        if before is not None:
            asked["before"] = before
        page = _ask(args.url, "GET", "/audit", params=asked).json()
        parts.append(page["entries"])
        before = page["older"]
        if before is None or not args.all:
            break
    print(f"\n  {page['count']} entries. Its own check says the chain "
          f"{'holds' if page['intact'] else 'IS BROKEN'}.\n")
    for entry in (e for part in reversed(parts) for e in part):
        detail = entry.get("detail") or {}
        amount = rupees(entry["amount_paise"]) if entry["amount_paise"] else ""
        unjudged = "  (nobody judged it)" if detail.get("monitor_ran") is False else ""
        payee = f"{text(detail['payee'], 30)}: " if detail.get("payee") else ""
        at = _here(entry["at"])
        print(f"  {entry['seq']:>5}  {f'{at:%d %b %H:%M:%S}' if at else '':<15}  "
              f"{DECISIONS.get(entry['decision'], '?   ')} {text(entry['tool'], 10):<10} "
              f"{amount:>16}  {payee}{text(entry['reason'], 90)}{unjudged}")
    if before is not None:
        print("\n  There is more above this. To see it: pocketchange audit --all")
    print()
    return OK


def audit_save(args: argparse.Namespace) -> int:
    """The head first, then exactly the entries it was signed over."""
    head = _ask(args.url, "GET", "/audit/checkpoint").text
    size, lines = int(head.split("\n")[1]), b""
    for first in range(0, size, 10_000):
        lines += _ask(args.url, "GET", "/audit/lines", timeout=60.0,
                      params={"start": first, "count": min(10_000, size - first)}).content
    Path(args.log).write_bytes(lines)
    Path(args.head).write_text(head)
    key = _ask(args.url, "GET", "/status").json()["audit_key"]
    print(f"\n  {size} entries in {text(args.log)}, and the head over them in {text(args.head)}."
          f"\n  Check them with:\n\n  pocketchange audit-verify {text(args.log)} {text(args.head)} "
          f"--key '{text(key)}'\n\n  A key from the gateway you are checking proves little. "
          "Compare it with one you already had.\n")
    return OK


def verify(args: argparse.Namespace) -> int:
    try:
        lines = Path(args.log).read_bytes().splitlines()
        since = Path(args.since).read_text() if args.since else None
        report = audit_verify.verify_log(lines, Path(args.head).read_text(), args.key, since)
    except (audit_verify.Untrustworthy, OSError, UnicodeDecodeError) as exc:
        raise Failed(REFUSED, f"this does not hold: {exc}") from exc
    print(f"\n  {report.entries} entries, exactly the ones this head was signed over.")
    if report.unsigned:
        print(f"  {report.unsigned} more after it, which nothing vouches for yet.")
    if report.since:
        print(f"  They begin with the same {report.since.size} entries as the head you kept.")
    else:
        print("  Whether the log was ever rewritten takes an older head you kept: --since")
    print()
    return OK


def vectors(args: argparse.Namespace) -> int:
    from eval.vectors import report

    print(report())
    return OK


# --- watching ------------------------------------------------------------------
#
# The funnel emits an event per node per transition and this tails them, indenting
# by depth so the tree draws itself as it is built.

GLYPH = {
    "spawned": ("·", ""), "granted": ("⊢", "\033[36m"), "decomposed": ("┬", "\033[36m"),
    "searching": ("⌕", "\033[35m"), "paying": ("→", ""), "allowed": ("✓", "\033[32m"),
    "settled": ("✓", "\033[32m"), "denied": ("✗", "\033[31m"), "escalated": ("!", "\033[33m"),
    "bound_hit": ("■", "\033[33m"),
}
RESET, DIM = "\033[0m", "\033[2m"


def _line(event: Any) -> str:
    """One event. Anybody running a funnel can send one, so nothing is assumed."""
    event = event if isinstance(event, dict) else {}
    detail = event.get("detail") if isinstance(event.get("detail"), dict) else {}
    kind = str(event.get("kind"))
    glyph, colour = GLYPH.get(kind, ("?", ""))
    depth = event.get("depth") if type(event.get("depth")) is int else 0
    # A bound that ended the recursion normally is not a fault, and colouring it
    # like one trains a reader to ignore the ones that are.
    if kind == "bound_hit" and not detail.get("fault"):
        colour = DIM
    say: dict[str, Callable[[], Any]] = {
        "granted": lambda: f"{rupees(detail.get('budget_paise'))}  {detail.get('tools', '')}",
        "decomposed": lambda: f"into {detail.get('children')}, {rupees(detail.get('allocated'))} given out",
        "spawned": lambda: detail.get("description", "") if not detail.get("supplier")
        else f"{detail.get('description', '')}  from {detail['supplier']}",
        "paying": lambda: rupees(detail.get("amount_paise")),
        "denied": lambda: detail.get("reason", ""), "bound_hit": lambda: detail.get("reason", ""),
        "escalated": lambda: detail.get("reason", ""), "settled": lambda: detail.get("result", ""),
    }
    note = text(say.get(kind, lambda: "")(), 80)
    at = _here(event.get("at"))
    return (f"{DIM}{f'{at:%H:%M:%S}' if at else '':<8}{RESET} {'  ' * min(max(depth, 0), 12)}"
            f"{colour}{glyph}{RESET} {text(event.get('node_id', '?'), 24):<18} "
            f"{colour}{text(kind, 11):<11}{RESET} {note}")


def watch(args: argparse.Namespace) -> int:
    """Tail the gateway's event stream until interrupted."""
    headers = _headers(args.url)
    print(f"\n  watching {text(args.url)}. Ctrl-C stops watching, not the run.\n")
    try:
        with _client(args.url, timeout=None) as client:
            with client.stream("GET", "/stream", headers=headers,
                               params={"replay": not args.no_replay}) as response:
                if response.status_code != 200:
                    response.read()
                    raise _refusal(response, headers)
                for raw in response.iter_lines():
                    if raw.startswith("data: "):          # not a comment or an event: line
                        try:
                            print(_line(json.loads(raw[6:])))
                        except ValueError:
                            continue
    except httpx.HTTPError as exc:
        raise Failed(NOBODY_THERE, f"no gateway at {text(args.url)}") from exc
    except KeyboardInterrupt:
        print("\n  stopped.\n")
    return OK


# --- this machine --------------------------------------------------------------


def serve(args: argparse.Namespace) -> int:
    """Run the gateway, with everything it needs to be useful already there.

    Started bare it forgot every mandate when it stopped, and had no operator, so
    nobody could sign one. Whatever is already set is left as it is.
    """
    import uvicorn

    from . import config

    config.load()
    folder = keys._folder(None)
    if args.forget:
        os.environ["POCKETCHANGE_STORE"] = "memory"
        os.environ["POCKETCHANGE_EPHEMERAL_KEYS"] = "1"
    elif not os.environ.get("POCKETCHANGE_STORE") and not os.environ.get("GOOGLE_CLOUD_PROJECT"):
        os.environ["POCKETCHANGE_STORE"] = f"sqlite:{folder / 'gateway.db'}"

    signs_in = "with the credential you set"
    if not _from_environment() and not os.environ.get("POCKETCHANGE_OPERATORS"):
        token, where = secrets.token_urlsafe(24), folder / CREDENTIAL_FILE
        if args.forget:
            signs_in = f"with  {token}"
        elif where.exists():
            token, signs_in = where.read_text().strip(), f"with the credential in {where}"
        else:
            keys._write_private(where, token.encode() + b"\n", replace=False)
            signs_in = f"with  {token}\n             (shown this once, and kept in {where})"
        os.environ["POCKETCHANGE_OPERATOR_TOKEN"] = token

    if args.host in THIS_MACHINE:
        # A page on another site can point its own name at this machine.
        os.environ.setdefault("POCKETCHANGE_HOSTS", "localhost,127.0.0.1,[::1]")
    else:
        _complain("This machine's other addresses can reach it now. It speaks plain http, so put "
                  "something that speaks https in front, or the credential can be read on the way.")
    print(f"\n  Pocket Change  http://{'localhost' if args.host in THIS_MACHINE else args.host}:{args.port}"
          f"\n  books          {os.environ['POCKETCHANGE_STORE'] if os.environ.get('POCKETCHANGE_STORE') else 'firestore'}"
          f"\n  sign in        {signs_in}\n", flush=True)
    uvicorn.run("pocketchange.gateway:app", host=args.host, port=args.port,
                server_header=False, timeout_graceful_shutdown=5)
    return OK


def mcp(args: argparse.Namespace) -> int:
    try:
        from .mcp_server import main as serve_mcp
    except ImportError as exc:
        raise Failed(REFUSED, "this needs one more package: pip install -e '.[mcp]' in the checkout") from exc
    serve_mcp()
    return OK


def manage_keys(args: argparse.Namespace) -> int:
    return new_key(args) if args.action == "new" else rotate_keys(args)


def new_key(args: argparse.Namespace) -> int:
    """For whoever a token is made out to. The private half never leaves the file."""
    if not args.file:
        raise Failed(REFUSED, "say where to keep it: pocketchange keys new FILE")
    pair, where = KeyPair(), Path(args.file).expanduser()
    try:
        keys._write_private(where, bytes(pair.private_key.to_bytes()).hex().encode() + b"\n",
                            replace=False)
    except FileExistsError as exc:
        raise Failed(REFUSED, f"{text(where)} is already there, and was left alone") from exc
    _complain(f"the private half is in {text(where)}. Nobody else needs it. The public half, for "
              "`pocketchange sign --key`, is:")
    print(holder.public(pair).hex())
    return OK


def rotate_keys(args: argparse.Namespace) -> int:
    if os.environ.get("POCKETCHANGE_ROOT_KEY", "").strip():
        raise Failed(REFUSED, "the root key comes from POCKETCHANGE_ROOT_KEY, so it is changed in "
                              "the secret store that sets it")
    if args.now and not args.yes:
        if not _typing():
            raise Failed(REFUSED, "this cancels every mandate there is. Add --yes to do it")
        if not _sure("This cancels every mandate signed so far. Do it?"):
            print("\n  nothing was changed.\n")
            return REFUSED
    ring = keys.rotate(drop_old=args.now)
    print(f"\n  the new root key is {ring.key_id:08x}. Restart the gateway to sign with it.")
    print("  Every mandate signed before is cancelled.\n" if args.now else
          "  Mandates signed with the old one stay good until they expire, a day at most.\n")
    return OK


def one_more_operator(args: argparse.Namespace) -> int:
    """A credential of their own, so that the audit can say who decided."""
    token = secrets.token_urlsafe(24)
    print(token)
    _complain(f"That is for {args.name}, and it is not shown again. The gateway gets only its hash. "
              "Add this to POCKETCHANGE_OPERATORS, with a comma between people:")
    print(f"{args.name}:{access.hash_credential(token)}")
    return OK


def _person(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,60}", name):
        raise argparse.ArgumentTypeError("letters, digits, dot, dash and underscore")
    return name


# --- the command itself --------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pocketchange", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default=os.environ.get("POCKETCHANGE_URL") or DEFAULT_URL,
                        help=f"the gateway (default {DEFAULT_URL})")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    def add(name: str, does: Callable[[argparse.Namespace], int], about: str) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=about, description=about)
        command.set_defaults(does=does)
        return command

    c = add("serve", serve, "run a gateway on this machine")
    c.add_argument("--host", default="127.0.0.1")
    c.add_argument("--port", type=int, default=8080)
    c.add_argument("--forget", action="store_true",
                   help="keep nothing: no books, no keys, a new credential each time")

    c = add("sign", sign, "give an agent a spending limit, and print its token")
    c.add_argument("--rupees", type=_paise, required=True, metavar="AMOUNT")
    c.add_argument("--for", dest="purpose", required=True, metavar="WHAT",
                   help="in your words. Payments are judged against it")
    c.add_argument("--to", action="append", metavar="SUPPLIER",
                   help="the only ones that may be paid. Can be given more than once")
    c.add_argument("--ask-above", type=_paise, metavar="AMOUNT", help="ask a person from here on")
    c.add_argument("--hours", type=float, default=1.0, help="how long it lives (default 1, most 24)")
    c.add_argument("--depth", type=int, default=3, help="how often it can be handed on (default 3)")
    c.add_argument("--key", metavar="HEX", help="make it out to this public key, so a copy is no use")

    add("approvals", approvals, "what is waiting for a decision")
    c = add("approve", decide, "look at a waiting payment and let it through")
    c.add_argument("id")
    c.add_argument("note", nargs="*")
    c.add_argument("--yes", action="store_true", help="do not ask")
    c = add("deny", decide, "refuse a waiting payment")
    c.add_argument("id")
    c.add_argument("note", nargs="*")

    c = add("mandate", mandate, "what a mandate has spent and has left")
    c.add_argument("id")
    c = add("stop", stop, "withdraw a mandate, or stop everything")
    what = c.add_mutually_exclusive_group(required=True)
    what.add_argument("id", nargs="?", metavar="ID")
    what.add_argument("--everything", action="store_true")
    c.add_argument("--why", required=True)
    add("start", start, "let payments through again after stop --everything")
    c = add("unsettled", unsettled, "payments the rail never answered about")
    c.add_argument("--ask", action="store_true", help="ask it now")

    c = add("audit", audit, "the trail, refusals included")
    c.add_argument("--last", type=int, default=40, metavar="N")
    c.add_argument("--all", action="store_true")
    c = add("audit-save", audit_save, "save the trail and its signed head")
    c.add_argument("log")
    c.add_argument("head")
    c = add("audit-verify", verify, "check a saved trail without asking any gateway")
    c.add_argument("log")
    c.add_argument("head")
    c.add_argument("--key", required=True, help="the log's public key, name+id+key")
    c.add_argument("--since", metavar="HEAD", help="an older head you kept")

    c = add("watch", watch, "a run, as it happens")
    c.add_argument("--no-replay", action="store_true", help="only what happens from now on")
    add("mcp", mcp, "the two tools an agent needs, over MCP (see docs/agents.md)")
    c = add("keys", manage_keys, "a key pair for an agent, or a new root key for the gateway")
    c.add_argument("action", choices=["new", "rotate"])
    c.add_argument("file", nargs="?", help="new: where to keep the private half")
    c.add_argument("--now", action="store_true", help="rotate: stop honouring the old one at once")
    c.add_argument("--yes", action="store_true", help="do not ask")
    c = add("operator", one_more_operator, "a credential for one more person")
    c.add_argument("name", type=_person)
    add("vectors", vectors, "the register of known attacks")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return OK
    try:
        return args.does(args)
    except Failed as exc:
        _complain(str(exc))
        return exc.code


if __name__ == "__main__":
    raise SystemExit(main())
