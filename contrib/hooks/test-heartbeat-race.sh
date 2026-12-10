#!/usr/bin/env bash
# Deterministic swap-race tests for the source-mirror sync (review 2.1;
# 2026-12-10: "wrapping one step so the swap happens at a chosen point").
#
# The swap is injected by PATH shims for mkdir and rsync, so it happens at an
# exact named point in the sequence, every run: no sleeps, no timing luck.
# The sync block is extracted from the hook under test, the way the shipped
# test does, and driven as sync_one <src> <dst>. Everything lives in a
# mktemp folder this script makes and removes.
#
# Usage: test-heartbeat-race.sh [path-to-lbrain-heartbeat.sh]
#   R1 (counted): swap the destination right after mkdir, before the
#       re-check. A fixed hook refuses and the victim folder is untouched.
#       FAILS on dbff150 (no re-check, unresolved path synced).
#   R2 (reported, not counted): swap at rsync itself. This is the stated
#       last-instant residual; the case prints what actually happened.
#   R3 (reported, not counted): a CRLF line ending syncs to a folder whose
#       name ends in a carriage return. Prints what actually happened.
set -u
H="${1:-$(dirname "$(readlink -f "$0")")/lbrain-heartbeat.sh}"
T=$(mktemp -d -t hbRace.XXXXXX) || exit 1
BIN="$T/bin"; mkdir -p "$BIN"
pass=0; fail=0
say(){ printf '%s\n' "$*"; }

# --- shims: swap $SWAP_WATCH (a folder) for a link to $SWAP_TARGET ---------
cat >"$BIN/mkdir" <<'SH'
#!/usr/bin/env bash
/usr/bin/mkdir "$@"; rc=$?
if [ $rc -eq 0 ] && [ -n "${SWAP_AFTER_MKDIR:-}" ]; then
  for a in "$@"; do
    if [ "$a" = "$SWAP_WATCH" ]; then rmdir "$a" 2>/dev/null && ln -s "$SWAP_TARGET" "$a"; fi
  done
fi
exit $rc
SH
cat >"$BIN/rsync" <<'SH'
#!/usr/bin/env bash
if [ -n "${SWAP_AT_RSYNC:-}" ]; then
  # 2026-12-10: the hook now syncs to "./" from inside the destination, so the swap is done on the watched NAME
  # whatever the argument is (the folder is moved aside, never deleted, so the sync's real target can be inspected).
  mv -- "$SWAP_WATCH" "$SWAP_WATCH.moved-aside" && ln -s "$SWAP_TARGET" "$SWAP_WATCH"
fi
exec /usr/bin/rsync "$@"
SH
chmod +x "$BIN/mkdir" "$BIN/rsync"

# --- extract the sync block, both generations -------------------------------
eval "$(sed -n '/^lbrain_mirror_refusal() {$/,/^}$/p' "$H")"
if grep -q 'mwhy=""; mreal=""' "$H"; then
  BLOCK="$(awk '/^        mwhy=""; mreal=""/{f=1} f{print} f&&/rsync -a --delete.*mrc=/{exit}' "$H")"
else
  BLOCK="$(awk '/mwhy=\$\(lbrain_mirror_refusal/{f=1} f{print} f&&/rsync -a --delete.*mrc=/{exit}' "$H")"
fi
[ -n "$BLOCK" ] || { echo "FAIL the sync block was not found in $H"; exit 1; }
eval "sync_one(){ local msrc=\"\$1\" mdst=\"\$2\" mwhy mreal mt0 mrc; LOG=\"\$3\"; for _once in 1; do
$BLOCK
done; }"
unset mreal   # the old block has no mreal; the new one sets it

run_case(){
  # run_case <name> ; uses globals prepared by the caller; prints the outcome
  :
}

# --- R1: swap after mkdir (counted; fails on the old code) ------------------
W="$T/r1"; mkdir -p "$W/src" "$W/dst" "$W/victim"
echo new >"$W/src/new"; echo precious >"$W/victim/precious.txt"
export SWAP_AFTER_MKDIR=1 SWAP_WATCH="$W/dst" SWAP_TARGET="$W/victim"
PATH="$BIN:$PATH" sync_one "$W/src" "$W/dst" "$W/log"
unset SWAP_AFTER_MKDIR
if [ -f "$W/victim/precious.txt" ] && [ ! -e "$W/victim/.lbrain-source-mirror" ] && [ ! -e "$W/victim/new" ]; then
  pass=$((pass+1)); say "R1 PASS swap-after-mkdir refused; victim untouched"
else
  fail=$((fail+1)); say "R1 FAIL swap-after-mkdir was followed (victim: $(ls -A "$W/victim" 2>/dev/null | tr '\n' ' '))"
fi

# --- control: a plain pair still syncs --------------------------------------
W="$T/ctl"; mkdir -p "$W/src" "$W/dst"; echo new >"$W/src/new"
sync_one "$W/src" "$W/dst" "$W/log"
if [ -f "$W/dst/new" ]; then pass=$((pass+1)); say "CTL PASS plain pair syncs"; else fail=$((fail+1)); say "CTL FAIL plain pair did not sync"; fi

# --- R2: swap at rsync (the stated residual; reported, not counted) ---------
W="$T/r2"; mkdir -p "$W/src" "$W/dst" "$W/victim"
echo new >"$W/src/new"; echo precious >"$W/victim/precious.txt"
export SWAP_AT_RSYNC=1 SWAP_WATCH="$W/dst" SWAP_TARGET="$W/victim"
PATH="$BIN:$PATH" sync_one "$W/src" "$W/dst" "$W/log"
unset SWAP_AT_RSYNC
if [ -f "$W/victim/precious.txt" ]; then say "R2 residual CLOSED on this code: swap-at-rsync did not reach the victim"
else say "R2 residual OPEN (as stated in the hook): swap-at-rsync deleted the victim file; victim now: $(ls -A "$W/victim" 2>/dev/null | tr '\n' ' ')"; fi

# --- R3: CRLF line ending (reported, not counted) ----------------------------
if grep -q 'lbrain_mirror_parse' "$H"; then
  eval "$(sed -n '/^lbrain_mirror_parse() {$/,/^}$/p' "$H")"
  W="$T/r3"; mkdir -p "$W/src" "$W/dst"; echo new >"$W/src/new"
  lbrain_mirror_parse "$(printf '%s %s\r' "$W/src" "$W/dst")"
  sync_one "$LBM_SRC" "$LBM_DST" "$W/log"
  if [ -f "$W/dst/new" ]; then say "R3 CRLF handled: the intended destination received the sync"
  else say "R3 CRLF defect OPEN: intended destination holds: [$(ls -A "$W/dst" 2>/dev/null | tr '\n' ' ')]; CR-suffixed twin holds: [$(ls -A "$W/dst"$'\r' 2>/dev/null | tr '\n' ' ')]"; fi
fi

rm -rf -- "$T"
echo "heartbeat race test: $pass passed, $fail failed (R2/R3 report only)"; [ "$fail" = 0 ]
