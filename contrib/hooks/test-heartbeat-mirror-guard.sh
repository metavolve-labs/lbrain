#!/usr/bin/env bash
# Tests lbrain_mirror_refusal from lbrain-heartbeat.sh. Uses only folders it makes with mktemp.
set -u
H="$(dirname "$(readlink -f "$0")")/lbrain-heartbeat.sh"
eval "$(sed -n '/^lbrain_mirror_refusal() {$/,/^}$/p' "$H")"
T=$(mktemp -d -t hbguard.XXXXXX) || exit 1
mkdir -p "$T/src" "$T/emptysrc" "$T/marked" "$T/foreign" "$T/emptydst"; echo a >"$T/src/a"; : >"$T/marked/.lbrain-source-mirror"; echo keep >"$T/foreign/keep"; ln -s "$T/marked" "$T/link"
pass=0; fail=0
no(){ local w; w=$(lbrain_mirror_refusal "$2" "$3"); if [ -n "$w" ]; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL (should refuse) $1"; fi; }
ok(){ local w; w=$(lbrain_mirror_refusal "$2" "$3"); if [ -z "$w" ]; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL (should allow) $1: $w"; fi; }
no "one-field line (the incident shape)" "$T/src" ""
no "destination /" "$T/src" "/"
no "destination /root" "$T/src" "/root"
no "destination the home" "$T/src" "$HOME"
no "destination /home/someone" "$T/src" "/home/someone"
no "destination /mnt/c" "$T/src" "/mnt/c"
no "destination /etc/x" "$T/src" "/etc/x"
no "destination /usr/local" "$T/src" "/usr/local"
no "destination /var" "$T/src" "/var"
no "destination resolves to / through .." "$T/src" "$T/../../.."
no "relative destination" "$T/src" "mirror"
no "relative source" "src" "$T/marked"
no "missing source" "$T/nosuch" "$T/marked"
no "empty source" "$T/emptysrc" "$T/marked"
no "destination a symlink" "$T/src" "$T/link"
no "non-empty destination without the marker" "$T/src" "$T/foreign"
ok "marked destination" "$T/src" "$T/marked"
ok "empty destination" "$T/src" "$T/emptydst"
ok "destination not yet made" "$T/src" "$T/new/mirror"
[ -f "$T/foreign/keep" ] && pass=$((pass+1)) || { fail=$((fail+1)); echo "FAIL the foreign folder lost its file"; }
# ---- 2026-12-10 (review): the line parser, and the sync block itself run from the hook's own text ----
eval "$(sed -n '/^lbrain_mirror_parse() {$/,/^}$/p' "$H")"
pz(){ if lbrain_mirror_parse "$2" && [ "$LBM_SRC" = "$3" ] && [ "$LBM_DST" = "$4" ]; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL (parse) $1: got [$LBM_SRC] [$LBM_DST]"; fi; }
pn(){ if lbrain_mirror_parse "$2"; then fail=$((fail+1)); echo "FAIL (should not parse) $1: got [$LBM_SRC] [$LBM_DST]"; else pass=$((pass+1)); fi; }
pz "two fields, spaces" "/a/src   /b/dst" "/a/src" "/b/dst"
pz "tab, paths with spaces" "/tmp/my src"$'\t'"/tmp/my dst" "/tmp/my src" "/tmp/my dst"
pn "three words without a tab (was: dst = 'b extra words')" "/a /b extra words"
pn "two tabs" "/a"$'\t'"/b"$'\t'"/c"
pz "one field parses with an empty destination (the guard then refuses it)" "/only" "/only" ""
# the block between the two markers, as one function: sync_one <src> <dst>; LOG is a file in the scratch folder
BLOCK="$(awk '/^        mwhy=""; mreal=""/{f=1} f{print} f&&/rsync -a --delete.*mrc=/{exit}' "$H")"
[ -n "$BLOCK" ] || { fail=$((fail+1)); echo "FAIL the sync block was not found in the hook"; }
eval "sync_one(){ local msrc=\"\$1\" mdst=\"\$2\" mwhy mreal msreal mid mt0 mrc; for _once in 1; do
$BLOCK
done; }"
LOG="$T/log"; : >"$LOG"
mkdir -p "$T/s2" "$T/victim" "$T/d_ok"; echo new >"$T/s2/new"; echo keep >"$T/victim/precious.txt"
sync_one "$T/s2" "$T/d_ok"; [ -f "$T/d_ok/new" ] && [ -f "$T/d_ok/.lbrain-source-mirror" ] && pass=$((pass+1)) || { fail=$((fail+1)); echo "FAIL a plain pair did not sync"; }
ln -s "$T/victim" "$T/d_link"                                   # the destination NAME is a link to a folder with content
sync_one "$T/s2" "$T/d_link"; [ -f "$T/victim/precious.txt" ] && [ ! -e "$T/victim/.lbrain-source-mirror" ] && pass=$((pass+1)) || { fail=$((fail+1)); echo "FAIL a linked destination was followed (file lost or marker planted)"; }
mkdir -p "$T/realparent/sub"; echo keep >"$T/realparent/sub/precious.txt"; ln -s "$T/realparent" "$T/linkparent"   # an ANCESTOR is a link
sync_one "$T/s2" "$T/linkparent/sub"; [ -f "$T/realparent/sub/precious.txt" ] && [ ! -e "$T/realparent/sub/.lbrain-source-mirror" ] && pass=$((pass+1)) || { fail=$((fail+1)); echo "FAIL a destination under a linked parent with content was synced into"; }
mkdir -p "$T/my src" ; echo a >"$T/my src/a"
sync_one "$T/my src" "$T/my dst"; [ -f "$T/my dst/a" ] && pass=$((pass+1)) || { fail=$((fail+1)); echo "FAIL a spaced pair (as the parser hands it over) did not sync"; }
sync_one "$T/s2" ""; grep -q "REFUSED" "$LOG" && pass=$((pass+1)) || { fail=$((fail+1)); echo "FAIL an empty destination was not refused by the block"; }
[ -f "$T/victim/precious.txt" ] && pass=$((pass+1)) || { fail=$((fail+1)); echo "FAIL the victim folder lost its file"; }
pz "CRLF line: the CR is not part of the destination" "/a/src /b/dst"$'\r' "/a/src" "/b/dst"
pn "a CR inside the line" "/a/s"$'\r'"rc /b/dst"
pz "TAB form keeps a trailing space exactly" "/a/src"$'\t'"/b/dst " "/a/src" "/b/dst "
mkdir -p "$T/realsrc"; echo x >"$T/realsrc/x"; ln -s "$T/realsrc" "$T/srclink"
sync_one "$T/srclink" "$T/d_fromlink"; [ ! -e "$T/d_fromlink/x" ] && pass=$((pass+1)) || { fail=$((fail+1)); echo "FAIL a linked source was synced"; }
rm -rf -- "$T"
echo "heartbeat mirror guard: $pass passed, $fail failed"; [ "$fail" = 0 ]
