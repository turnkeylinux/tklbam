#!/bin/bash
# Run only inside a disposable container dedicated to this test.
set -euo pipefail
[[ $# == 2 ]] || { echo 'usage: port-compatibility.sh baseline|candidate|regtest FIXTURE_DIR' >&2; exit 2; }
mode=$1
fixture=$(realpath "$2")
[[ -f /run/.containerenv && -f "$fixture/.tklbam-port-fixture" ]] || { echo 'requires a disposable Podman guest and marked fixture directory' >&2; exit 2; }
case "$fixture" in /|/var|/var/tmp|/tmp) echo 'fixture directory too broad' >&2; exit 2;; esac
case "$mode" in
baseline)
  [[ ! -e "$fixture/registry" && ! -e "$fixture/archive" ]] || { echo 'baseline already exists' >&2; exit 2; }
  export TKLBAM_REGISTRY="$fixture/registry"
  mkdir -p "$fixture/data" "$fixture/archive" "$fixture/results"
  mkdir -p /var/lib/turnkey-hub /var/lib/hubdns
  printf source-hub > /var/lib/turnkey-hub/port-fixture-marker
  printf source-hubdns > /var/lib/hubdns/port-fixture-marker
  tklbam-init --solo --force-profile=empty > "$fixture/results/init.log" 2>&1
  tklbam-escrow -P "$fixture/key.escrow" > "$fixture/results/escrow.log" 2>&1
  printf first > "$fixture/data/first"
  printf old > "$fixture/data/spaced café"
  ln -s first "$fixture/data/link"
  chmod 640 "$fixture/data/first"
  chown 1234:1234 "$fixture/data/first"
  tklbam-backup --address="file://$fixture/archive" --full-backup=30D --skip-database --skip-packages -- "$fixture/data" /var/lib/turnkey-hub/port-fixture-marker /var/lib/hubdns/port-fixture-marker > "$fixture/results/full.log" 2>&1
  full=$(basename "$(find "$fixture/archive" -name 'duplicity-full.*.manifest.gpg' -print -quit)" | cut -d. -f2)
  [[ -n "$full" ]] || { echo 'full archive missing' >&2; exit 1; }
  sleep 2
  printf changed > "$fixture/data/first"
  chown 0:0 "$fixture/data/first"
  rm "$fixture/data/spaced café"
  printf added > "$fixture/data/added"
  tklbam-backup --address="file://$fixture/archive" --full-backup=30D --skip-database --skip-packages -- "$fixture/data" /var/lib/turnkey-hub/port-fixture-marker /var/lib/hubdns/port-fixture-marker > "$fixture/results/incremental.log" 2>&1
  find "$fixture/archive" -name "duplicity-inc.$full.to.*.manifest.gpg" | grep -q .
  stamp="${full:0:4}-${full:4:2}-${full:6:2}T${full:9:2}:${full:11:2}:${full:13:2}"
  tklbam-restore --address="file://$fixture/archive" --keyfile="$fixture/key.escrow" --time="$stamp" --raw-download="$fixture/results/full" > "$fixture/results/restore-full.log" 2>&1
  tklbam-restore --address="file://$fixture/archive" --keyfile="$fixture/key.escrow" --raw-download="$fixture/results/head" > "$fixture/results/restore-head.log" 2>&1
  old="$fixture/results/full$fixture/data"; head="$fixture/results/head$fixture/data"
  [[ $(cat "$old/first") == first && $(cat "$old/spaced café") == old && $(readlink "$old/link") == first && $(stat -c %a:%u:%g "$old/first") == 640:1234:1234 ]]
  [[ $(cat "$head/first") == changed && $(cat "$head/added") == added && ! -e "$head/spaced café" && $(readlink "$head/link") == first && $(stat -c %a:%u:%g "$head/first") == 640:0:0 ]]
  # Restore into this disposable guest and verify destination Hub identity survives.
  printf destination-hub > /var/lib/turnkey-hub/port-fixture-marker
  printf destination-hubdns > /var/lib/hubdns/port-fixture-marker
  printf overwritten > "$fixture/data/first"
  tklbam-restore --address="file://$fixture/archive" --keyfile="$fixture/key.escrow" --time="$stamp" --noninteractive --force --skip-database --skip-packages --limits="$fixture/data /var/lib/turnkey-hub /var/lib/hubdns" > "$fixture/results/managed-restore.log" 2>&1
  [[ $(cat "$fixture/data/first") == first && $(cat /var/lib/turnkey-hub/port-fixture-marker) == destination-hub && $(cat /var/lib/hubdns/port-fixture-marker) == destination-hubdns ]]
  # Return source tree to the incremental head for the candidate append.
  cp -a "$head/." "$fixture/data/"
  rm -f "$fixture/data/spaced café"
  cp -a "$fixture/archive" "$fixture/archive-original"
  printf '%s\n' "$full" > "$fixture/results/full-timestamp"
  mkdir "$fixture/packets"
  (cd /usr/lib/tklbam && LD_LIBRARY_PATH=/usr/lib/tklbam-pypy2/bin /usr/lib/tklbam-pypy2/bin/pypy - "$fixture" <<'PYCODE'
import _init_sys_path
import keypacket, os, sys
fixture = sys.argv[1]
secret = open(os.path.join(fixture, 'registry/secret'), 'rb').read().strip()
for name, phrase in [('empty', ''), ('ascii', 'fixture-passphrase'), ('utf8', 'caf\xc3\xa9-fixture')]:
    packet = keypacket.fmt(secret, phrase)
    assert keypacket.parse(packet, phrase) == secret
    open(os.path.join(fixture, 'packets', name), 'wb').write(packet)
    try: keypacket.parse(packet, 'wrong')
    except Exception: pass
    else: raise AssertionError('wrong passphrase accepted')
PYCODE
  )
  command -v mariadb >/dev/null && mariadb -N -e 'SELECT 1' >/dev/null || { echo 'running MariaDB required' >&2; exit 1; }
  mariadb -e "CREATE DATABASE tklbam_port_fixture; CREATE TABLE tklbam_port_fixture.items (id INT PRIMARY KEY, value VARCHAR(32)); INSERT INTO tklbam_port_fixture.items VALUES (1, 'baseline')"
  tklbam-backup --dump="$fixture/db-dump" --skip-files --skip-packages -- mysql:tklbam_port_fixture > "$fixture/results/db-backup.log" 2>&1
  mariadb -e "UPDATE tklbam_port_fixture.items SET value='changed' WHERE id=1"
  tklbam-restore "$fixture/db-dump" --noninteractive --force --skip-files --skip-packages --limits='mysql:tklbam_port_fixture' > "$fixture/results/db-restore.log" 2>&1
  [[ $(mariadb -N -e 'SELECT value FROM tklbam_port_fixture.items WHERE id=1') == baseline ]]
  mkdir "$fixture/state"
  cp -a /etc/tklbam "$fixture/state/config"
  cp -a "$fixture/registry" "$fixture/state/registry"
  cp -a /etc/cron.daily/tklbam-backup "$fixture/state/cron-entry"
  stat -c '%a %u %g %n' "$fixture/state/cron-entry" "$fixture/state/config/conf" "$fixture/state/registry" > "$fixture/results/state-metadata"
  echo 'File archive, escrow packets and MariaDB baseline passed. Run separate PostgreSQL and Hub/S3 fixtures.'
  ;;
regtest)
  command -v faketime >/dev/null && command -v fakeroot >/dev/null || { echo 'faketime and fakeroot are required' >&2; exit 1; }
  source_dir=$(cd "$(dirname "$0")/.." && pwd)
  work=$(mktemp -d "$fixture/regtest.XXXXXX")
  cp -a "$source_dir/regtest/." "$work/"
  # Capture each result before the legacy script deletes or overwrites it.
  mkdir "$work/cases"
  sed -i '/    result="\$REF\/results\//i\    if [ -f "$1" ]; then cp "$1" "$PORT_CASES/$test_count"; else touch "$PORT_CASES/$test_count.missing"; fi' "$work/functions.sh"
  set +e
  (cd "$work" && PORT_CASES="$work/cases" BIN=/usr/lib/tklbam faketime -f '2000-1-1 00:00:00' fakeroot ./_regtest.sh) > "$work/output.log" 2>&1
  status=$?
  set -e
  [[ $status == 0 && $(grep -c '^OK: [0-9][0-9]* - ' "$work/output.log") == 23 ]] || { echo "regtest incomplete; evidence: $work/output.log" >&2; exit 1; }
  for n in $(seq 1 23); do
    [[ -f "$work/cases/$n" || -f "$work/cases/$n.missing" ]] || { echo "missing case $n" >&2; exit 1; }
  done
  reference="$fixture/regtest-shipped"
  if [[ ! -d "$reference" ]]; then
    [[ $(dpkg-query -W -f='${Version}' tklbam) == 1.5.8 ]] || { echo 'shipped 1.5.8 is required to capture comparator' >&2; exit 1; }
    mkdir "$reference"
    cp -a "$work/cases" "$reference/"
    cp "$work/output.log" "$reference/output.log"
    cp -a "$work/ref/results" "$reference/references"
    grep -Fq "TypeError: unsupported operand type(s) for +: 'EtcPasswd' and 'str'" "$work/output.log" || { echo 'expected shipped merge-userdb exception absent' >&2; exit 1; }
    [[ -f "$work/cases/16.missing" ]] || { echo 'unexpected shipped group result' >&2; exit 1; }
    echo "Shipped comparator captured at $reference; inspect baseline failures" >&2
    grep '^FAIL:' "$work/output.log" || :
    exit 0
  fi
  diff -qr "$reference/references" "$work/ref/results" >/dev/null || { echo 'checked-in regression references changed' >&2; exit 1; }
  installed_version=$(dpkg-query -W -f='${Version}' tklbam)
  if [[ $installed_version != 1.5.8 ]]; then
    python3 "$source_dir/tests/port_userdb_compare.py" "$work/ref" "$work/cases" || {
      echo "merge-userdb cases 15-17 differ; evidence: $work" >&2; exit 1;
    }
  fi
  for n in $(seq 1 23); do
    if [[ $installed_version != 1.5.8 && ( $n == 15 || $n == 16 || $n == 17 ) ]]; then continue; fi
    actual="$work/cases/$n"
    expected=$(find "$work/ref/results" -maxdepth 1 -name "$n:*" -print)
    [[ -n "$expected" ]] || { echo "missing original reference for case $n" >&2; exit 1; }
    if [[ -f "$actual" ]] && cmp -s "$actual" "$expected"; then continue; fi
    if [[ $n != 15 && $n != 16 && $n != 17 || $(dpkg-query -W -f='${Version}' tklbam) == 1.5.8 ]]; then
      if [[ -f "$actual" && -f "$reference/cases/$n" ]] && cmp -s "$actual" "$reference/cases/$n"; then continue; fi
    fi
    if [[ -f "$actual.missing" && $n == 16 && $(dpkg-query -W -f='${Version}' tklbam) == 1.5.8 ]] && grep -Fq "TypeError: unsupported operand type(s) for +: 'EtcPasswd' and 'str'" "$work/output.log" && [[ -f "$reference/cases/16.missing" ]]; then continue; fi
    if [[ -f "$actual.missing" ]]; then echo "regtest case $n produced no result; evidence: $work" >&2; exit 1; fi
    echo "regtest case $n differs from both original and shipped comparator; evidence: $work" >&2
    exit 1
  done
  echo "All 23 cases match their required comparators; evidence: $work"
  ;;
candidate)
  export TKLBAM_REGISTRY="$fixture/registry"
  [[ -f "$fixture/key.escrow" && -d "$fixture/archive-original" && -f "$fixture/results/full-timestamp" ]] || { echo 'shipped baseline is required' >&2; exit 1; }
  [[ ! -e "$fixture/candidate" ]] || { echo 'candidate results already exist' >&2; exit 1; }
  diff -qr "$fixture/state/config" /etc/tklbam >/dev/null
  diff -qr "$fixture/state/registry" "$fixture/registry" >/dev/null
  cmp -s "$fixture/state/cron-entry" /etc/cron.daily/tklbam-backup
  [[ $(stat -c '%a:%u:%g' "$fixture/state/config/conf") == $(stat -c '%a:%u:%g' /etc/tklbam/conf) ]]
  [[ $(stat -c '%a:%u:%g' "$fixture/state/registry") == $(stat -c '%a:%u:%g' "$fixture/registry") ]]
  [[ $(stat -c '%a:%u:%g' "$fixture/state/cron-entry") == $(stat -c '%a:%u:%g' /etc/cron.daily/tklbam-backup) ]]
  mkdir "$fixture/candidate"
  cp -a "$fixture/archive-original" "$fixture/candidate/archive"
  full=$(cat "$fixture/results/full-timestamp")
  stamp="${full:0:4}-${full:4:2}-${full:6:2}T${full:9:2}:${full:11:2}:${full:13:2}"
  address="file://$fixture/candidate/archive"
  tklbam-restore --address="$address" --keyfile="$fixture/key.escrow" --time="$stamp" --raw-download="$fixture/candidate/full" > "$fixture/candidate/full.log" 2>&1
  tklbam-restore --address="$address" --keyfile="$fixture/key.escrow" --raw-download="$fixture/candidate/head" > "$fixture/candidate/head.log" 2>&1
  old="$fixture/candidate/full$fixture/data"; head="$fixture/candidate/head$fixture/data"
  [[ $(cat "$old/first") == first && $(cat "$old/spaced café") == old && $(readlink "$old/link") == first && $(stat -c %a:%u:%g "$old/first") == 640:1234:1234 ]]
  [[ $(cat "$head/first") == changed && $(cat "$head/added") == added && ! -e "$head/spaced café" && $(readlink "$head/link") == first && $(stat -c %a:%u:%g "$head/first") == 640:0:0 ]]
  printf candidate > "$fixture/data/first"
  tklbam-backup --address="$address" --full-backup=30D --skip-database --skip-packages -- "$fixture/data" > "$fixture/candidate/backup.log" 2>&1
  [[ $(find "$fixture/candidate/archive" -name 'duplicity-inc.*.manifest.gpg' | wc -l) -ge 2 ]]
  tklbam-restore --address="$address" --keyfile="$fixture/key.escrow" --raw-download="$fixture/candidate/new-head" > "$fixture/candidate/new-head.log" 2>&1
  [[ $(cat "$fixture/candidate/new-head$fixture/data/first") == candidate ]]
  echo 'Candidate file chain restored and extended; run the remaining qualification fixtures separately.'
  ;;
*) echo 'unknown mode' >&2; exit 2;;
esac
