#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $(uname -m) == x86_64 ]] || { echo "Requires x86_64 Linux" >&2; exit 1; }
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
app="$work/Skydive.AppDir"
mkdir -p "$app" dist
cp packaging/appimage/{AppRun,skydive.desktop} "$app/"
cp assets/skydive-mark.png "$app/skydive.png"

uv python install 3.13
python=$(uv python find --managed-python --system 3.13)
prefix=$("$python" -I -c 'import sys; print(sys.base_prefix)')
cp -a "$prefix" "$app/usr"
site="$app/usr/lib/python3.13/site-packages"
# Resolve from project metadata without bundling the developer's virtualenv.
"$python" -I - <<'PY' > "$work/requirements.txt"
import tomllib
from pathlib import Path
project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
print(*project["dependencies"], *project["optional-dependencies"]["english"], sep="\n")
PY
uv pip install --python "$python" --target "$site" -r "$work/requirements.txt"
git ls-files -z skydive | tar --null -T - -cf - | tar -C "$site" -xf -
models="$site/skydive/voice/models"
english="$models/zipformer-en-2023-06-26"
mkdir -p "$english"
fetch() { curl -fsSL --retry 3 "$1" -o "$2"; }
silero=https://raw.githubusercontent.com/snakers4/silero-vad/446da2ad95fc90d67a3b12e12ea3f5410b9b3ec4
fetch "$silero/src/silero_vad/data/silero_vad.onnx" "$models/vad-v2.onnx"
fetch "$silero/LICENSE" "$models/Silero-LICENSE"
zipformer=https://huggingface.co/csukuangfj/sherpa-onnx-zipformer-en-2023-06-26/resolve/11a70a47ec5fd969c17b8d0818681d222a147781
for file in tokens.txt {encoder,decoder,joiner}-epoch-99-avg-1.int8.onnx README.md; do
    fetch "$zipformer/$file" "$english/$file"
done
fetch https://www.apache.org/licenses/LICENSE-2.0.txt "$english/LICENSE"
"$app/usr/bin/python3.13" -IB - <<'PY'
import numpy as np
from skydive.voice.engine import FRAME, SileroVad, ZipformerAsr
assert SileroVad().prob(np.zeros(FRAME)) < 0.2
ZipformerAsr().warm()
PY
tool=${APPIMAGETOOL:-appimagetool}
fetch https://github.com/AppImage/type2-runtime/releases/download/continuous/runtime-x86_64 "$work/runtime"
ARCH=x86_64 "$tool" --appimage-extract-and-run --runtime-file "$work/runtime" --no-appstream --comp zstd "$app" "$work/Skydive.AppImage"
mv "$work/Skydive.AppImage" dist/Skydive.AppImage
