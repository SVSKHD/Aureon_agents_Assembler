#!/usr/bin/env bash
# Backup / restore of the HDD artifact store (Phase 5 E; docs/platform/PHASE_5_ARTIFACT_STORE.md).
#
#   scripts/ops/artifact-backup.sh                # mirror the store into BACKUP_DIR/artifacts-mirror
#   scripts/ops/artifact-backup.sh --dry-run      # show what would be copied
#   scripts/ops/artifact-backup.sh --restore      # copy back files missing from the store
#
# The metadata (ai.blob_objects: owner, agent, size, sha256) is in the nightly database dump
# (schema ai). The bytes are mirrored here with rsync at ARTIFACT_BACKUP_BWLIMIT_KBPS (default
# 20000 KB/s) so the copy never competes with production writes on the HDD. The mirror is
# append-only: files removed from the store (retention, user deletes) are NOT removed from
# it automatically. --restore never overwrites a file that exists in the store
# (--ignore-existing); afterwards run `python -m app.workers.artifact_store --verify`, which
# re-hashes every object against the sha256 recorded in Postgres.
# Fail closed: refuses when the HDD marker is missing or the store root is not on the HDD.
set -euo pipefail
umask 027

# shellcheck source=scripts/ops/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

MODE=backup
DRY=()
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY=(--dry-run --itemize-changes) ;;
    --restore) MODE=restore ;;
    -h | --help)
      sed -n '2,16p' "$0"
      exit 0
      ;;
    *) die "unknown argument: $arg" 2 ;;
  esac
done

require_cmd rsync realpath
require_hdd
require_backup_dir
STORE="${ARTIFACT_STORE_ROOT:-$DATA_ROOT/ai-storage/artifacts}"
MIRROR="$BACKUP_DIR/artifacts-mirror"
BW="${ARTIFACT_BACKUP_BWLIMIT_KBPS:-20000}"
[[ "$BW" =~ ^[0-9]+$ && "$BW" -ge 100 ]] || die "ARTIFACT_BACKUP_BWLIMIT_KBPS must be >= 100" 2
path_is_under "$STORE" "$DATA_ROOT" || die "artifact store $STORE is not under DATA_ROOT" 4
[[ -d "$STORE" ]] || die "artifact store $STORE does not exist" 4
[[ "$(stat -c %d -- "$(real_path "$STORE")")" == "$(stat -c %d -- "$DATA_ROOT/$DATA_ROOT_MARKER")" ]] ||
  die "artifact store $STORE is not on the HDD filesystem" 4

opts=(--archive --bwlimit="$BW" --exclude=/.tmp/ "${DRY[@]}")
if [[ "$MODE" == backup ]]; then
  mkdir -p -- "$MIRROR"
  log "artifact mirror: $STORE -> $MIRROR (bwlimit ${BW} KB/s)"
  rsync "${opts[@]}" -- "$STORE/" "$MIRROR/"
else
  [[ -d "$MIRROR" ]] || die "no mirror at $MIRROR" 3
  log "artifact restore: $MIRROR -> $STORE (missing files only, bwlimit ${BW} KB/s)"
  rsync "${opts[@]}" --ignore-existing -- "$MIRROR/" "$STORE/"
  log "now verify: python -m app.workers.artifact_store --verify --limit 100000"
fi
log "artifact $MODE done"
