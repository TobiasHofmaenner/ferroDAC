#!/bin/sh
# ferroDAC: nightly backup of the hub's Gitea repositories and shared records
# (DESIGN §23.8, OPS-1). Run from the hub host's user crontab, e.g.
#   17 1 * * *  $HOME/bin/ferrodac-backup.sh >> $HOME/backups/ferrodac/backup.log 2>&1
#
# Each run writes one folder <BACKUP_ROOT>/<UTC stamp>/:
#   gitea-bundles/<owner>__<repo>.bundle  git bundle --all of every non-empty repo,
#                                         verified inside the Gitea container
#   hub-records.tar.gz                    the hub's tags.json, samples.json,
#                                         tags.json.pre-refs and projects/ (incl.
#                                         docs and the .ycrdt room baselines)
#   gitea-dump.zip                        weekly (FERRODAC_GITEA_DUMP_WEEKDAY): a full
#                                         `gitea dump` (database, config, repos)
#   MANIFEST.txt                          sizes and SHA-256 of every file
# A run writes into <stamp>.partial and renames it only when everything succeeded,
# so a complete folder is a good backup. Folders older than KEEP_DAYS are removed;
# the newest good one is never removed. Only `docker exec` / `docker cp` into
# RUNNING containers: no container is started, stopped or created (a frozen
# systemd cannot start new containers). Restore: `git clone <file>.bundle <dir>`.
set -eu

BACKUP_ROOT=${FERRODAC_BACKUP_ROOT:-$HOME/backups/ferrodac}
GITEA=${FERRODAC_GITEA_CONTAINER:-ferrodac-gitea}
HUB=${FERRODAC_HUB_CONTAINER:-ferrodac-hub}
KEEP_DAYS=${FERRODAC_BACKUP_KEEP_DAYS:-14}
DUMP_WEEKDAY=${FERRODAC_GITEA_DUMP_WEEKDAY:-7}      # 1=Mon … 7=Sun (UTC); empty: never
TMP_IN=/tmp/ferrodac-backup                          # scratch dir INSIDE the containers

say() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
fail() { say "FAILED: $*"; exit 1; }

mkdir -p "$BACKUP_ROOT"
exec 9>"$BACKUP_ROOT/.lock"
if command -v flock >/dev/null 2>&1; then
  flock -n 9 || fail "another backup is still running"
fi

stamp=$(date -u +%Y%m%dT%H%M%SZ)
part="$BACKUP_ROOT/$stamp.partial"
dest="$BACKUP_ROOT/$stamp"
mkdir -p "$part/gitea-bundles"
cleanup() { docker exec -u git "$GITEA" rm -rf "$TMP_IN" >/dev/null 2>&1 || true; }
trap cleanup EXIT
say "backup $stamp → $dest"

running() { [ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" = "true" ]; }

# 1. every Gitea repository as a verified bundle
if running "$GITEA"; then
  docker exec -u git -e OUT="$TMP_IN" "$GITEA" sh -c '
    set -eu; rm -rf "$OUT"; mkdir -p "$OUT"; n=0; e=0
    for r in /data/git/repositories/*/*.git; do
      [ -d "$r" ] || continue
      name="$(basename "$(dirname "$r")")__$(basename "$r" .git)"
      if [ -z "$(git -C "$r" for-each-ref --count=1)" ]; then
        echo "  skip (empty): $name"; e=$((e+1)); continue
      fi
      git -C "$r" bundle create -q "$OUT/$name.bundle" --all
      git -C "$r" bundle verify -q "$OUT/$name.bundle" >/dev/null 2>&1 \
        || { echo "  bundle does not verify: $name" >&2; exit 1; }
      n=$((n+1))
    done
    echo "  bundles: $n verified, $e empty skipped"' || fail "gitea bundles"
  docker cp "$GITEA:$TMP_IN/." "$part/gitea-bundles/" >/dev/null || fail "copy bundles"
  docker exec -u git "$GITEA" rm -rf "$TMP_IN"
  # 2. weekly: a full gitea dump (database + config + repos)
  if [ -n "$DUMP_WEEKDAY" ] && [ "$(date -u +%u)" = "$DUMP_WEEKDAY" ]; then
    docker exec -u git -e OUT="$TMP_IN" "$GITEA" sh -c '
      set -eu; mkdir -p "$OUT"; cd "$OUT"
      gitea dump -c /data/gitea/conf/app.ini --type zip --file "$OUT/gitea-dump.zip" >/dev/null 2>&1' \
      || fail "gitea dump"
    docker cp "$GITEA:$TMP_IN/gitea-dump.zip" "$part/gitea-dump.zip" >/dev/null || fail "copy dump"
    docker exec -u git "$GITEA" rm -rf "$TMP_IN"
    say "  gitea dump: $(du -h "$part/gitea-dump.zip" | cut -f1)"
  fi
else
  fail "container $GITEA is not running"
fi

# 3. the hub's shared records and project folders (docs + room baselines)
if running "$HUB"; then
  docker exec "$HUB" sh -c '
    cd /data; set --
    for f in tags.json samples.json tags.json.pre-refs projects; do
      [ -e "$f" ] && set -- "$@" "$f"
    done
    [ $# -gt 0 ] || exit 3
    tar czf - "$@"' > "$part/hub-records.tar.gz" || fail "hub records"
  gzip -t "$part/hub-records.tar.gz" || fail "hub records archive is corrupt"
  say "  hub records: $(du -h "$part/hub-records.tar.gz" | cut -f1)"
else
  fail "container $HUB is not running"
fi

# 4. manifest, then publish the folder
( cd "$part" && find . -type f ! -name MANIFEST.txt | sort | while read -r f; do
    printf '%s  %s  %s\n' "$(sha256sum "$f" | cut -d' ' -f1)" "$(wc -c < "$f" | tr -d ' ')" "$f"
  done ) > "$part/MANIFEST.txt"
mv "$part" "$dest"
printf '%s\n' "$stamp" > "$BACKUP_ROOT/LAST_OK"
say "  done: $(find "$dest" -type f | wc -l) files, $(du -sh "$dest" | cut -f1)"

# 5. retention: complete folders older than KEEP_DAYS (never the newest), and
#    leftover .partial folders older than a day
find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d -name '20*Z' -mtime +"$KEEP_DAYS" \
  ! -name "$stamp" -exec rm -rf {} +
find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d -name '20*Z.partial' -mtime +1 \
  -exec rm -rf {} +
