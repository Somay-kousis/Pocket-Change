# Two stages: build the console with Node, run the gateway with Python. The image has
# no Node in it, no source of the console and no compiler, and the user it runs as can
# change nothing but the books in /data.
#
#   docker build -t pocket-change .
#   docker run -p 127.0.0.1:8080:8080 -v pocket-change:/data pocket-change
#
# The bases are named by digest. A tag is whatever it points at on the day, and the day
# somebody else decides that is not one you get to choose. Dependabot moves these.

FROM node:24-slim@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202 AS console
WORKDIR /console
COPY frontend/package.json frontend/package-lock.json ./
# Not --omit=dev: vite is a devDependency, and this stage exists to run it. Nothing it
# needs has to run a script of its own to be installed.
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY frontend/ ./
# Only a public demo has one. It is public by design: it gates writes so a crawler
# cannot drain a shared free tier, and it ships inside a page anyone can read.
ARG VITE_DEMO_TOKEN=""
RUN npm run build

# ---------------------------------------------------------------------------
FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    # .env is not shipped. Cloud Run injects real environment variables, and a dotenv
    # file baked into an image is a credential in a registry.
    POCKETCHANGE_NO_DOTENV=1 \
    # It keeps its books and its keys. It used to make itself a new root key at every
    # start, and that quietly cancelled every mandate anybody had signed.
    POCKETCHANGE_STORE=sqlite:/data/gateway.db \
    POCKETCHANGE_KEY_DIR=/data/keys \
    # Cloud Run sets this, and not always to 8080.
    PORT=8080

WORKDIR /app
COPY requirements.txt ./
# Every file is checked against a hash that was written down when uv.lock was made.
# What has no wheel is refused, so there is never anything to compile here.
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt

COPY pocketchange/ ./pocketchange/
COPY agent/ ./agent/
COPY merchant/ ./merchant/
COPY eval/ ./eval/
COPY --from=console /console/dist ./frontend/dist
# All of it is root's, readable by everybody and writable by nobody else, whatever the
# permissions were in the folder this was built from. Then one folder for the books.
#
# A number and not a name, so that a cluster can see it is not root. One that nobody on
# the machine outside is likely to have.
RUN chmod -R u=rwX,go=rX /app && install -d -o 10001 -g 10001 -m 700 /data
# Without a volume of your own Docker makes an unnamed one, and it starts all the same.
VOLUME /data
USER 10001:10001

EXPOSE 8080
# Any answer below 500 is a gateway that is up. It may well be a 421, when
# POCKETCHANGE_HOSTS says it goes by another name than 127.0.0.1.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s CMD python -c "\
import http.client, os, sys; \
gateway = http.client.HTTPConnection('127.0.0.1', int(os.environ['PORT']), timeout=4); \
gateway.request('GET', '/status'); \
sys.exit(gateway.getresponse().status >= 500)"

# What a person would type. Given no POCKETCHANGE_OPERATOR_TOKEN it makes one, shows it
# once and keeps it with the keys, so that there is somebody who can sign a mandate.
CMD ["sh", "-c", "exec python -m pocketchange.cli serve --host 0.0.0.0 --port \"$PORT\""]
