# Pinned revision of the self-hosted ONNX embedder (ADR-014). The default
# model, multilingual-e5-base, is baked into the image so embeddings work on
# every deploy with no runtime HuggingFace dependency. The SHA resolves a
# moving HF `main` ref to an immutable commit. To bump it: pick a newer commit,
# re-run the cosine-validation e2e test, then update here AND in
# scripts/fetch_embedding_model.py (the MODELS registry) in lockstep.
# Declared before the first FROM so both stages inherit it; changing it busts
# the model-fetch layer cache and its runtime ENV together.
#
# Only e5-base is baked. To run a different family (e.g. BGE-M3) fetch it into
# the image — add a fetch step below using scripts/fetch_embedding_model.py
# --model bge-m3 — and point the EMBEDDING_* env at it.
ARG EMBEDDING_E5_REVISION=d128750597153bb5987e10b1c3493a34e5a4502a

# ── Stage: fetch the embedding models ────────────────────────────────────
# INTERIM: this fetches from HuggingFace at *build* time, pinned by revision.
# ADR-014 ultimately wants the artifacts mirrored to an artifact store we
# control (e.g. an Azure Blob container) and pulled from there. When that
# mirror exists, replace the fetches below with a COPY/download from it — the
# rest of the image is unaffected.
FROM python:3.13-slim AS model
ARG EMBEDDING_E5_REVISION
COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /usr/local/bin/uv
WORKDIR /build
COPY scripts/fetch_embedding_model.py .
# --no-project ignores pyproject constraints, so keep these floors in sync.
RUN uv run --no-project --with "huggingface-hub>=1.10" \
        --with "certifi>=2026.10.19" \
        --with "filelock>=4.2.1" \
        python fetch_embedding_model.py --model e5-base \
        --revision "${EMBEDDING_E5_REVISION}" \
        --dest /models/multilingual-e5-base

# ── Runtime image ────────────────────────────────────────────────────────
FROM python:3.13-slim
ARG EMBEDDING_E5_REVISION
# The commit this image was built from. Passed with `--build-arg GIT_SHA=...`
# by the build/deploy workflows; defaults to "unknown" for a local
# `docker build` with no build-arg (e.g. the CI build-check job). Exposed at
# runtime via GET /v1/health so a live app names the exact commit it runs,
# independent of qfa.__version__ (which only changes on a semantic-release
# bump, not on every dev deploy).
ARG GIT_SHA=unknown
COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /usr/local/bin/uv
WORKDIR /app

# Force stdout/stderr unbuffered. Without this, Python block-buffers output
# that isn't attached to a TTY (always true in a container), so log lines can
# sit in a buffer indefinitely instead of reaching the App Service log
# pipeline in anything like real time.
ENV PYTHONUNBUFFERED=1 \
    GIT_SHA=${GIT_SHA}

# Model layer first: it's large and rarely changes, so keeping it above the
# frequently-churning app code means it stays cached (and isn't re-pushed)
# until the pinned revision changes. Only the default model (e5-base) is
# baked; the ENV below points at it. To run a different family, bake it in
# (add a fetch step in the model stage above) and override the EMBEDDING_*
# env accordingly.
COPY --from=model /models /app/models
ENV EMBEDDING_MODEL_PATH=/app/models/multilingual-e5-base/onnx/model_qint8_avx512_vnni.onnx \
    EMBEDDING_TOKENIZER_PATH=/app/models/multilingual-e5-base/tokenizer.json \
    EMBEDDING_REVISION_HASH=${EMBEDDING_E5_REVISION} \
    EMBEDDING_MODEL_KIND=e5 \
    EMBEDDING_DENSE_DIM=768 \
    EMBEDDING_MAX_TOKENS=512

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --no-editable --no-dev --frozen
COPY src/ src/
COPY alembic.ini ./
COPY alembic/ alembic/
COPY entrypoint.sh ./
RUN chmod +x entrypoint.sh && uv sync --no-editable --no-dev --frozen
EXPOSE 8000
ENTRYPOINT ["./entrypoint.sh"]
