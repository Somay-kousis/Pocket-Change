# Running it

For whoever keeps a gateway going: starting one, its settings, backing it up, changing
its keys, stopping it, and finding out what became of a payment.

It works in Razorpay's test mode and refuses any other key. What it makes are orders, and
an order is not a payment.

Two rules explain most of this page.

- **One gateway for one set of books.** The audit is a chain with one end. A second gateway
  on the same store adds to an end that has moved, and everything it tries to write from
  then on is refused.
- **The ledger only ever goes forward.** It is the one place that knows what was spent. An
  older copy of it gives that money back. See [backing up](#backing-up).

## On one machine

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[gcp,agent]"               # without the extras: no Firestore, no models
cp .env.example .env                        # and fill in what you have
pocketchange serve
```

It listens on `localhost:8080`, and says where its books are and how to sign in. Installed
with `-e` it runs from this folder, and finds `.env` and the console here. The wheel of a
release has neither: it reads the environment, and there is only the API.

If nothing says where the books should be, `serve` puts them in a file next to its keys.
Started any other way, without `POCKETCHANGE_STORE`, a gateway forgets everything when it
stops. `GET /status` says which store it uses, whether that survives a restart, and what
else is missing.

The same in a container, which keeps its books and its keys in `/data`:

```bash
docker build -t pocket-change .
docker run -d --name gateway --restart unless-stopped -p 127.0.0.1:8080:8080 \
  -v pocket-change:/data -e RAZORPAY_KEY_ID -e RAZORPAY_KEY_SECRET pocket-change
docker logs gateway                         # the operator token, the first time it starts
docker exec gateway python -m pocketchange.cli approvals
```

- `-e NAME` passes on what is set in your shell. `.env` is not read in there.
- Use a named volume, as above. A folder of your own has to belong to user 10001.
- To use Firestore say `-e POCKETCHANGE_STORE=firestore` as well. The image names the file
  in `/data`, and that counts for more than a project being set.

For anything but `localhost`, put it behind something that speaks TLS: a browser does not
send the console's cookie without it. Then set `POCKETCHANGE_HOSTS` to the names it is
reached by.

## On Cloud Run

```bash
./deploy/cloudrun.sh                        # reads .env, and can be run again and again
PUBLIC_DEMO=1 ./deploy/cloudrun.sh          # opens the console to everybody
JUDGE_MODEL=<name> ./deploy/cloudrun.sh     # another model for the second opinion
```

`PROJECT`, `REGION`, `SERVICE` and `REPO` can be set the same way.

Give it a project of its own. Google grants access to Firestore by project, so the service
can read every Firestore database in the one it runs in, and two services would share one
set of books.

What it makes there: an account for the service and one for the build, the `(default)`
Firestore database, one secret for each key in `.env`, an image repository, a bucket for
the source, and the service. It also makes the root key, the audit key and the operator
token, once, and keeps them in Secret Manager. It prints how to read the operator token and
never the token.

- **Deploying again stops the gateway for a moment.** The old one is removed before the new
  one starts to take payments. What was being paid is picked up from the store.
- **Two of them do meet, before that.** The new one is started once to see whether it does,
  while the old one still works. If it finds something to clear up, like an approval that
  ran out, it writes that down, and from then on the old one refuses everything that has to
  be written down. That ends when the new one takes over, which is the script's next step.
- **If everything is refused and it does not end**, with "the gateway cannot reach its own
  records" and `AuditUnavailable`, the script stopped between the two. Nothing was lost. Run
  it again, or start what is there again:

  ```bash
  gcloud run services update pocket-change --region=asia-south1 --scaling=0
  gcloud run services update pocket-change --region=asia-south1 --scaling=auto
  ```

- **A limit in `.env` holds there too**, like `POCKETCHANGE_REQUIRE_HOLDER`. Where things are
  kept does not: the store, the keys and the operator token are the script's own.
- **The script is stricter about `.env` than the gateway.** It takes `NAME=value`, with quotes
  round a value that has spaces in it, and comments on lines of their own. At `export`, a
  space next to the `=` or a comment after a value it stops, and names the line.
- **A key taken out of `.env`** is taken from the service at the next deploy. Its secret
  stays in Secret Manager until you delete it.
- **If you deployed before version 1.0**, the script gave the default compute account roles
  on the whole project. Nothing here needs them now. Look at what else runs as that
  account, then take them away:

  ```bash
  PROJECT=<project>
  NUMBER=$(gcloud projects describe $PROJECT --format='value(projectNumber)')
  for role in secretmanager.secretAccessor storage.objectAdmin artifactregistry.writer \
              datastore.user aiplatform.user logging.logWriter; do
    gcloud projects remove-iam-policy-binding $PROJECT --condition=None --role=roles/$role \
      --member=serviceAccount:$NUMBER-compute@developer.gserviceaccount.com
  done
  ```

- One instance that never sleeps is billed all month, used or not.

Nobody has run this version of the script against Google. It is tested against a pretend
`gcloud` that refuses what the documentation says the real one refuses.

## From another machine

```bash
export POCKETCHANGE_URL=https://...
export POCKETCHANGE_OPERATOR_TOKEN=...      # never on the command itself, where others can read it
pocketchange approvals
```

Everything below works like that, or on the machine of the gateway without either. With a
demo token, a change needs `POCKETCHANGE_DEMO_TOKEN` as well.

## Stopping things

```bash
pocketchange stop --everything --why "odd orders since noon"
pocketchange start                                     # and go on
pocketchange stop MANDATE --why "the laptop is gone"   # one mandate, for good
```

Stop everything first and find out afterwards. Until `start`, nothing is paid, handed on or
approved, and what was waiting for a person goes on waiting. A restart does not lift it,
unless the books are only in memory.

An agent can stop a token it handed out, with everything made from it: `POST /revoke`.

None of these calls back an order that Razorpay was already asked for.

## A payment nobody knows about

Sometimes Razorpay is asked for an order and the answer is lost. The payment is then
*unsettled*: its budget stays held, because the order may exist.

```bash
pocketchange unsettled                      # what is open, oldest first
pocketchange unsettled --ask                # ask Razorpay about all of it now
```

Mostly there is nothing to do. The gateway looks for the order after 1, 2, 5, 15, 30 and 60
minutes, and then every hour. It finds it and settles the payment. Or, after an hour and
three answers that there is none, it gives the budget back.

- **Sending exactly the same payment again is safe.** It finishes the first one. Changing
  the cart or the amount to get past it makes a second payment.
- **If it stays open**, Razorpay is not answering at all. The audit entry that says
  `unsettled` has a `receipt`. Look for an order with that receipt in Razorpay's dashboard.
- Do not change the ledger by hand. If the order exists, its budget was spent.

## Changing keys

The **root key** signs every mandate. Where it is kept decides how it is changed.

In a file, which is in `POCKETCHANGE_KEY_DIR`:

```bash
pocketchange keys rotate                    # on the machine of the gateway. Then restart it
pocketchange keys rotate --now              # the same, and every mandate so far is void
```

After the first, mandates signed by the old key go on working until the last of them has
expired, which takes a day at most. If the key has leaked that is the wrong thing to want:
whoever has it can go on signing. Then it is the second.

In `POCKETCHANGE_ROOT_KEY`, which is how Cloud Run has it, there is no such overlap. A new
key ends every mandate at once:

```bash
openssl rand -hex 32 | tr -d '\n' | gcloud secrets versions add pc-root-key --data-file=-
./deploy/cloudrun.sh
```

The **audit key** signs the head of the audit, and nothing else. In a file, move `audit.key`
out of the key folder and restart. On Cloud Run it is `pc-audit-key`, changed like the root
key. The gateway writes down which key was replaced by which. Whoever checks the log needs
the key that signed the head they have.

The **operator token** can be any 16 characters or more. Change it where you set it, or take
`operator.token` out of the key folder, and restart. Everybody who is signed in at the
console is signed out. `pocketchange operator asha` makes a token that is hers alone, so that
the audit says who decided.

## Backing up

The books, while the gateway is running:

```bash
# one file, wherever `serve` or POCKETCHANGE_STORE says it is
python -c "import sqlite3; sqlite3.connect('gateway.db').backup(sqlite3.connect('copy.db'))"
# Firestore
gcloud firestore backups schedules create --database='(default)' --recurrence=daily --retention=7d
```

Do not copy the file itself. What was written last is in another one next to it.

Keep a copy of the key folder somewhere else. Without `root.key` every mandate is void.
With `root.key` anybody can sign one.

Keep some heads of the audit as well, away from the gateway: `GET /audit/checkpoint` needs
no credential, and every receipt carries one. Whoever holds the audit key can write any
history they like, but not one that agrees with a head you already have. How to check is in
[audit-log.md](audit-log.md).

### The one thing never to do

**Do not start a gateway on an older ledger with the same root key.**

The copy says what had been spent when it was made. Everything spent since then is there
to be spent again, by every mandate that is still alive. What was revoked since is not
revoked any more, and a payment whose receipt is missing can be made twice.

If you have to go back, end those mandates first:

1. Stop the gateway. Save the newer books too if they can still be read.
2. Replace the root key **with no overlap**: `pocketchange keys rotate --now`, or a new
   version of `pc-root-key`.
3. Put the older books in place. In Firestore that means restoring a backup under the name
   `(default)`, after deleting the database that has it.
4. Start, and sign new mandates.

Anybody who kept a head from after the copy was made will find that the audit was cut back.
They are right. Keep the newer books to show them.

## What is kept, and for how long

| what | how long |
|---|---|
| each mandate's limit, and what it and every budget under it spent | for good |
| the audit: who, what, how much, why, the cart, the agent's own words | for good |
| what each mandate was for, and what a person refused under it | for good |
| who was paid, how often, how much, and how it went | for good |
| standing orders and agent cards | for good |
| receipts, so that the same payment is not made twice | 24 hours and 5 minutes |
| what was stopped | 24 hours and 5 minutes, by when every token made from it has expired |
| that everything is stopped | until somebody starts it again |
| a payment waiting for a person | 15 minutes, or until its mandate ends. Then it is refused |
| a standing order waiting for a person | an hour |
| an answered question | a day |
| a console session | 8 hours |
| the live view | the last 512 events, in memory only |

Nothing deletes an audit entry. That is what makes it an audit, and it means that whatever
an agent writes in a cart or a reason stays. Do not let yours put personal data there.

## Every setting

Read from the environment. `.env` is read too, and does not override what is already set.
The keys that are not ours, for Razorpay and the models, are in
[.env.example](../.env.example).

| variable | without it | what it does |
|---|---|---|
| `POCKETCHANGE_STORE` | `serve`: a file next to the keys. Otherwise `memory`. With a `GOOGLE_CLOUD_PROJECT`, `firestore` | Where the books are: `memory`, `sqlite:PATH` or `firestore`. It never falls back to another one. |
| `POCKETCHANGE_KEY_DIR` | `.keys` in a checkout, or else `~/.pocketchange` | The folder for the root key and the audit key. Made on first use. |
| `POCKETCHANGE_ROOT_KEY` | read from the folder | The root key itself, 64 hex characters, from a secret store. |
| `POCKETCHANGE_AUDIT_KEY` | read from the folder | The audit key itself, the same way. |
| `POCKETCHANGE_EPHEMERAL_KEYS` | keys are kept | `1` for keys that die with the process, and every mandate with them. For tests. |
| `POCKETCHANGE_AUDIT_ORIGIN` | a name made from its key | What the audit log calls itself in every signed head. By convention an address you control. |
| `POCKETCHANGE_OPERATOR_TOKEN` | `serve`: one is made and kept. Otherwise nobody is the operator | What a person proves themselves with. At least 16 characters. Without one, nothing can be signed, approved or stopped. |
| `POCKETCHANGE_OPERATORS` | only the shared token | `asha:<sha256>,ravi:<sha256>`: a token for each person, stored as its hash. |
| `POCKETCHANGE_REQUIRE_HOLDER` | tokens without a key are taken | `1` to take only tokens made out to a key, so that a copied token is no use. |
| `POCKETCHANGE_APPROVE_ABOVE_PAISE` | nobody is asked | Ask a person from this amount on, counted since the last payment they approved. A mandate can set its own, and that one counts. |
| `POCKETCHANGE_APPROVE_ABOVE_PER_PAYEE_PAISE` | nobody is asked | Ask a person once one supplier has had more than this in 24 hours, over all mandates. |
| `POCKETCHANGE_UNJUDGED_SHARE` | `0.1` | How much of a mandate may be paid while the monitor does not answer. `0` for nothing, `1` for all of it. |
| `POCKETCHANGE_MAX_LEAF_PAISE` | `50000000` | The most one order in a run may be. Razorpay refused more in test mode. |
| `POCKETCHANGE_NOTIFY_URL` | nobody is told | An https address that gets a line when a payment waits for a person, an answer is lost or something is stopped. Slack, Google Chat and Mattermost take it as it is, Discord with `/slack` at the end. Whoever has the address can post there. |
| `POCKETCHANGE_HOSTS` | `serve` on this machine: its own names. Otherwise any | The names it answers to, with commas between them. Stops another site from posing as this one. |
| `POCKETCHANGE_DEMO_TOKEN` | no brake | Every change has to carry it in `X-Demo-Token`, and runs are limited to 8 in 10 minutes. It slows a crawler down. It is not a credential. |
| `POCKETCHANGE_PUBLIC_DEMO` | off | `1` opens the console to everybody, and needs the demo token. Visitors can start runs and read everything. |
| `POCKETCHANGE_MODEL` | see `config.py` | The model that splits tasks and reads requests, when Gemini is reached with an AI Studio key. |
| `POCKETCHANGE_MONITOR_MODEL` | see `config.py` | The model that judges payments and plans, when Gemini is reached that way. |
| `POCKETCHANGE_VERTEX_MODEL` | see `config.py` | The first of those, when Gemini is reached through a Google Cloud project. |
| `POCKETCHANGE_VERTEX_JUDGE_MODEL` | see `config.py` | The second of those, through a project. |
| `POCKETCHANGE_VERTEX_LOCATION` | `asia-south1` | Where those two run. Not every model is everywhere. |
| `POCKETCHANGE_NO_VERTEX` | the project is used for models too | Anything in it means the project is only for Firestore. |
| `POCKETCHANGE_NO_DOTENV` | `.env` is read | Anything in it means `.env` is not. Set in the image and in the tests. |
| `POCKETCHANGE_URL` | `http://localhost:8080` | Where the `pocketchange` command finds the gateway. The gateway puts it under its messages, if it is set. |
| `POCKETCHANGE_TOKEN` | nothing to spend | The token that `pocketchange mcp` pays with. See [agents.md](agents.md). |
| `POCKETCHANGE_TOKEN_FILE` | nothing to spend | The same, in a file. Better, because others can read an environment. |
| `POCKETCHANGE_TOKEN_KEY_FILE` | the token is made out to nobody | The private key that token is made out to. |
| `POCKETCHANGE_GATEWAY` | `http://localhost:8080` | Where `agent/strands_buyer.py` finds it. |
| `POCKETCHANGE_BUDGET_RUPEES` | `5000` | What `agent/strands_buyer.py` asks for when it is run by hand. |
| `POCKETCHANGE_CHAIN_ID` | no chain | A test network for `pocketchange/chain_rail.py`. The gateway does not use that rail yet. |
| `POCKETCHANGE_CHAIN_TOKEN` | none | The test token's address there. |
| `POCKETCHANGE_CHAIN_PAYER` | none | The paying address there. |
