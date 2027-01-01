# Security

## What is supported

The latest release, and `main`. Nothing older gets fixes.

There is no version for real money. The gateway takes Razorpay's test keys and refuses any
other.

## Reporting a vulnerability

Use [Report a vulnerability](https://github.com/Somay-kousis/Pocket-Change/security/advisories/new),
which is also a button under the Security tab. Only the owner of this repository sees it.
Please do not open an issue or a pull request for it. If the button is not there, open an
issue that says you have something to report, and nothing about what it is.

Useful in a report: the commit you looked at, what somebody has to have to begin with (a
token, network access, a page the agent reads), the steps, and what it gets them. A failing
test says it best. [tests/attacks](tests/attacks) has over 400 to copy from, and all of them
run offline and without keys. Try things on a gateway of your own and not on one that
belongs to somebody else.

## What to expect

One person looks after this, in their own time.

- An answer within 7 days.
- Within 30 days a fix, or what is in the way of one.
- We agree on a day for disclosure, and it is not later than 90 days after your report.
- The fix comes with a test that fails without it, and your name if you want it there.

There is no bounty.

## What counts

What the gateway promises, and who it assumes is attacking it, is in
[docs/threat-model.md](docs/threat-model.md). Anything that breaks one of those promises
counts. For example:

- Money is spent without a mandate, or past a ceiling: one payment, many at once, or across
  a tree of agents.
- A token can do more than is written in it, or goes on working after it was stopped.
- An agent, a supplier or a stranger gets to do what only the operator may.
- A payment leaves no trace in the audit, or an altered audit passes the check.
- A secret gets out: into an answer, a log, the audit, the console or the image.
- A key that is not a test key is accepted.
- Somebody without a credential can stop the gateway from answering.

## What does not

- What the README lists under [Limitations](README.md#limitations), and what the threat
  model leaves out on purpose. If you think one of those is in the wrong list, say so in an
  ordinary issue.
- The demo token being readable. It ships in a public page.
- What somebody can do who already has the machine, the store, or the root key.
- A hole in Razorpay, Google Cloud or a library we use. Tell them. Tell us as well if the
  way we use it makes it worse.
- The output of a scanner, without a way to make use of what it found.
