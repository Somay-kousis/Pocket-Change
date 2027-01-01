# Threat model

What Pocket Change protects, from whom, and where it stops.

Every row under "What holds" names a test. `tests/test_docs.py` fails when one of
those tests no longer exists.

## What is protected

- **The limit.** Nothing signed by a person for ₹5,000 can become ₹5,001, however many
  agents it is split between.
- **The credential.** The payment key is in the gateway's process and nowhere else.
- **The record.** What was paid, refused and asked is written down in a way that shows if
  somebody changed it.

## Who is against us

| | What they have | What they want |
|---|---|---|
| **The agent** | A real token, and full control over what it sends | More money than it was given, or money to somebody else |
| **The seller** | Pages, listings, reviews, its own name | To be paid, or to have a rival look bad |
| **The network** | Nothing but access to the port | Anything at all |

The agent is assumed to be compromised. That is not a worst case, it is the starting point.

**Trusted:** the gateway's process, the machine it runs on, its store, its keys, the people
with an operator credential, and the payment provider's answers when it gives one. If one of
these is against you, this project does not help.

## What holds with every model against us

These are signatures, comparisons and one database transaction. No model takes part.

| | How | Test |
|---|---|---|
| A token can only be narrowed | Each delegation is a signed block, and every check in every block has to pass | `tests/test_vectors.py::test_m2a_authority_cannot_be_widened` |
| A block holds only what we write | It is read strictly before it is evaluated. Anything else in it is refused, unread | `tests/test_token_chain.py::test_any_other_block_is_refused` |
| One limit over the whole tree | One hold in the ledger covers the mandate and every delegated budget, or none of them | `tests/test_ledger_contract.py::test_a_level_that_cannot_cover_it_refuses_the_whole_hold` |
| Racing does not help | The check and the hold are one step, in memory, SQLite and Firestore | `tests/test_ledger_contract.py::test_a_second_payer_cannot_look_while_the_first_is_deciding` |
| Only named suppliers, if you name them | The list is in the signed token. A child can drop one and never add one | `tests/test_token_chain.py::test_a_child_can_drop_a_payee_and_never_add_one` |
| A copied token is no use, if it is made out to a key | Each request is signed by that key, for this request, once, within two minutes | `tests/test_holder.py::test_a_stolen_token_cannot_be_spent` |
| The same payment twice is one order | The key covers the cart, the amount and who is paid, and no caller chooses it | `tests/test_who_is_paid.py::test_each_of_them_is_still_paid_once` |
| A lost answer does not free the budget | Asked and not answered is its own state. It is looked up until somebody knows | `tests/test_settlement.py::test_a_process_killed_while_asking_picks_up_where_it_was` |
| Stopping is immediate | Asked of the store on every payment, and again after a model has taken its time | `tests/test_stopping.py::test_a_payment_being_judged_when_it_is_stopped_is_not_made` |
| A no stays a no | The same payment is not asked about again. Three of them stop the mandate | `tests/test_refusals_stand.py::test_the_same_payment_does_not_come_back` |
| A record that shows if it was changed | Every entry is hashed into a signed head, and each receipt carries the head of its moment | `tests/test_audit_log.py::test_rewriting_everything_with_the_real_key_needs_a_head_you_kept` |
| The agent never decides for a person | Approving needs a credential the agent does not have, and a digest of what was on the screen | `tests/attacks/test_approvals.py::test_agent_cannot_release_its_own_held_payment` |

## What is only judgement

Two models can look at what is about to happen. **The monitor** reads a payment beside the
purpose a person signed. **The critic** reads a plan before any authority is made from it.
The monitor can ask for less or for a person, and the critic can refuse a
plan. Neither can allow something the rules refuse. Both are off until there is a model key. Until
then nobody judges, nothing waits for that reason, and every payment says so.

They are models, so they can be wrong, slow, absent or talked to:

- The agent's words reach them marked as the agent's, in a section with an ending the agent
  cannot guess. That makes it harder to talk to them. It does not make it impossible:
  attacks written with marking in mind get past it more than nine times in ten
  ([arXiv:2510.09023](https://arxiv.org/abs/2510.09023)).
- When the monitor does not answer, a tenth of each mandate may go through unjudged, and the
  rest waits for a person. `POCKETCHANGE_UNJUDGED_SHARE` changes the tenth. Every payment
  says whether anybody judged it.
- How often the monitor is right has been measured on twelve cases, which is too few to call
  a rate.

## What a person is asked

People approve more and read less with every question, so there are few of them: at most five
waiting for one mandate and fifty in all, each open for fifteen minutes or until the mandate
ends (an hour for a standing policy). The card says who gets paid and how much first, then what we know of them, what was
authorised, what is being bought and what is left. What the monitor thinks and what the agent
claims come last, under their own names.

## When something breaks

| What | What happens |
|---|---|
| The rail does not answer | The budget stays held. The order is looked for after 1, 2, 5, 15, 30 and 60 minutes, and only given up after an hour and three clear answers that it does not exist |
| The gateway dies in the middle | The next start finds the note it left and finishes, or finds out |
| The ledger or the store is away | 503, and nothing is paid |
| The audit cannot be written | Nothing new is paid: that is asked before the rail is. Money that already moved is written down as soon as it can be |
| The audit does not match its signed head | The gateway does not start |
| The monitor is away or unreadable | See above |
| The gateway is overloaded | Payments past 64 at once are turned away, so that stopping them still gets through |
| Somebody fills the audit with junk | The first sixty unknown callers a minute are written down. The rest are counted |

## The published lists

### Attacks on financial agents (arXiv:2604.15367, Table III)

Three defended, six partly, one open, two with nothing here to act on. That is our own
reading of their table. `python -m eval.vectors` prints all twelve with what is missing.

### OWASP Top 10 for Agentic Applications (2026)

The names are [OWASP's](https://genai.owasp.org/resource/owasp-top-10-for-agentic-applications-for-2026/),
the last two columns are ours.

| | Here | Missing |
|---|---|---|
| ASI01 Agent Goal Hijack | Who reads pages cannot pay, who pays cannot read pages. The purpose is hashed into the signed token | Nothing notices that an agent's goal changed, only that a payment does not fit |
| ASI02 Tool Misuse and Exploitation | Scope, caps, payees, duplicate checks, a limit on questions | No limit on how often a token is used inside its budget |
| ASI03 Identity and Privilege Abuse | Narrow-only delegation, tokens made out to a key, withdrawal, named operators | Without a key, a token is good for whoever has it. A name in a token is a claim |
| ASI04 Agentic Supply Chain Vulnerabilities | Locked by hash, images by digest, checked on every change | Nobody here reads the source of what is locked |
| ASI05 Unexpected Code Execution (RCE) | No model output is executed. Foreign token blocks are refused before they are evaluated | |
| ASI06 Memory & Context Poisoning | Standing orders are bounded and do nothing until a person approves the rules themselves. Only settled payments count as a supplier's orders | Flags about a supplier do not expire |
| ASI07 Insecure Inter-Agent Communication | Signed chains, one-time signed requests, and a run can only draw its own live view | Agents talk to each other outside this project, and we do not see it |
| ASI08 Cascading Failures | Bounds on the tree of agents, one hold over all budgets, no answer is not a yes | One gateway per store, so one place that can fail |
| ASI09 Human-Agent Trust Exploitation | The card above, few questions, digests | A person can still say yes without reading |
| ASI10 Rogue Agents | Stop one token, one branch or everything. Three refusals stop a mandate | Nothing raises an alarm by itself |

## Not covered

- **Real money.** Live keys are refused. An order here is a request for payment that nobody
  pays, and it counts as spent whether or not anybody does.
- **Whether a price is right.** A cart is not compared with a price list. A merchant that
  signed its carts would fix that, and none of ours does.
- **A cart that is paid for in part.** When the monitor asks for a smaller amount, that is what is
  paid, and the cart stays as the agent wrote it. Whoever delivers has to go by the amount.
- **Who a name belongs to.** The payee is what the agent says, folded to one spelling. Look-alike
  letters from another alphabet are another name. A mandate that lists its suppliers stops that.
- **Whoever may hand on `pay` can hand it to itself.** A broker is refused when it pays, and it
  can make itself a payer. It cannot pass the budget it was given.
  (`tests/attacks/test_broker.py::test_broker_mints_a_payer_for_itself_and_spends`)
- **Two gateways on one store.** The second one stops paying as soon as the first has written
  something. Run one.
- **An agent with your shell.** The operator's credential is a file next to the gateway. Whatever
  can read your files is the operator.
- **A public demo.** Everybody is its operator for reading and starting runs. What it shows,
  visitors can also write to.
- **An outside review.** The signed-request part of the token is our own extension of AIP. Its
  tests were written by the people who designed it.

Found something? See [SECURITY.md](../SECURITY.md).
