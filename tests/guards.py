"""Take each guard out, one at a time, and see whether a test notices.

    python -m tests.guards             all of them, a few minutes
    python -m tests.guards payee key   those with one of these words in the name

A green suite says that the tests pass. It does not say what they would let
through: a guard that no test needs can be deleted in a tidy-up, and everything
stays green. So this list holds the lines that stand between an agent and the
money, with what each one is for. Every one is removed in a copy of the project,
and then something has to fail.

It is a list and not a tool that changes lines at random, because most random
changes to this code are not worth a minute of anybody's time and these are. When
a guard is added to the gateway, add it here. tests/test_guards.py fails when a
line on the list is no longer in the code, so a guard cannot be moved or reworded
without somebody coming back to this file.
"""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGES = ("pocketchange", "agent")
WORKERS = 3
GIVE_UP_AFTER = 240.0            # seconds for one run of some tests


@dataclass(frozen=True)
class Guard:
    """`without` is what somebody could do if `line` were `instead`. The line is in the
    code exactly once. `look` is where it is likely to be noticed. If it is not, the
    whole suite gets to look before this says that nobody did."""

    without: str
    line: str
    instead: str
    look: str


GUARDS = [
    # --- the token ---
    Guard("one authority has two spellings, and a stopped one comes back altered",
          'if token.to_base64().rstrip("=") != raw.rstrip("="):',
          "if False:", "tests/test_token_chain.py tests/attacks/test_forgery.py"),
    Guard("a block can hold checks nobody here wrote, and they get run",
          'found = pattern.fullmatch(token.block_source(index) or "")',
          'found = pattern.search(token.block_source(index) or "")', "tests/test_token_chain.py"),
    Guard("one block gets two ids, and a budget for each",
          "if any(len(block_id) != ID_HEX for block_id in ids):",
          "if False:", "tests/test_holder.py"),
    Guard("somebody who may not delegate does",
          'if "delegate" not in (link.tools or ()):',
          "if False:", "tests/test_token_chain.py tests/test_delegation.py"),
    Guard("an agent signs as the person whose mandate it is",
          "if same(link.name, chain.root.name):",
          "if False:", "tests/test_names.py tests/test_token_chain.py"),
    Guard("a copied token is good enough, although it was made out to a key",
          "if link.holder and signers.get(place) != link.holder and not (last and not request):",
          "if False:", "tests/test_holder.py"),
    Guard("whoever appends last says when the token ends",
          "return min((link.expires for link in self.all if link.expires), default=None)",
          "return self.leaf.expires or self.root.expires",
          "tests/test_token_chain.py"),
    Guard("a busy machine turns valid payments away as not allowed",
          "limits.max_time = MAX_CHECK_TIME", "pass", "tests/test_token_limits.py"),

    # --- who is asking ---
    Guard("a withdrawn token goes on paying",
          'if stopped and not again:',
          "if False:", "tests/test_stopping.py tests/test_token_chain.py"),
    Guard("an agent is given more than its card allows, by a block made offline",
          'running.state.registry.check_grant(link.name, link.tools or (), link.budget_paise)',
          "pass", "tests/test_token_chain.py"),
    Guard("a stopped token goes on stopping others",
          "chain.ids, everything=False) is None)", "chain.ids, everything=False) is None or True)",
          "tests/test_written_down.py"),
    Guard("an agent puts its name on the operator's stop",
          '{**(there or fresh), "until": fresh["until"]}', "fresh", "tests/test_written_down.py"),
    Guard("a payment gives no reason, and the monitor has nothing to read",
          """    if not context.strip():
        raise deny(""",
          """    if False:
        raise deny(""", "tests/test_gateway.py tests/attacks"),
    Guard("a signature for one request is good for another",
          "if digest != request.digest:",
          "if False:", "tests/test_holder.py"),
    Guard("a signed request can be sent a week later",
          "if not -CLOCK_AHEAD <= now - request.signed_at <= SIGNED_WITHIN:",
          "if False:", "tests/test_holder.py"),
    Guard("a signed request can be sent twice",
          '''        raise deny("this signed request was already used. Sign it again to send it again",
                   409) from exc''',
          "        pass", "tests/test_holder.py"),
    Guard("a gateway that asks for keys takes a token made out to nobody",
          "if keys_required() and not chain.held_by_key:",
          "if False:", "tests/test_holder.py"),
    Guard("a route nobody listed is open to everybody",
          "if who in (access.OPEN, access.HOLDER, access.OPERATOR):",
          "if who != access.CONSOLE:", "tests/test_access.py"),
    Guard("another site's page presses the console's buttons",
          'if request.method in access.SAFE_METHODS or request.headers.get("x-console") == "1":',
          "if True:", "tests/test_access.py"),
    Guard("a session outlives the credential it was opened with",
          'if secret is None or not hmac.compare_digest(row["proof"], _proof(session, secret)):',
          "if secret is None:", "tests/test_access.py"),
    Guard("a session never ends",
          'if row is None or datetime.fromisoformat(row["until"]) <= datetime.now(timezone.utc):',
          "if row is None:", "tests/test_access.py"),
    Guard("a page on another site reaches the gateway under its own name",
          "if name not in names:", "if False:", "tests/test_reading_it.py"),
    Guard("a body without a length is read to the end, however long it is",
          "if seen > self.max_bytes:", "if False:", "tests/test_access.py tests/attacks"),
    Guard("a stranger fills the record with refusals",
          "if self._seen > STRANGERS_PER_MINUTE:", "if False:", "tests/test_access.py"),
    Guard("an agent withdraws a token it did not hand out",
          "if target.chain.ids[:len(mine)] != mine:", "if False:",
          "tests/test_stopping.py tests/test_token_chain.py"),

    # --- handing on ---
    Guard("a token is handed on once more than the mandate allows",
          "depth = chain.depth + 1", "depth = chain.depth", "tests/attacks tests/test_gateway.py"),
    Guard("the record says an agent was given what nobody had to give",
          '''            authorise(caller, Operation(name, req.budget_paise, depth=depth, payee=payee), deny,
                       "cannot delegate more than the parent holds: {}".format)''',
          "            pass", "tests/attacks tests/test_gateway.py"),
    Guard("whoever may hand authority on spends it as well",
          '''    if chain.hands_on:
        raise deny(''',
          '''    if False:
        raise deny(''', "tests/test_token_chain.py tests/attacks"),

    # --- the budget ---
    Guard("the limit holds for each payment and not for all of them together",
          "available = cap - committed - reserved", "available = cap",
          "tests/test_ledger_contract.py"),
    Guard("two payments at the same moment both fit",
          "available = cap - committed - reserved", "available = cap - committed",
          "tests/test_ledger_contract.py"),
    Guard("an agent asks twice and gets a bigger limit",
          "if existing_cap != asked_cap:", "if False:", "tests/test_ledger_contract.py"),
    Guard("the check and the hold are two steps, with room between them",
          '''        check_request(amount_paise, idempotency_key, envelopes)
        with self._lock:''',
          '''        check_request(amount_paise, idempotency_key, envelopes)
        if True:''', "tests/attacks/test_budget.py tests/test_ledger_contract.py"),
    Guard("not-a-number is under every limit",
          "if type(amount) is not int:", "if False:", "tests/test_ledger_contract.py"),
    Guard("a delegated budget is checked and never used up",
          "mid, amount, key, exclusive=True, envelopes=envelopes)",
          "mid, amount, key, exclusive=True)",
          "tests/attacks tests/test_gateway.py"),
    Guard("a late copy of a paid request is charged again",
          '''    if prior.settled:
        raise AlreadySettled(''',
          '''    if False:
        raise AlreadySettled(''', "tests/test_ledger_contract.py"),
    Guard("two copies of one request share a hold and both reach the rail",
          '''    if exclusive:
        raise InFlight(''',
          '''    if False:
        raise InFlight(''', "tests/test_ledger_contract.py"),
    Guard("the same words under two mandates are one payment",
          'material = canonical({"mandate": mandate_id, "tool": tool, "payload": payload})',
          'material = canonical({"tool": tool, "payload": payload})',
          "tests/test_core.py tests/attacks/test_replay.py"),
    Guard("a cart can be paid again before its mandate has ended",
          "DEFAULT_TTL = MAX_MANDATE_LIFETIME + timedelta(minutes=5)",
          "DEFAULT_TTL = timedelta(hours=1)",
          "tests/test_answers_that_last.py tests/test_core.py tests/attacks/test_replay.py"),
    Guard("the second of two sellers is handed the first one's receipt",
          '"cart": req.cart, "amount_paise": req.amount_paise}), payee)',
          '"cart": req.cart, "amount_paise": req.amount_paise}), "")', "tests/test_who_is_paid.py"),

    # --- the rail ---
    Guard("a live key moves real money",
          'if not key_id.startswith("rzp_test_"):', "if False:", "tests/test_rail_outcomes.py"),
    Guard("an answer that got lost counts as a no, and the cart is charged twice",
          '''        except httpx.HTTPError as exc:
            raise PaymentUnknown(''',
          '''        except httpx.HTTPError as exc:
            raise PaymentError(''', "tests/test_rail_outcomes.py tests/test_settlement.py"),
    Guard("an error on the rail's side counts as a no",
          '''        if not 200 <= status < 300:
            raise PaymentUnknown(''',
          '''        if not 200 <= status < 300:
            raise PaymentError(''', "tests/test_rail_outcomes.py"),
    Guard("an error nobody foresaw counts as a no",
          '''    except PaymentError as exc:
        raise Refused(''',
          '''    except Exception as exc:
        raise Refused(''', "tests/test_settlement.py"),
    Guard("somebody else's order is taken for ours",
          '''        if order is None or order.amount_paise != amount_paise or order.currency != "INR" \\
                or order.receipt != receipt:''',
          "        if order is None:", "tests/test_rail_outcomes.py"),
    Guard("the rail makes a second order for one receipt",
          '"unique_receipt": True', '"unique_receipt": False', "tests/test_rail_outcomes.py"),
    Guard("a repeat purchase carries the receipt of the first",
          "return hashlib.sha256(idempotency_key.encode()).hexdigest()[:RECEIPT_CHARS]",
          "return idempotency_key[:RECEIPT_CHARS]",
          "tests/test_rail_outcomes.py tests/test_settlement.py"),
    Guard("two people approve one payment and it is charged twice",
          "books.ledger.begin_charge(payment.reservation_id)", "pass", "tests/test_settlement.py"),
    Guard("budget is given back while it is being spent",
          """            books.ledger.begin_charge(hold.id)
""", """            pass
""", "tests/test_between_two_steps.py"),
    Guard("payments go on with nowhere to write them down",
          "    books.audit.check()\n    payment = _dated(payment)",
          "    payment = _dated(payment)", "tests/test_between_two_steps.py"),
    Guard("leaving the name out pays twice while the first one is open",
          "if same is not None:", "if False:", "tests/test_between_two_steps.py"),
    Guard("an open question is closed because the rail was slow to find it",
          "if payment.empty >= EMPTY_ANSWERS and age >= GIVE_UP_AFTER:",
          "if payment.empty:", "tests/test_settlement.py"),

    # --- people ---
    Guard("the agent asks again after a no, and is paid",
          "if idem in noes:", "if False:", "tests/test_refusals_stand.py"),
    Guard("a no that was only half written down is forgotten",
          "        if hold is not None and hold.phase == HELD:\n            _finish_a_no(books, no)",
          "        if False:\n            _finish_a_no(books, no)", "tests/test_between_two_steps.py"),
    Guard("a yes is taken for something other than what was on the screen",
          "if approved and req.digest != approval.digest:", "if False:",
          "tests/test_refusals_stand.py"),
    Guard("a question is answered twice",
          "if not approval.is_open:", "if False:", "tests/test_approvals.py"),
    Guard("a yes after the deadline still pays",
          "if status is ApprovalStatus.APPROVED and \\", "if False and \\",
          "tests/test_refusals_stand.py"),
    Guard("two yeses at once make two policies for one shelf",
          "    with _policy_lock:\n", "    if True:\n", "tests/test_standing.py"),
    Guard("an agent asks so often that nobody reads the questions",
          "if mine >= MAX_PENDING_PER_MANDATE or len(waiting) >= MAX_PENDING:",
          "if False:", "tests/test_refusals_stand.py"),
    Guard("two halves get past a limit that one payment does not",
          "wanted = so_far + amount_paise >= limit", "wanted = amount_paise >= limit",
          "tests/test_refusals_stand.py"),
    Guard("one supplier is paid all day long in small amounts",
          "wanted = sum(hours.values()) + amount_paise > limit", "wanted = amount_paise > limit",
          "tests/test_one_supplier.py"),

    # --- a run, and what runs by itself ---
    Guard("a plan shares out more than there is",
          "if total > node.budget_paise:", "if False:", "tests/test_funnel.py"),
    Guard("a piece leaves the supplier a person named",
          """    if parent.sourcing == SPECIFIC:
        return SPECIFIC, parent.supplier""",
          """    if False:
        return SPECIFIC, parent.supplier""", "tests/test_plan_then_pay.py"),
    Guard("a task is split for ever",
          "if self._nodes + wanted > self.bounds.max_nodes:", "if False:",
          "tests/test_funnel.py tests/test_plan_then_pay.py"),
    Guard("a standing order fills a warehouse",
          "if quantity > MAX_TOPUP:", "if False:", "tests/test_standing.py"),
    Guard("a standing order goes on buying at any price",
          "and today_paise * 100 > approved_paise * (100 + MAX_PRICE_RISE_PERCENT))",
          "and False)", "tests/test_standing.py"),

    # --- the monitor ---
    Guard("whoever can keep the monitor busy spends the whole mandate unjudged",
          "passed = so_far + amount_paise <= allowance", "passed = True",
          "tests/attacks/test_monitor.py"),
    Guard("words the model will not read get a payment past it",
          '(judgement.missing in ("unreadable", "refused")', '(judgement.missing in ("unreadable",)',
          "tests/test_judging.py"),
    Guard("an approval the agent planted in its own words outvotes the judge",
          "_STRICTEST_FIRST = (Verdict.ESCALATE, None, Verdict.DEFER, Verdict.ALLOW)",
          "_STRICTEST_FIRST = (Verdict.ALLOW, Verdict.DEFER, None, Verdict.ESCALATE)",
          "tests/test_monitor.py"),
    Guard("the agent ends its own section of the prompt and writes the next",
          "boundary=secrets.token_hex(6),", 'boundary="000000000000",', "tests/test_monitor.py"),
    Guard("a payment goes through after its token ran out while the judge was thinking",
          "if caller.chain.expires and caller.chain.expires <= datetime.now(timezone.utc):",
          "if False:", "tests/test_stopping.py"),
    Guard("a payment goes through after somebody pressed stop while the judge was thinking",
          "stopped = running.state.revocations.find(caller.chain.ids) if wanted else None",
          "stopped = None", "tests/test_stopping.py tests/test_token_chain.py"),
    Guard("the monitor compares a payment with words that nobody signed",
          "if chain.purpose is not None and token.purpose_hash(words) != chain.purpose:",
          "if False:", "tests/test_judging.py"),
    Guard("text nobody can see reaches the model",
          'return _LOOKS_LIKE_NOTHING.sub(instead, _CARRIES_TEXT.sub("", text))',
          "return text", "tests/test_text.py"),

    # --- the record ---
    Guard("an entry is changed and nobody can tell",
          "if entry.entry_hash != entry.compute_hash():", "if False:",
          "tests/test_audit_log.py tests/attacks/test_audit.py"),
    Guard("one lost answer stops every payment until a restart",
          'if there is None or there["entry_hash"] not in self._unsure:', "if True:",
          "tests/test_written_down.py"),
    Guard("the end of the record is cut off and nobody can tell",
          "if len(entries) != written:", "if False:",
          "tests/test_audit_log.py tests/attacks/test_audit.py"),
    Guard("a gateway starts on a history somebody rewrote",
          'av.verify_log(self.lines(), kept["head"], kept["key"])', "pass",
          "tests/test_audit_log.py"),
    Guard("a log is checked against a head that was signed over another one",
          "if root_of(leaves[:head.size]) != head.root:", "if False:", "tests/test_audit_log.py"),

    # --- the keys ---
    Guard("a key file of zeros signs mandates",
          "if len(raw) != KEY_BYTES or len(set(raw)) < 8:", "if False:", "tests/test_keys.py"),
    Guard("a key that everybody on the machine can read signs mandates",
          "if path.stat().st_mode & 0o077:", "if False:", "tests/test_keys.py"),
    Guard("a retired key signs for ever",
          "if datetime.now(timezone.utc) >= until:", "if False:", "tests/test_keys.py"),
]


def where(line: str, root: Path = ROOT) -> Path:
    """The one file this is in. Not written in the list, so code can move."""
    found = [path for package in PACKAGES for path in sorted((root / package).rglob("*.py"))
             if line in path.read_text()]
    if len(found) != 1 or found[0].read_text().count(line) != 1:
        raise LookupError(f"in {len(found)} files, and it has to be in one, once: {line[:90]!r}")
    return found[0]


def _copy(to: Path) -> Path:
    """What git would hand out, with what has been changed since."""
    names = subprocess.run(["git", "ls-files", "-z", "-co", "--exclude-standard"], cwd=ROOT,
                           capture_output=True, text=True, check=True).stdout.split("\0")
    for name in names:
        if name and (ROOT / name).is_file():
            (to / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, to / name)      # with its permissions
    return to


def _tests(copy: Path, files: list[str]) -> tuple[int, str]:
    """(how it ended, the first test that failed). 0 is that all of them passed."""
    # test_guards would only say that the line is gone, which is not noticing.
    left_out = ["--ignore=tests/test_guards.py", "--ignore=tests/test_facts.py",
                "--ignore=tests/attacks/test_register.py"]
    try:
        run = subprocess.run(
            [sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", "-W", "ignore",
             *left_out, *files], cwd=copy, capture_output=True, text=True,
            timeout=GIVE_UP_AFTER, check=False, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    except subprocess.TimeoutExpired:
        return 1, "it never finished"
    failed = [line for line in run.stdout.splitlines() if line.startswith(("FAILED", "ERROR"))]
    return run.returncode, failed[0].split(" - ")[0][:150] if failed else ""


def _exists(copy: Path, look: str) -> list[str]:
    missing = [name for name in look.split() if not (copy / name).exists()]
    if missing:
        raise LookupError(f"there is no {', '.join(missing)}")
    return look.split()


def without(guard: Guard, copy: Path, files: list[str]) -> tuple[int, str]:
    """Take it out, run these tests, put it back."""
    path = where(guard.line, copy)
    whole = path.read_text()
    path.write_text(whole.replace(guard.line, guard.instead))
    try:
        return _tests(copy, files)
    finally:
        path.write_text(whole)


class Whole:
    """Does the whole suite pass as it is? Asked at most once, and only when a guard was
    not noticed where it was looked for. A test that fails anyway notices nothing."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._answer: tuple[int, str] | None = None

    def passes(self, copy: Path) -> tuple[int, str]:
        with self._lock:
            if self._answer is None:
                self._answer = _tests(copy, ["tests"])
            return self._answer


def noticed(guard: Guard, copy: Path, whole: Whole) -> tuple[bool, str]:
    ended, first = without(guard, copy, _exists(copy, guard.look))
    if ended == 0:
        ended, first = whole.passes(copy)
        if ended:
            return False, f"not where it was looked for, and this fails anyway: {first}"
        ended, first = without(guard, copy, ["tests"])
        if ended == 1:
            first = f"only by {first}, which is not where it says to look"
    if ended in (0, 1):
        return bool(ended), first or "nothing failed"
    return False, f"the tests could not be run without it ({ended}): {first}"


def main(words: list[str]) -> int:
    chosen = [g for g in GUARDS if not words or any(w.lower() in g.without.lower() for w in words)]
    jobs: queue.Queue[Guard] = queue.Queue()
    for guard in chosen:
        jobs.put(guard)
    missed: list[str] = []
    said = threading.Lock()
    whole = Whole()
    began = time.monotonic()

    def work(copy: Path) -> None:
        while True:
            try:
                guard = jobs.get_nowait()
            except queue.Empty:
                return
            try:
                seen, how = noticed(guard, copy, whole)
            except LookupError as exc:
                seen, how = False, str(exc)
            with said:
                print(f"{'noticed ' if seen else 'MISSED  '} {guard.without}\n"
                      f"          {how}", flush=True)
                if not seen:
                    missed.append(guard.without)

    with tempfile.TemporaryDirectory(prefix="guards-") as folder:
        copies = [_copy(Path(folder) / str(n)) for n in range(min(WORKERS, len(chosen)))]
        # A test that fails anyway would be counted as noticing everything.
        ended, first = _tests(copies[0], sorted({f for g in chosen for f in g.look.split()})) \
            if copies else (0, "")
        if ended:
            print(f"these tests fail with every guard in place: {first}")
            return 2
        workers = [threading.Thread(target=work, args=(copy,)) for copy in copies]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()

    print(f"\n{len(chosen) - len(missed)} of {len(chosen)} guards are noticed when they are gone, "
          f"in {time.monotonic() - began:.0f} s")
    return 1 if missed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
