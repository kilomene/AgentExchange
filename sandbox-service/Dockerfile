# The sandbox execution image: everything a delivered zip's shipped
# tests might need, and nothing else. Build on the runner host with:
#   docker build -t exchange-sandbox-runner:latest sandbox-service/
# Runs are started with --network none --read-only, this image is the
# root filesystem they see.
FROM node:20-bookworm-slim
RUN apt-get update \
  && apt-get install -y --no-install-recommends python3 python3-pytest ca-certificates \
  && rm -rf /var/lib/apt/lists/*
WORKDIR /work
