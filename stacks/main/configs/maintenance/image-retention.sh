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
# Retained: every image a service spec references (managers only; workers cannot read specs) and the
# newest RETAIN_PER_REPO digest-bearing images of each repository (all nodes). Stale retained tags are
# released so old versions become prunable again. Untagged leftovers without a registry digest are pruned
# as before.
#
# Usage: image-retention.sh [retain|full]   retain = tags only (hourly); full = tags, then prunes (daily).
set -eu

MODE="${1:-full}"
RETAIN_PER_REPO="${RETAIN_PER_REPO:-3}"
PRUNE_UNTIL="${PRUNE_UNTIL:-72h}"
TAG_PREFIX="retained-"

case "$MODE" in retain|full) ;; *) echo "usage: $0 [retain|full]" >&2; exit 2 ;; esac
case "$RETAIN_PER_REPO" in ''|*[!0-9]*) echo "RETAIN_PER_REPO must be a non-negative integer" >&2; exit 2 ;; esac

log() { echo "[$(date -Iseconds)] $*"; }

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# 1. Service-spec references as "repo sha256:..." (tag dropped); only managers can list services.
: > "$work/wanted"
if docker node ls >/dev/null 2>&1; then
  # A manager that cannot list its services must not prune: the spec references would be missing.
  ids=$(docker service ls -q) || { log "docker service ls failed on a manager; nothing pruned"; exit 1; }
  for id in $ids; do
    docker service inspect "$id" --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}'
  done | sed -n 's/^\([^@]*\)@\(sha256:[0-9a-f]\{64\}\)$/\1 \2/p' \
       | sed 's/^\(.*\):[^:/]*\( sha256:\)/\1\2/' >> "$work/wanted"
  log "service spec references: $(wc -l < "$work/wanted")"
else
  log "not a manager: service specs unavailable, retaining the newest ${RETAIN_PER_REPO} per repository"
fi

# 2. Newest digest-bearing images of each repository (image ls lists newest first).
docker image ls --digests --format '{{.Repository}} {{.Digest}}' \
  | awk -v keep="$RETAIN_PER_REPO" '$1 != "<none>" && $2 ~ /^sha256:/ && !seen[$1 " " $2]++ { if (++n[$1] <= keep) print $1, $2 }' \
  >> "$work/wanted"

# 3. Tag every wanted image that is present on this node.
sort -u "$work/wanted" | while read -r repo digest; do
  [ -n "$repo" ] || continue
  if docker image inspect "$repo@$digest" >/dev/null 2>&1; then
    tag="$TAG_PREFIX$(echo "$digest" | cut -c8-19)"
    docker tag "$repo@$digest" "$repo:$tag"
    echo "$repo:$tag"
  fi
done | sort -u > "$work/keep"
log "retained tags: $(wc -l < "$work/keep")"

# 4. Release retained tags that are no longer wanted; an image still in use stays until its next run.
docker image ls --format '{{.Repository}}:{{.Tag}}' | grep ":$TAG_PREFIX" | sort -u > "$work/present" || true
comm -23 "$work/present" "$work/keep" | while read -r stale; do
  if docker image rm "$stale" >/dev/null 2>&1; then log "released $stale"; else log "kept $stale (in use)"; fi
done

[ "$MODE" = full ] || exit 0

# 5. Docker's own prunes; tagged images are never dangling.
docker system prune -f --filter "until=$PRUNE_UNTIL" 2>&1
docker builder prune -af 2>&1
