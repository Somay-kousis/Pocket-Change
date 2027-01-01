#!/usr/bin/env bash
#
# Deploy Pocket Change to Cloud Run: one service serving both the API and the
# console, so there is one URL and no CORS to configure.
#
#   ./deploy/cloudrun.sh
#   PUBLIC_DEMO=1 ./deploy/cloudrun.sh      # the console is open to everybody
#
# Run it again to deploy again. What is already there is left alone: the accounts,
# the database, the keys, and every secret that has not changed in .env.
#
# No secret value is printed, and none is put on a command line, where anybody on
# this machine could read it for as long as the command runs.

set -euo pipefail

REGION="${REGION:-asia-south1}"          # Mumbai, closest to Razorpay's rails
SERVICE="${SERVICE:-pocket-change}"
REPO="${REPO:-pocket-change}"
# Off unless somebody asks for it. What a public demo shows, visitors can also write
# to, the supplier record included, so do not point one at books that matter.
PUBLIC_DEMO="${PUBLIC_DEMO:-}"

say()  { printf "\033[1m%s\033[0m\n" "$*"; }
step() { printf "  %s\n" "$*"; }
die()  { printf "\033[31m  %s\033[0m\n" "$*" >&2; exit 1; }

# --- prerequisites ----------------------------------------------------------

command -v gcloud >/dev/null || die "gcloud not found: https://cloud.google.com/sdk"
[ -f .env ] || die ".env not found: the deploy reads your keys from it"

# The gateway reads .env with a library and this is a script, and the two have to agree: a
# limit that is lost on the way here is lost without a word. So only a line that can be
# read in one way is taken, and any other stops the deploy. Its number is printed and the
# line is not, because it may be a secret.
NAME='[A-Za-z_][A-Za-z0-9_]*'
VALUE="('[^'\\]*'|\"[^\"\\]*\"|[^[:space:]'\"]*)"
ODD="$({ grep -anvE "^[[:space:]]*(#.*)?\$|^$NAME=${VALUE}[[:space:]]*\$" .env
         grep -anE "^$NAME=.*[\$][{]" .env; } | cut -d: -f1 | sort -nu | tr '\n' ' ' || true)"
[ -z "$ODD" ] || die "cannot be sure what this means in .env: line $ODD
  Write NAME=value, with nothing before the name, no spaces around the =, and comments on
  lines of their own. A value with spaces in it needs quotes. \${...} is not filled in."
from_env() {
  local value
  value="$({ grep -a "^$1=" .env || true; } | tail -n 1 | sed 's/^[^=]*=//; s/[[:space:]]*$//')"
  case "$value" in \'*\' | \"*\") value="${value:1:${#value}-2}" ;; esac
  printf '%s' "$value"
}

PROJECT="${PROJECT:-$(from_env GOOGLE_CLOUD_PROJECT)}"
[ -n "$PROJECT" ] || die "GOOGLE_CLOUD_PROJECT is not set in .env"

say "Pocket Change → Cloud Run"
step "project  $PROJECT"
step "region   $REGION"
step "service  $SERVICE"
echo

NUMBER="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)' 2>/dev/null)" \
  || die "cannot reach project $PROJECT: check 'gcloud auth login'"

# Cloud Run needs billing even to use its free tier. Asked over REST rather than
# `gcloud beta billing`, because the beta component is often not installed and a
# missing component should not read as "billing is off".
BILLING="$(printf 'header = "Authorization: Bearer %s"\n' "$(gcloud auth print-access-token)" \
  | curl -s --config - "https://cloudbilling.googleapis.com/v1/projects/$PROJECT/billingInfo" \
  | grep -o '"billingEnabled": *true' || true)"

if [ -z "$BILLING" ] && [ -z "${FORCE:-}" ]; then
  echo
  say "Billing does not appear to be enabled on $PROJECT."
  step "Cloud Run needs it even for the free tier:"
  step "https://console.cloud.google.com/billing/linkedaccount?project=$PROJECT"
  if [ -t 0 ]; then
    read -r -p "  Continue anyway? [y/N] " ok
    [ "$ok" = "y" ] || exit 1
  else
    die "refusing to continue without billing (set FORCE=1 to override)"
  fi
fi

# --- APIs -------------------------------------------------------------------

say "1/7  Enabling APIs"
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  firestore.googleapis.com \
  aiplatform.googleapis.com \
  iam.googleapis.com \
  --project="$PROJECT" --quiet
step "done"

# --- accounts ---------------------------------------------------------------
#
# Two of its own. Everything in a project runs as the default compute account unless
# it is told otherwise, and this script used to hand that one every secret and every
# bucket in the project. It gets nothing from here now.
#
# The service may use the database and the models, and read its own secrets, which
# are granted one by one below. The build may read the source, log, and write to one
# image repository. So a gateway somebody broke into cannot replace its own image.
#
# All of it well before the build, because a grant takes a minute or two to be true.

say "2/7  Accounts"
account() {
  ACCOUNT="$1@$PROJECT.iam.gserviceaccount.com"
  if gcloud iam service-accounts describe "$ACCOUNT" --project="$PROJECT" >/dev/null 2>&1; then
    step "exists $1"
  else
    gcloud iam service-accounts create "$1" --display-name="$2" --project="$PROJECT" --quiet
    step "create $1"
  fi
}

# Run a command that grants a role, and stop here if it is refused. Refusals used to be
# swallowed, and came back later as a service that would not start. Only "does not
# exist" is tried again: a new account takes a while to be known everywhere.
grant() {
  local role="$1" said tries=0; shift
  until said="$("$@" --role="$role" --quiet 2>&1 >/dev/null)"; do
    tries=$((tries + 1))
    [[ "$said" == *"does not exist"* && $tries -lt 12 ]] || die "could not grant $role: $said"
    sleep 5
  done
  step "grant  ${role#roles/}"
}

account "$SERVICE-run" "Pocket Change, the service"
RUN_AS="$ACCOUNT"
for role in roles/datastore.user roles/aiplatform.user; do
  grant "$role" gcloud projects add-iam-policy-binding "$PROJECT" \
    --member="serviceAccount:$RUN_AS" --condition=None
done

account "$SERVICE-build" "Pocket Change, the build"
BUILD_AS="$ACCOUNT"
grant roles/logging.logWriter gcloud projects add-iam-policy-binding "$PROJECT" \
  --member="serviceAccount:$BUILD_AS" --condition=None

if ! gcloud artifacts repositories describe "$REPO" --location="$REGION" \
    --project="$PROJECT" >/dev/null 2>&1; then
  gcloud artifacts repositories create "$REPO" --repository-format=docker \
    --location="$REGION" --project="$PROJECT" --quiet
  step "create repository $REPO"
fi
grant roles/artifactregistry.writer gcloud artifacts repositories add-iam-policy-binding "$REPO" \
  --location="$REGION" --member="serviceAccount:$BUILD_AS" --project="$PROJECT"

SOURCES="gs://$PROJECT-$SERVICE-build"   # its own, so that the build sees no other
# Looked for among the ones in this project. Bucket names are shared by everybody, and this
# one can be guessed: if somebody else has it, making it fails, and nothing is sent there.
FOUND="$(gcloud storage buckets list --filter="name=${SOURCES#gs://}" --format='value(name)' \
  --project="$PROJECT")"
if [ -z "$FOUND" ]; then
  gcloud storage buckets create "$SOURCES" --location="$REGION" --uniform-bucket-level-access \
    --public-access-prevention --project="$PROJECT" --quiet
  step "create bucket $SOURCES"
fi
grant roles/storage.objectViewer gcloud storage buckets add-iam-policy-binding "$SOURCES" \
  --member="serviceAccount:$BUILD_AS"

# --- the database -----------------------------------------------------------

say "3/7  Firestore"
# Where the money is counted. A gateway that is told to use it and cannot reach it
# does not start, so on a new project it has to be made first. Its place is for good.
if gcloud firestore databases describe --database="(default)" \
    --project="$PROJECT" >/dev/null 2>&1; then
  step "exists (default)"
else
  gcloud firestore databases create --database="(default)" --location="$REGION" \
    --type=firestore-native --delete-protection --project="$PROJECT" --quiet
  step "create (default) in $REGION"
fi

# --- secrets ----------------------------------------------------------------
#
# Secret Manager rather than --set-env-vars: env vars are legible to anyone with
# console access and turn up in deployment history. These are payment and model
# credentials, and the two keys everything here is signed with.

say "4/7  Secrets"
SECRETS=""                               # VARIABLE=name:version, for the service
known() { gcloud secrets describe "$1" --project="$PROJECT" >/dev/null 2>&1; }
read_secret() { gcloud secrets versions access latest --secret="$1" --project="$PROJECT"; }
keep() {                                 # the value comes in on stdin
  gcloud secrets create "$1" --data-file=- --replication-policy=automatic \
    --project="$PROJECT" --quiet >/dev/null
  step "create $1"
}

# Let the service read this one, and tell it which version. By number, because an
# instance that restarts by itself should come back with the keys it had.
use() {
  local variable="$1" name="$2" version
  grant roles/secretmanager.secretAccessor gcloud secrets add-iam-policy-binding "$name" \
    --member="serviceAccount:$RUN_AS" --project="$PROJECT"
  version="$(gcloud secrets versions describe latest --secret="$name" --project="$PROJECT" \
    --format='value(name)')"
  SECRETS="$SECRETS,$variable=$name:${version##*/}"
}

# A key that is not in .env is left out of the service too. It used to be asked for
# anyway, so one missing optional key failed the deploy, and only after the build.
from_dotenv() {
  local variable="$1" name="$2" value; value="$(from_env "$variable")"
  [ -n "$value" ] || [ -z "${3:-}" ] || value="$(from_env "$3")"   # its other name
  [ -n "$value" ] || { step "skip   $name (no $variable in .env)"; return; }
  if ! known "$name"; then
    printf '%s' "$value" | keep "$name"
  elif [ "$(read_secret "$name")" != "$value" ]; then
    printf '%s' "$value" | gcloud secrets versions add "$name" --data-file=- \
      --project="$PROJECT" --quiet >/dev/null
    step "update $name"
  else
    step "keep   $name"
  fi
  use "$variable" "$name"
}

# Made here the first time, from 32 random bytes, and never again.
made_once() {
  if known "$2"; then step "keep   $2"; else
    od -An -tx1 -N32 /dev/urandom | tr -d ' \n' | keep "$2"
  fi
  use "$1" "$2"
}

# What signs mandates, and what signs the audit. A service that makes its own at
# every start cancels every mandate with every deploy.
made_once POCKETCHANGE_ROOT_KEY  pc-root-key
made_once POCKETCHANGE_AUDIT_KEY pc-audit-key
# Releases held payments, mints mandates, publishes agent cards, stops everything.
# Whoever decides things types it into their own browser. It is never in the console.
made_once POCKETCHANGE_OPERATOR_TOKEN pc-operator-token

from_dotenv RAZORPAY_KEY_ID     pc-razorpay-key-id
from_dotenv RAZORPAY_KEY_SECRET pc-razorpay-key-secret
from_dotenv GEMINI_API_KEY      pc-gemini-api-key GOOGLE_API_KEY
# With it, `best` sourcing reads the real web instead of merchant/web_index.py, and
# the datamarking boundary meets pages we did not write.
from_dotenv TAVILY_API_KEY      pc-tavily-api-key
# Somewhere else to ask. Gemini's free tier of 15 requests a minute is what runs out
# first, and a demo that dies of it dies for the least interesting reason there is. The
# chain walks past any that are down. Measured while wiring this: two of four were.
from_dotenv GROQ_API_KEY        pc-groq-api-key
from_dotenv OPENROUTER_API_KEY  pc-openrouter-api-key
from_dotenv CEREBRAS_API_KEY    pc-cerebras-api-key
from_dotenv SAMBANOVA_API_KEY   pc-sambanova-api-key
# The address of a chat that is told when a person is needed. Whoever has it can post there.
from_dotenv POCKETCHANGE_NOTIFY_URL pc-notify-url

# Firestore by name. The image keeps its books in a file unless it is told otherwise,
# and on Cloud Run a file is gone with the instance.
SETTINGS="GOOGLE_CLOUD_PROJECT=$PROJECT;POCKETCHANGE_STORE=firestore"
setting() {
  [[ "$2" != *";"* ]] || die "POCKETCHANGE_$1 has a ; in it, and here that starts another setting"
  [ -z "$2" ] || SETTINGS="$SETTINGS;POCKETCHANGE_$1=$2"
}

# Its own address, for the messages it sends. Cloud Run gives a service this one before
# there is a service to ask.
setting URL "https://$SERVICE-$NUMBER.$REGION.run.app"
PLACE="$(from_env POCKETCHANGE_VERTEX_LOCATION)"
setting VERTEX_LOCATION "${PLACE:-$REGION}"
# The model that gives the second opinion, if it should not be the one the code picks.
setting VERTEX_JUDGE_MODEL "${JUDGE_MODEL:-$(from_env POCKETCHANGE_VERTEX_JUDGE_MODEL)}"
# What somebody decided for their own machine holds here as well. Dropping a limit on the
# way to the internet without a word would be the wrong surprise. Left out is where things
# are kept and where it is reached, which is different here, and what this script makes.
for name in OPERATORS REQUIRE_HOLDER APPROVE_ABOVE_PAISE APPROVE_ABOVE_PER_PAYEE_PAISE \
            UNJUDGED_SHARE MAX_LEAF_PAISE AUDIT_ORIGIN NO_VERTEX VERTEX_MODEL MODEL \
            MONITOR_MODEL; do
  setting "$name" "$(from_env "POCKETCHANGE_$name")"
done

DEMO_TOKEN=""
if [ "$PUBLIC_DEMO" = 1 ]; then
  # Gates writes, so that a crawler cannot drain a shared free tier. Kept, so that
  # deploying again does not shut out whoever was given it.
  made_once POCKETCHANGE_DEMO_TOKEN pc-demo-token
  DEMO_TOKEN="$(read_secret pc-demo-token)"
  setting PUBLIC_DEMO 1
fi

# --- build ------------------------------------------------------------------
#
# Built by Cloud Build, so a local Docker daemon is not required.

say "5/7  Building  (a few minutes the first time)"
TAG="$REGION-docker.pkg.dev/$PROJECT/$REPO/$SERVICE:$(date +%Y%m%d-%H%M%S)"
printf -- '--substitutions:\n  _IMAGE: "%s"\n  _DEMO_TOKEN: "%s"\n' "$TAG" "$DEMO_TOKEN" \
  | gcloud builds submit . --flags-file=- --config=deploy/cloudbuild.yaml \
    --service-account="projects/$PROJECT/serviceAccounts/$BUILD_AS" \
    --gcs-source-staging-dir="$SOURCES/source" --region="$REGION" --project="$PROJECT"

# From here on it is this image and no other. A tag can be moved.
IMAGE="$(gcloud artifacts docker images describe "$TAG" --project="$PROJECT" \
  --format='value(image_summary.fully_qualified_digest)')"
[[ "$IMAGE" == *@sha256:* ]] || die "the registry has no digest for $TAG"
step "pushed $IMAGE"

# --- deploy -----------------------------------------------------------------

say "6/7  Deploying"
at() { "$@" --project="$PROJECT" --region="$REGION"; }
# Asked as a list, which is empty if there is none. Any error stops us here: one that was
# taken for "there is none" would leave the old gateway running next to the new one.
BEFORE="$(at gcloud run services list --filter="metadata.name=$SERVICE" \
  --format='value(status.traffic[0].revisionName)')"

# One instance, because there is one set of books. The audit is a chain with one end,
# and a second gateway on the same store would be adding to an end that has moved: it
# is refused, and then it can do nothing at all. It also keeps the live view and the
# limits on a demo in its own memory.
#
# So that one has to take everything. An open live view counts as a request for as
# long as it is open and the gateway allows 200 of them, which is more than twice what
# Cloud Run gives an instance by default. 400 leaves as many again for payments, and
# for whoever wants to stop them.
#
# The funnel runs on a background thread after POST /runs has already answered. Cloud
# Run only guarantees CPU while a request is in flight, so by default it saw an idle
# instance and shut it down mid-run: the tree simply stopped growing at whatever node
# it had reached. --no-cpu-throttling keeps the CPU on between requests, and
# --min-instances=1 keeps the one instance warm.
#
# --allow-unauthenticated is Google's gate, not ours. Agents come with a token and
# people with a credential, and the gateway asks for both itself.
#
# --no-traffic, if there is one running already: the new one is made and tried out, and
# the next step lets it take over. The old one still works during the trial, so that an
# image that does not start costs nobody anything. But a gateway clears up when it starts,
# and if that goes into the audit, the old one can add nothing until it is started again.
# The next step ends that. If we do not get there, somebody has to be told.
start_again() {
  printf '\n  %s\n' "It stopped half way, and the gateway may be stopped or refusing everything." \
    "Run this again, or start what is there with:" \
    "gcloud run services update $SERVICE --scaling=0 --project=$PROJECT --region=$REGION" \
    "gcloud run services update $SERVICE --scaling=auto --project=$PROJECT --region=$REGION" >&2
}
[ -z "$BEFORE" ] || trap start_again EXIT
at gcloud run deploy "$SERVICE" ${BEFORE:+--no-traffic} \
  --image="$IMAGE" \
  --service-account="$RUN_AS" \
  --platform=managed \
  --allow-unauthenticated \
  --port=8080 \
  --cpu=1 --memory=1Gi --no-cpu-throttling \
  --min-instances=1 --max-instances=1 --concurrency=400 \
  --timeout=600 \
  --set-env-vars="^;^$SETTINGS" \
  --set-secrets="${SECRETS#,}" \
  --quiet

# --- only one ---------------------------------------------------------------
#
# --max-instances counts for each revision, and an old one goes on for as long as a
# request to it may take. What it writes in that time is missing from the log that the
# new one read when it started. So everything stops, the old one is removed, and then
# the new one starts, alone. For that moment there is no gateway. No payment is lost:
# finishing what a stopped one had begun is what settlement.py is for.

say "7/7  One gateway on the books"
take_over() {
  at gcloud run services update "$SERVICE" --scaling=0 --quiet &&
    at gcloud run services update-traffic "$SERVICE" --to-latest --quiet &&
    at gcloud run revisions delete "$BEFORE" --quiet &&
    at gcloud run services update "$SERVICE" --scaling=auto --quiet
}
if [ -z "$BEFORE" ]; then
  step "this is the first"
elif take_over; then
  step "$BEFORE is gone"
else
  die "the new one could not take over"
fi
trap - EXIT

URL="$(at gcloud run services describe "$SERVICE" --format='value(status.url)')"
READ="gcloud secrets versions access latest --project=$PROJECT --secret"

echo
say "Live"
step "console         $URL"
step "operator token  $READ=pc-operator-token"
if [ "$PUBLIC_DEMO" = 1 ]; then
  step "demo token      $READ=pc-demo-token"
  echo
  step "Anybody can read this one and start runs on it. The demo token is a brake on"
  step "quota, not authentication, and the console already carries it."
else
  echo
  step "The console asks for the operator token. Agents need a mandate."
fi
echo
say "Check it"
step "curl -s $URL/status     # expect rail: razorpay-test, and books.store: firestore"
