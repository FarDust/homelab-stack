#!/bin/sh
# Forced command of the feed's dedicated SSH key: accepts the feed files into one fixed directory, nothing else.
# As decided in docs/adr/open_prs_feed_adr.md. authorized_keys line (one line, directory as the only argument):
#   restrict,command="/usr/local/bin/open-prs-feed-receive.sh /srv/ci-user/ci-fallback" ssh-ed25519 AAAA... open-prs-feed
# The client sends `open-prs-feed-put <name> <size>` and the bytes on stdin (OPEN_PRS_FEED_SSH_FORCED_COMMAND=true).
set -eu

dir=${1:?usage: open-prs-feed-receive.sh <directory>}
max_bytes=4194304
refuse() { echo "open-prs-feed-receive: $1" >&2; exit 2; }

# Split on spaces only, without expanding globs; the words are compared, never evaluated.
set -f
IFS=' '
# shellcheck disable=SC2086
set -- ${SSH_ORIGINAL_COMMAND:-}
[ "$#" -eq 3 ] && [ "$1" = open-prs-feed-put ] || refuse "only 'open-prs-feed-put <name> <size>' is allowed"
name=$2 want=$3
case "$name" in open-prs.json|open-prs.detail.json|service-images.json) ;; *) refuse "file name is not allowed" ;; esac
case "$want" in ''|*[!0-9]*|????????*) refuse "size is not a number of at most 7 digits" ;; esac
[ "$want" -le "$max_bytes" ] || refuse "size is over $max_bytes bytes"

umask 022
tmp=$(mktemp "$dir/.$name.XXXXXX")
trap 'rm -f "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
head -c "$((max_bytes + 1))" > "$tmp"
got=$(wc -c < "$tmp")
[ "$got" -eq "$want" ] || { echo "size $got != $want" >&2; exit 3; }
chmod 0644 "$tmp"
mv -f "$tmp" "$dir/$name"
trap - EXIT
