#!/usr/bin/env bash
# The recogniser of docs/61-studio-speech.md in a folder on the media disk (deploy/compose.studio-speech-disk.yaml).
#
#   scripts/ops/studio_speech_disk.sh <folder>
#
# The folder then holds site/ (faster-whisper and what it needs, for the Python of the worker's image) and models/en
# (Whisper small, 8-bit when it runs, about 650 MB of memory while it listens; docs/61 says why only English). Free software and a free model (both MIT).
# What is there already stays. Everything is fetched once, by version and checksum; listening needs no network.
set -euo pipefail
dir="$(realpath -m "${1:?folder}")"; image="${STUDIO_ENGINE_BASE:-aureon-music:dev}"
VERSION=1.2.1 MODEL=Systran/faster-whisper-small REVISION=536b0662742c02347bc0e980a01041f333bce120
mkdir -p "$dir/models"; umask 022
limits=(--cpus 0.5 --cpu-shares 64 --memory 700m)
disk="$(lsblk -no PKNAME "$(findmnt -nT "$dir" -o SOURCE)" 2>/dev/null | head -1 || true)"
[[ -n "$disk" ]] && limits+=(--device-write-bps "/dev/$disk:5mb")
work="$(mktemp -d "$dir/.new-XXXXXX")"; chmod 755 "$work"; trap 'rm -rf -- "$work"' EXIT

if [[ ! -d "$dir/site" ]]; then
  docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp "${limits[@]}" -v "$work:/out" --entrypoint python "$image" -m pip install \
    --quiet --no-cache-dir --only-binary :all: --target /out/site "faster-whisper==$VERSION"
  mv "$work/site" "$dir/site"
fi
if [[ ! -f "$dir/models/en/model.bin" ]]; then
  mkdir "$work/en"
  for f in config.json tokenizer.json vocabulary.txt model.bin; do
    curl -fsSL --limit-rate 5M --retry 3 -o "$work/en/$f" "https://huggingface.co/$MODEL/resolve/$REVISION/$f"
  done
  want="$(curl -fsSL "https://huggingface.co/api/models/$MODEL/revision/$REVISION?blobs=true" |
    python3 -c 'import json,sys; print(next(f["lfs"]["sha256"] for f in json.load(sys.stdin)["siblings"] if f["rfilename"] == "model.bin"))')"
  echo "$want  $work/en/model.bin" | sha256sum -c --quiet
  mv "$work/en" "$dir/models/en"
fi
# Tried in a container like the worker's, before anybody asks for it: a second of silence has no words.
docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges --read-only --tmpfs /tmp --user 10001 \
  --cpus 1 --cpu-shares 64 --memory 1900m -v "$dir:/s:ro" -v "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)/app/studio/speech_main.py:/m.py:ro" \
  --entrypoint sh "$image" -euc 'head -c 32000 /dev/zero >/tmp/a; python -I /m.py /s/site /s/models/en /tmp/a en 1 /tmp/o >/dev/null; cat /tmp/o'
echo; echo "ready: $dir"
