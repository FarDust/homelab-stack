#!/bin/sh
# Docker disk cleanup with retention of registry-pinned images.
#
# Images pulled by digest only have no tag, so `docker system prune` (without -a) and `docker image prune`
# treat them as dangling and delete them once no container uses them. A stopped Swarm service then needs a
# re-pull, which fails for withdrawn upstream images or private images without registry credentials
# (MinIO and MLflow stayed at 0/1 that way). Before any prune this script tags the images that must
# survive with `retained-<digest prefix>`, so every prune path on the node (this job, node-retention,
# docker-safe-prune) keeps them; as decided in docs/adr/deploy_source_binding_and_image_retention_adr.md
#
# Retained: on managers every image of a service spec and of its previous spec (rollback); on all nodes
# the newest RETAIN_PER_REPO digest-bearing images of each repository. In full mode, retained tags that
# are no longer wanted are released once the image is older than RELEASE_AFTER_HOURS. Every failure to
# establish the keep set stops the run before anything is released or pruned.
#
# On a node that runs node-retention, releasing and pruning also need its fresh `verify-images` answer: while a
# protected image is missing, drifted or unverified, nothing on the node may remove images
# (docs/adr/node_disk_retention_adr.md).
#
# Usage: image-retention.sh [retain|full]   retain = tag only (hourly); full = tag, release, prune (daily).
set -eu

MODE="${1:-full}"
RETAIN_PER_REPO="${RETAIN_PER_REPO:-3}"
RELEASE_AFTER_HOURS="${RELEASE_AFTER_HOURS:-72}"
TAG_PREFIX="retained-"
VERIFY_FILE="${VERIFY_FILE:-/metrics/node_retention.prom}"
VERIFY_MAX_AGE_SECONDS="${VERIFY_MAX_AGE_SECONDS:-3600}"

case "$MODE" in retain|full) ;; *) echo "usage: $0 [retain|full]" >&2; exit 2 ;; esac
for n in "$RETAIN_PER_REPO" "$RELEASE_AFTER_HOURS" "$VERIFY_MAX_AGE_SECONDS"; do
  case "$n" in ''|*[!0-9]*) echo "RETAIN_PER_REPO, RELEASE_AFTER_HOURS and VERIFY_MAX_AGE_SECONDS must be non-negative integers" >&2; exit 2 ;; esac
done

# Decimal normalisation: busybox arithmetic reads a leading zero as octal.
RETAIN_PER_REPO=$(expr "$RETAIN_PER_REPO" + 0)
RELEASE_AFTER_HOURS=$(expr "$RELEASE_AFTER_HOURS" + 0)

log() { echo "[$(date -Iseconds)] $*"; }

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
: > "$work/wanted"

# Keep "repo sha256:..." from an image reference "repo[:tag]@sha256:..." (registry ports survive).
spec_refs() {
  sed -n 's/^\([^@]*\)@\(sha256:[0-9a-f]\{64\}\)$/\1 \2/p' | sed 's/^\(.*\):[^:/]*\( sha256:\)/\1\2/'
}

# 1. Role from the engine itself; a manager must be able to read every spec, or nothing happens.
role=$(docker info --format '{{.Swarm.ControlAvailable}}') || { log "docker info failed; nothing changed"; exit 1; }
if [ "$role" = "true" ]; then
  ids=$(docker service ls -q) || { log "docker service ls failed on a manager; nothing changed"; exit 1; }
  for id in $ids; do
    refs=$(docker service inspect "$id" \
      --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}{{if .PreviousSpec}} {{.PreviousSpec.TaskTemplate.ContainerSpec.Image}}{{end}}') \
      || { log "docker service inspect $id failed; nothing changed"; exit 1; }
    for ref in $refs; do echo "$ref"; done | spec_refs >> "$work/wanted"
  done
  log "service spec references: $(wc -l < "$work/wanted")"
else
  log "not a manager: retaining the newest ${RETAIN_PER_REPO} digests per repository"
fi

# 2. Newest digest-bearing images of each repository (image ls lists newest first).
docker image ls --digests --format '{{.Repository}} {{.Digest}}' > "$work/images"
awk -v keep="$RETAIN_PER_REPO" '$1 != "<none>" && $2 ~ /^sha256:/ && !seen[$1 " " $2]++ { if (++n[$1] <= keep) print $1, $2 }' \
  "$work/images" >> "$work/wanted"

# 3. Tag every wanted image present on this node; a failed tag stops the run (no pipeline hides it).
sort -u "$work/wanted" > "$work/wanted.sorted"
: > "$work/keep.raw"
while read -r repo digest; do
  [ -n "$repo" ] || continue
  docker image inspect "$repo@$digest" >/dev/null 2>&1 || continue  # not pulled on this node
  tag="$TAG_PREFIX$(echo "$digest" | cut -c8-19)"
  docker tag "$repo@$digest" "$repo:$tag"
  echo "$repo:$tag" >> "$work/keep.raw"
done < "$work/wanted.sorted"
sort -u "$work/keep.raw" > "$work/keep"
log "retained tags: $(wc -l < "$work/keep")"

[ "$MODE" = full ] || exit 0

# 4. Protected images. node-retention rewrites this file every 10 minutes; a missing gauge or an old timestamp means
# the answer is unknown, which counts as a violation. Without the file the node has no protected images to verify.
gauge() { sed -n "s/^$1{[^}]*} \([0-9][0-9]*\)\$/\1/p" "$VERIFY_FILE" | tail -n 1; }
if [ -e "$VERIFY_FILE" ]; then
  images_ok=$(gauge node_retention_protected_images_ok)
  checked=$(gauge node_retention_last_check_timestamp_seconds)
  age=$(( $(date -u +%s) - ${checked:-0} ))
  if [ "$images_ok" != 1 ] || [ "$age" -gt "$VERIFY_MAX_AGE_SECONDS" ]; then
    log "protected images not verified (ok=${images_ok:-missing}, checked ${age}s ago); nothing released or pruned." \
      "Run node-retention verify-images on this node"
    exit 1
  fi
  log "protected images verified ${age}s ago"
else
  log "no node-retention on this node; no protected images to verify"
fi

# 5. Release stale retained tags of images older than RELEASE_AFTER_HOURS (same age rule as the prune).
now=$(date -u +%s)
docker image ls --format '{{.Repository}}:{{.Tag}}' > "$work/all_tags"
grep ":$TAG_PREFIX" "$work/all_tags" | sort -u > "$work/present" || true
comm -23 "$work/present" "$work/keep" > "$work/stale"
while read -r stale; do
  created=$(docker image inspect "$stale" --format '{{.Created}}' | cut -c1-19 | tr 'T' ' ')
  epoch=$(date -u -d "$created" +%s 2>/dev/null) || { log "kept $stale (unreadable creation time)"; continue; }
  if [ $((now - epoch)) -lt $((RELEASE_AFTER_HOURS * 3600)) ]; then log "kept $stale (younger than ${RELEASE_AFTER_HOURS}h)"; continue; fi
  if docker image rm "$stale" >/dev/null 2>&1; then log "released $stale"; else log "kept $stale (in use)"; fi
done < "$work/stale"

# 6. Docker's own prunes; tagged images are never dangling. Both run even if one fails.
rc=0
docker system prune -f --filter "until=${RELEASE_AFTER_HOURS}h" 2>&1 || { rc=$?; log "system prune failed"; }
# DOCKER_BUILDKIT=0 keeps the Engine endpoint /build/prune: buildx prune uses /grpc, which the manager refuses
# (docs/adr/manager_build_refusal_adr.md).
DOCKER_BUILDKIT=0 docker builder prune -af 2>&1 || { rc=$?; log "builder prune failed"; }
exit "$rc"
