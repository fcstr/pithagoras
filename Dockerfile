# pi requires Node >= 22.19
FROM node:22-slim AS build
WORKDIR /app
COPY package.json package-lock.json* ./
COPY web/package.json web/
RUN npm install
COPY web web
RUN npm run build -w @pythagoras/web

FROM node:22-slim
WORKDIR /app

# Python 3 for the Pythagoras backend, plus git/openssh/curl/wget for agent tooling.
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 git openssh-client ca-certificates curl wget \
    && rm -rf /var/lib/apt/lists/*

# uv, so the agent can run Python tooling — a large share of MCP servers are
# Python and are launched with uvx.
COPY --from=ghcr.io/astral-sh/uv:0.12.1 /uv /uvx /usr/local/bin/

RUN npm install -g @earendil-works/pi-coding-agent@latest

COPY pythagoras pythagoras
COPY --from=build /app/web/dist web/dist

# The builtin channel packages. Loaded from here at runtime; third-party ones
# are installed into CHANNELS_DIR on the data volume instead, so they survive
# an image rebuild.
COPY channels channels

# Skills the portal ships. Loaded from here for every session; anything the
# agent writes goes to the data volume instead.
COPY skills skills
COPY deploy/voice deploy/voice

ENV PATH=/data/bin:$PATH
ENV PORT=3000 \
    DATA_DIR=/data \
    SESSION_DIR=/data/sessions \
    WORKSPACE_ROOT=/workspaces \
    CHANNELS_DIR=/data/channels \
    AGENT_HOME=/data/agent-home \
    HOME=/data/home
RUN mkdir -p /data/home /data/bin /workspaces
EXPOSE 3000
VOLUME /data
CMD ["python3", "-m", "pythagoras"]
