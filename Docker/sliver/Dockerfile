# syntax=docker/dockerfile:1
FROM debian:bookworm-slim@sha256:7c7b2c966bc9ee8cedfeef67e0e279108992c77681fa595db4a9d65c06ccc587

ENV DEBIAN_FRONTEND=noninteractive

# Sliver server + client are too large for git (298 MB exe > GitHub 100 MB
# limit), so `Docker/sliver/bin/` is a gitignored LOCAL cache. The build
# prefers the cache (bind-mounted from the build context) and otherwise
# downloads the official v1.7.7 release from GitHub — both paths end with a
# pinned SHA256 verification, so the image content is identical either way.
# git must stay installed at runtime: sliver's garble subset applies linker
# patches via `git apply`, and without git every `generate` fails with
# "failed to 'git apply' patches" (exit status 1).
RUN apt-get update -qq \
    && apt-get install -y -qq --no-install-recommends \
        ca-certificates \
        curl \
        git \
        sqlite3 \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

RUN --mount=type=bind,source=bin,target=/opt/src-bin \
    set -e; \
    for f in sliver-server sliver-client; do \
      if [ -f "/opt/src-bin/${f}_linux-amd64" ]; then \
        cp "/opt/src-bin/${f}_linux-amd64" "/usr/local/bin/${f}"; \
      else \
        curl -fsSL "https://github.com/BishopFox/sliver/releases/download/v1.7.7/${f}_linux-amd64" -o "/usr/local/bin/${f}"; \
      fi; \
    done; \
    echo "10c78c3b6e9398797d3c1546c95c2db507f64d4bbd9932068a89ee4a8889e0c5  /usr/local/bin/sliver-server" > /tmp/SHA256SUMS \
    && echo "4289cd1ddae5ef20e71c9eca914d853fde4b55fac20735cdfb87b240f8052b55  /usr/local/bin/sliver-client" >> /tmp/SHA256SUMS \
    && cd /usr/local/bin && sha256sum -c /tmp/SHA256SUMS \
    && chmod +x /usr/local/bin/sliver-server /usr/local/bin/sliver-client \
    && sliver-server version \
    && sliver-client version \
    && apt-get purge -y -qq curl \
    && rm -rf /var/lib/apt/lists/*

# Sliver server data / config live here and persist via the named volume.
VOLUME ["/root/.sliver"]

# C2 HTTP listener (proxied by the redirector) and operator/control port.
EXPOSE 80 31337

# The server downloads its Go build toolchain to /root/.sliver/go at first
# run; put it on PATH so implant generation via garble finds "go".
ENV PATH="/root/.sliver/go/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# bootstrap.sh starts the daemon, mints the `cadre` operator config, and creates
# the HTTP C2 listener on :80 (the redirector's /cloud/storage/objects prefix;
# v1.7.7 has no --rootpath flag and the server serves a catch-all route, so no
# root-path configuration is needed or possible).
# PATH must include the Go toolchain the server downloads to /root/.sliver/go,
# otherwise implant generation via garble fails ("exec: go: not found").
# Bake bootstrap.sh into the image so standalone `docker build` + `docker run`
# works without depending on the Compose bind mount.
COPY bootstrap.sh /bootstrap.sh
RUN chmod +x /bootstrap.sh
CMD ["/bin/bash", "/bootstrap.sh"]
