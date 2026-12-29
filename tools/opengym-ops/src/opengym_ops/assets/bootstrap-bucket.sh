#!/bin/sh
# Runs inside the pinned RustFS client image, started by `opengym-ops bootstrap-bucket` as a one-off Swarm job.
# Creates the versioned backup bucket and its limited key, then proves with that key that a snapshot cannot be deleted
# and that an overwritten object can be read back. As decided in docs/adr/opengym_stack_adr.md
set -eu
: "${BUCKET:?}" "${POLICY_JSON:?}"
ENDPOINT=${ENDPOINT:-http://rustfs:9000}
SECRETS=${SECRETS_DIR:-/run/secrets}
umask 077
export HOME=${WORK_DIR:-/tmp}/rc
mkdir -p "$HOME"
trap 'rm -rf "$HOME"' EXIT
read_secret() { tr -d '\r\n' < "$SECRETS/$1"; }
fail() { echo "FAILED: $*" >&2; exit 1; }
KEY=$(read_secret s3_access_key)

rc -q alias set root "$ENDPOINT" "$(read_secret rustfs_access_key)" "$(read_secret rustfs_secret_key)" > /dev/null
rc -q bucket list root/ --json > "$HOME/buckets"
grep -q "\"$BUCKET/*\"" "$HOME/buckets" || rc -q bucket create "root/$BUCKET"
rc -q bucket version enable "root/$BUCKET"
printf '%s' "$POLICY_JSON" > "$HOME/policy.json"
rc -q admin user add root "$KEY" "$(read_secret s3_secret_key)"
rc -q admin policy create root "$BUCKET" "$HOME/policy.json"
rc -q admin policy attach root "$BUCKET" --user "$KEY"
rc -q alias set limited "$ENDPOINT" "$KEY" "$(read_secret s3_secret_key)" > /dev/null

# The proof uses its own prefix with the same rights as a snapshot; the root key removes nothing.
PROOF="$BUCKET/live/bootstrap-proof/object"
printf first | rc -q pipe "limited/$PROOF" || fail "the limited key cannot write"
printf second | rc -q pipe "limited/$PROOF" || fail "the limited key cannot overwrite"
[ "$(rc -q cat "limited/$PROOF")" = second ] || fail "the limited key cannot read back"
FIRST=$(rc version list "root/$PROOF" --json | tr '{' '\n' | sed -n 's/.*"version_id" *: *"\([^"]*\)".*/\1/p' | tail -1)
[ -n "$FIRST" ] || fail "no object versions are listed"
[ "$(rc -q cat --version-id "$FIRST" "root/$PROOF")" = first ] || fail "the overwritten version cannot be recovered"
for attempt in "" "--version-id $FIRST" "--versions" "--purge"; do
  # shellcheck disable=SC2086 # the options are split on purpose
  if ANSWER=$(rc -q rm --force $attempt "limited/$PROOF" 2>&1); then fail "the limited key can delete a snapshot (${attempt:-plain})"; fi
  # Any other error, such as a timeout, proves nothing.
  case "$ANSWER" in *"code: AccessDenied"*) ;; *) fail "the delete (${attempt:-plain}) failed for another reason: $ANSWER" ;; esac
done
if rc -q bucket version suspend "limited/$BUCKET" 2> /dev/null; then fail "the limited key can suspend versioning"; fi
# That error names no reason, so the effect is checked: another write must still add a version of its own.
versions() { rc version list "root/$PROOF" --json | tr '{' '\n' | grep '"version_id"'; }
BEFORE=$(versions | wc -l)
printf second | rc -q pipe "limited/$PROOF" || fail "the limited key cannot write any more"
[ "$(versions | wc -l)" -eq $((BEFORE + 1)) ] || fail "versioning no longer keeps every version"
if versions | grep -q '"version_id" *: *"null"'; then fail "versioning is suspended"; fi
[ "$(rc -q cat "root/$PROOF")" = second ] || fail "the object changed although every delete was refused"
[ "$(rc -q cat --version-id "$FIRST" "root/$PROOF")" = first ] || fail "the old version changed although every delete was refused"
printf lock | rc -q pipe "limited/$BUCKET/live/locks/bootstrap-proof" || fail "the limited key cannot write a lock"
rc -q rm --force "limited/$BUCKET/live/locks/bootstrap-proof" || fail "the limited key cannot remove its own lock"
echo "PROVED bucket=$BUCKET versioning=on snapshot_delete=refused overwrite=recoverable lock_delete=allowed"
