ARG APP_BASE
ARG PLAYWRIGHT_BASE
FROM ${PLAYWRIGHT_BASE} AS browsers
FROM ${APP_BASE} AS configured

# Keep the inherited model caches and the browser outside the persistent data mount.
ENV DATA_DIR=/var/lib/open-webui \
    PLAYWRIGHT_BROWSERS_PATH=/opt/chromium \
    RAG_EMBEDDING_MODEL=BAAI/bge-m3 \
    BGE_REVISION=5617a9f61b028005a4858fdac845db406aefb181 \
    RAG_EMBEDDING_MODEL_AUTO_UPDATE=false \
    WHISPER_REVISION=ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66 \
    WHISPER_MODEL_AUTO_UPDATE=false

FROM configured AS embeddings

# The app resolves the model by repository name. Point its offline "main"
# reference at the pinned snapshot without downloading the ONNX or training files.
RUN HF_HUB_DOWNLOAD_TIMEOUT=90 HF_HUB_ETAG_TIMEOUT=30 HF_HUB_DISABLE_XET=1 python - <<'PY'
import os
import time
from pathlib import Path
from httpx import TransportError
from huggingface_hub import hf_hub_download
from huggingface_hub.errors import HfHubHTTPError, LocalEntryNotFoundError

# Fail closed if the parent Dockerfile ever fetches a different Whisper release.
whisper = Path(os.environ["WHISPER_MODEL_DIR"]) / "models--Systran--faster-whisper-base"
assert (whisper / "refs/main").read_text().strip() == os.environ["WHISPER_REVISION"]
revision = os.environ["BGE_REVISION"]
for filename in (
    "config.json", "config_sentence_transformers.json", "modules.json",
    "1_Pooling/config.json", "sentence_bert_config.json", "tokenizer_config.json",
    "special_tokens_map.json", "sentencepiece.bpe.model", "tokenizer.json", "pytorch_model.bin",
):
    for attempt in range(3):
        try:
            path = hf_hub_download(os.environ["RAG_EMBEDDING_MODEL"], filename,
                                   revision=revision, cache_dir=os.environ["SENTENCE_TRANSFORMERS_HOME"])
            print("Downloaded", filename, flush=True)
            break
        except (TransportError, LocalEntryNotFoundError, HfHubHTTPError) as error:
            if attempt == 2:
                raise
            print("Retrying", filename, type(error).__name__, flush=True)
            time.sleep(2 ** attempt)
snapshot = Path(path).parent
assert snapshot.name == revision and (snapshot / "pytorch_model.bin").is_file()
refs = snapshot.parent.parent / "refs"
refs.mkdir(exist_ok=True)
(refs / "main").write_text(revision)
PY

# Download browser dependencies independently from the model. A failed
# transfer in one stage must not discard the completed layer in the other.
FROM configured
RUN printf '%s\n' 'Acquire::Retries "3";' 'Acquire::http::Timeout "25";' \
    'Acquire::http::Pipeline-Depth "0";' > /etc/apt/apt.conf.d/99-image-build \
    && python -m playwright install-deps chromium \
    && rm -f /etc/apt/apt.conf.d/99-image-build && rm -rf /var/lib/apt/lists/*
# Reuse the official distribution from the companion image. Only the Chromium
# binaries and FFmpeg are needed by the app. No browser CDN access is required.
RUN --mount=from=browsers,source=/ms-playwright,target=/browser-dist \
    mkdir -p "$PLAYWRIGHT_BROWSERS_PATH" \
    && cp -a /browser-dist/chromium-* /browser-dist/chromium_headless_shell-* \
        /browser-dist/ffmpeg-* "$PLAYWRIGHT_BROWSERS_PATH/"
COPY --from=embeddings /app/backend/data/cache/embedding/models/models--BAAI--bge-m3/ \
    /app/backend/data/cache/embedding/models/models--BAAI--bge-m3/
RUN mkdir -p "$DATA_DIR"
ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
