#!/usr/bin/env bash
# The browser owns a loopback-only network namespace. The app joins it without
# exposing a port, receiving a default route or accessing a host data folder.
set -euo pipefail
cd "$(dirname "$0")/.."
app=${APP_IMAGE:-smartlilac-app:local}
browser=${PLAYWRIGHT_IMAGE:-smartlilac-playwright:local}
version=$(sed -nE 's/^playwright==([0-9]+\.[0-9]+\.[0-9]+)([[:space:]].*)?$/\1/p' backend/requirements.txt)
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
docker image inspect --format '{{.Id}} {{.Architecture}} {{.Size}} bytes' "$app" "$browser"

# Inspect the unstarted images. start.sh creates a key only in the disposable container.
for image in "$app" "$browser"; do
    docker run --pull=never --rm --network none --entrypoint sh "$image" -ec '
        test -z "${WEBUI_SECRET_KEY:-}${OPENAI_API_KEY:-}"
        for path in /app /opt /var/lib/open-webui; do
            if [ -d "$path" ]; then
                found=$(find "$path" \( -name .env -o -name .webui_secret_key -o -name "*.db" -o -name "*.sqlite" -o -name "*.sqlite3" \) -print -quit)
                test -z "$found" || { echo "Unexpected file: $found" >&2; exit 1; }
            fi
        done'
done

# Without a mount the app must still have a place for its database.
docker run --pull=never --rm --network none --entrypoint sh "$app" -ec 'test -w "$DATA_DIR"' ||
    { echo 'The app image has no writable data folder' >&2; exit 1; }

server=
web=
cleanup() {
    if [[ -n $web ]]; then docker rm -fv "$web" >/dev/null || true; fi
    if [[ -n $server ]]; then docker rm -fv "$server" >/dev/null || true; fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM

start=$SECONDS
server=$(docker run --pull=never -d --network none --shm-size=1g "$browser")
docker exec "$server" node -e '
    if (require("playwright/package.json").version !== process.argv[1]) {
        throw Error("Playwright server version differs from backend/requirements.txt");
    }
    const timer = setTimeout(() => process.exit(1), 10000);
    function probe() {
        const socket = require("net").connect(3000, "127.0.0.1");
        socket.once("connect", () => { clearTimeout(timer); socket.end(); });
        socket.once("error", () => setTimeout(probe, 100));
    }
    probe();
' "$version"
(( SECONDS - start <= 10 )) || { echo 'Playwright took over 10s' >&2; exit 1; }
echo "Playwright $version listening in $((SECONDS-start))s"

# Load the models and run Chromium before starting the full app, to avoid
# keeping two copies of BGE-M3 in memory on a small runner.
isolated=(--pull=never --network "container:$server" --shm-size=1g --tmpfs /var/lib/open-webui)
docker run --rm -i "${isolated[@]}" --entrypoint python "$app" - "$version" <<'PY'
from importlib.metadata import version
import os
from pathlib import Path
import secrets
import sys

assert version("playwright") == sys.argv[1], "Playwright app version differs from backend/requirements.txt"
assert os.environ["DATA_DIR"] == "/var/lib/open-webui"
assert not any(Path(os.environ["DATA_DIR"]).iterdir())
os.environ["WEBUI_SECRET_KEY"] = secrets.token_hex(32)

from playwright.sync_api import sync_playwright

with sync_playwright() as runtime:
    for mode in ("local", "remote"):
        browser = (runtime.chromium.launch() if mode == "local"
                   else runtime.chromium.connect("ws://127.0.0.1:3000", timeout=10000))
        try:
            page = browser.new_page()
            page.goto("data:text/html,<main></main><script>document.querySelector('main').textContent=6*7</script>")
            assert page.locator("main").inner_text(timeout=5000) == "42"
            print(f"{mode} Chromium executed JavaScript")
        finally:
            browser.close()

from open_webui.config import RAG_EMBEDDING_MODEL, WHISPER_MODEL, WHISPER_MODEL_DIR
from open_webui.routers.retrieval import get_ef, get_model_path
from faster_whisper import WhisperModel

assert RAG_EMBEDDING_MODEL == "BAAI/bge-m3"
assert Path(get_model_path(RAG_EMBEDDING_MODEL)).name == os.environ["BGE_REVISION"]
model = get_ef("", RAG_EMBEDDING_MODEL)
assert model is not None and model.encode("offline search").shape == (1024,)
print("BGE-M3 returned 1024 values")
del model
assert WHISPER_MODEL == "base"
ref = Path(WHISPER_MODEL_DIR) / "models--Systran--faster-whisper-base/refs/main"
assert ref.read_text().strip() == os.environ["WHISPER_REVISION"]
WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8", download_root=WHISPER_MODEL_DIR, local_files_only=True)
print("Whisper base loaded")
PY

web=$(docker run -d "${isolated[@]}" "$app")
start=$SECONDS
until docker exec "$web" curl -fsS --max-time 3 -o /dev/null http://127.0.0.1:8080/health 2>/dev/null; do
    if [[ $(docker inspect --format '{{.State.Running}}' "$web") != true ]] || (( SECONDS - start >= 300 )); then
        echo 'The offline app did not become healthy' >&2
        exit 1
    fi
    sleep 2
done
docker exec "$web" test -s /var/lib/open-webui/webui.db
echo "App initialized an empty data mount and passed /health in $((SECONDS-start))s"
