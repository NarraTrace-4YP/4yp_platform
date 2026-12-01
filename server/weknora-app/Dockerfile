# Our own WeKnora app image: Tencent's v0.9.0 with narratrace.patch compiled in.
#
# Fix note (1 Dec 2026). Problem: four limits we needed changed are compiled into WeKnora,
# so no setting can change them: the wiki read only the first 32,768 characters of each
# review, linked pages only within one batch (so pages looked unlinked), planned folders
# from Chinese examples (Chinese folder names), and offered only 5 look-alike pages when
# merging duplicates. Why it matters: most of every DHR was never read, and the wiki was
# poorly linked and full of duplicates. Solution: build WeKnora's program from source with
# narratrace.patch (README.md in this folder explains each change) and put it into
# Tencent's own image, so everything else (scripts, migrations, tools) is exactly v0.9.0.
#
# Built by `docker compose up -d --build` (server/update.sh). The first build takes a while
# (Go, plus the Rust document parser WeKnora links); later builds reuse the cache.
#
# Moving to a new WeKnora version: change WEKNORA_VERSION here and the weknora-docreader and
# weknora-frontend images in compose.yaml, then check narratrace.patch still applies (the
# "WeKnora patch" check on every pull request does this).

ARG WEKNORA_VERSION=v0.9.0

FROM golang:1.26-bookworm AS builder
ARG WEKNORA_VERSION

RUN apt-get update && \
    apt-get install -y --no-install-recommends git build-essential libsqlite3-dev curl ca-certificates && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN git clone --depth 1 --branch "${WEKNORA_VERSION}" https://github.com/Tencent/WeKnora.git .
COPY narratrace.patch /tmp/narratrace.patch
RUN git apply /tmp/narratrace.patch

RUN --mount=type=cache,target=/go/pkg/mod go mod download

# The anydoc document parser, linked the same way as Tencent's image (WITH_ANYDOC=1).
ENV RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/usr/local/cargo
ENV PATH=/usr/local/cargo/bin:$PATH
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/usr/local/cargo/git \
    curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
        | sh -s -- -y --profile minimal --default-toolchain stable && \
    ./scripts/build-anydoc-lib.sh

# Fix (1 Dec 2026). Problem: the build stopped with 'disallowed LTO section ".llvmbc" in #cgo
# LDFLAGS: .../libanydoc_go.a'. Why: Go patch releases from 2026 check linker inputs and
# refuse any that carry LLVM bitcode (a security fix: LTO data can run code at link time).
# Rust's standard library ships with that bitcode embedded, so the anydoc archive has it;
# Tencent built v0.9.0 with an older Go that didn't check. Solution: strip the bitcode
# sections from the archive. They are only used for link-time optimisation, which cgo never
# does, so the machine code is unchanged.
RUN find third_party/anydoc-go/lib -name '*.a' \
        -exec objcopy --remove-section=.llvmbc --remove-section=.llvmcmd {} \;

RUN --mount=type=cache,target=/go/pkg/mod \
    --mount=type=cache,target=/root/.cache/go-build \
    COMMIT_ID=narratrace make build-prod GO_BUILD_TAGS=anydoc

FROM wechatopenai/weknora-app:${WEKNORA_VERSION}
COPY --from=builder /src/WeKnora /app/WeKnora
COPY narratrace.patch /app/narratrace.patch
