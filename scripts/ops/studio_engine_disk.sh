#!/usr/bin/env bash
# The Studio engine in a folder on the media disk (deploy/compose.studio-engine-disk.yaml).
#
#   scripts/ops/studio_engine_disk.sh <folder>             the browser, if it is missing, and this checkout's page
#   scripts/ops/studio_engine_disk.sh <folder> browser     also replace the browser by the newest Debian package
#
# The folder then holds chromium-<version>/ with the libraries that the worker's image lacks, `browser` pointing
# to it, and one folder per version of the editor's drawing code. The worker takes the one it was made for, so a new
# version can be laid down before its release, and an older release still finds its own. Nothing is deleted.
#
# Debian checks the signatures of what it downloads. The download runs in a container with little CPU and slow
# writes, because other programs live on this server. Needs: docker, node (for the page), an aureon-music image.
set -euo pipefail
dir="$(realpath -m "${1:?folder}")"; what="${2:-page}"; image="${STUDIO_ENGINE_BASE:-aureon-music:dev}"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
mkdir -p "$dir"; umask 022
low=(nice -n 19 ionice -c3)
limits=(--cpus 0.5 --cpu-shares 64 --memory 700m)
disk="$(lsblk -no PKNAME "$(findmnt -nT "$dir" -o SOURCE)" 2>/dev/null | head -1 || true)"
[[ -n "$disk" ]] && limits+=(--device-write-bps "/dev/$disk:10mb")

if [[ "$what" == browser || ! -x "$dir/browser/run" ]]; then
  work="$(mktemp -d "$dir/.new-XXXXXX")"; chmod 755 "$work"; trap 'rm -rf -- "$work"' EXIT
  docker run --rm --user 0 "${limits[@]}" -v "$work:/out" -e OWNER="$(id -u):$(id -g)" --entrypoint bash "$image" -euc '
    apt-get update -qq; mkdir -p /out/debs /out/root; cd /out/debs; chown _apt .
    apt-get install -y --no-install-recommends --print-uris chromium-headless-shell fonts-liberation |
      sed -n "s/^'\''[^'\'']*'\'' \([^_ ]*\)_.*/\1/p" | sort -u | xargs apt-get download -qq
    for d in *.deb; do dpkg-deb -x "$d" /out/root; done
    dpkg-deb -f chromium-headless-shell_*.deb Version >/out/version; chown -R "$OWNER" /out'
  version="$(<"$work/version")"; name="chromium-${version//[^A-Za-z0-9.-]/_}"
  cat >"$work/root/run" <<RUN
#!/bin/sh
# Chromium headless $version for the Studio worker, with the libraries its image does not have.
D=\${0%/*}
LD_LIBRARY_PATH=\$D/usr/lib/x86_64-linux-gnu exec "\$D/usr/lib/chromium/chromium-headless-shell" "\$@"
RUN
  chmod 755 "$work/root/run"
  # Tried in a container like the worker's, before anything points to it.
  docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges --read-only --tmpfs /tmp \
    --user 10001 "${limits[@]}" -v "$work/root:/b:ro" --entrypoint /b/run "$image" --no-sandbox --version
  [[ -d "$dir/$name" ]] || mv "$work/root" "$dir/$name"
  ln -sfn "$name" "$dir/browser.new"; mv -T "$dir/browser.new" "$dir/browser"
fi

editor="$(sha256sum "$repo/studio-engine/SOURCES.sha256" | cut -c1-16)"
grep -q "^EDITOR = \"$editor\"$" "$repo/app/studio/engine.py" || { echo "engine.py names another version" >&2; exit 1; }
if [[ ! -f "$dir/$editor/index.html" ]]; then
  # Thousands of small files: built in the temporary folder, only the result (about 1 MB) goes to the media disk.
  build="$(mktemp -d)"; new="$dir/.page-$$"; trap 'rm -rf -- "${work:-$build}" "$build" "$new"' EXIT
  git -C "$repo" archive HEAD studio-engine | tar x -C "$build"
  (cd "$build/studio-engine" && "${low[@]}" npm ci --no-audit --no-fund --ignore-scripts >/dev/null && "${low[@]}" npm run build >/dev/null)
  cp -r "$build/studio-engine/dist" "$new"; chmod -R a+rX "$new"; mv -T "$new" "$dir/$editor"
fi
echo "ready: browser $(readlink "$dir/browser"), page $editor"
