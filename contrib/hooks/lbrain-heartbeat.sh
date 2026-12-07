#!/usr/bin/env bash
# LBrain state heartbeat — periodic cross-session awareness (read + write).
#
# The gap this fills: SessionStart autosync reads state ONCE at startup, and
# SessionEnd/PreCompact capture writes state ONLY at the end. A long session
# therefore drifts: sibling sessions publish work (e.g. a paper, a deploy) and
# this one never notices until it ends. The heartbeat ticks mid-session.
#
# Modes:
#   --hook : Claude Code UserPromptSubmit hook. Time-gated (default 15 min via a
#            marker). When due it (1) READS — prints a STATE DELTA of lair/memory
#            files other sessions changed since the last beat, which Claude Code
#            injects into context; and (2) WRITES — refreshes the LBrain index
#            (import + small embed) so this session's own memory/lair edits become
#            visible to siblings' deep-recall.
#   --cron : wall-clock */15 cron. WRITE/refresh half only, machine-wide, so the
#            shared index stays fresh even when no active session is ticking.
#
# Design rules (same as lbrain-capture.sh): ALWAYS exit 0 (a sync problem must
# never break a session or a prompt), and every step is bounded by `timeout`.
set +e
# cron runs with a minimal PATH — make lbrain + bun reachable like the other hooks do.
export PATH="/usr/local/bin:$HOME/.bun/bin:$PATH"

MODE="${1:---hook}"
LB="${LBRAIN_BIN:-lbrain}"
LBHOME="${LBRAIN_HOME:-$HOME/.lbrain}"
LOG="$LBHOME/heartbeat.log"
GATE_SEC="${LBRAIN_HEARTBEAT_SEC:-900}"          # 15 minutes
EMBED_MAX="${LBRAIN_HEARTBEAT_EMBED_MAX:-300}"   # auto-embed at most this many stale chunks

command -v "$LB" >/dev/null 2>&1 || exit 0

# Shared state dirs to watch for the read-delta (lairs + both memory silos).
# Override with LBRAIN_WATCH_DIRS (colon-separated) if the layout changes.
DEFAULT_WATCH="$HOME/lairs:$HOME/.lbrain/memory"
IFS=':' read -r -a WATCH_DIRS <<< "${LBRAIN_WATCH_DIRS:-$DEFAULT_WATCH}"

now=$(date +%s)
due() {  # due <marker>  → 0 (true) if absent or older than the gate
  local m="$1" mt=0
  [ -f "$m" ] && mt=$(date -r "$m" +%s 2>/dev/null || echo 0)
  [ $(( now - mt )) -ge "$GATE_SEC" ]
}

# --- guard: uncommitted code must not touch the live brain (A-432) -----------
# `lbrain` is an EDITABLE install, so /usr/local/bin/lbrain imports the working
# tree, not a released wheel. This cron therefore runs whatever is on disk at the
# moment it fires. That has already reached the live brain twice in two days:
#   A-004  — a clobbered live config during a mid-edit run
#   2026-07-31 — a schema migration from an uncommitted branch applied to
#                ~/.lbrain/brain.db at 12:24, unreviewed and unchosen
# Neither was malicious or even careless; both were simply the 15-minute timer
# arriving mid-edit. The fix is to make that timing impossible rather than to
# remember not to edit near it.
#
# Refuses ONLY the automated paths. An operator running `lbrain import` by hand
# is making a choice; a cron tick is not. Opt out with LBRAIN_ALLOW_DIRTY=1.
repo_is_dirty() {
  local repo
  repo=$(timeout 5 python3 -c 'import lbrain,os;print(os.path.dirname(os.path.dirname(os.path.abspath(lbrain.__file__))))' 2>/dev/null) || return 1
  [ -n "$repo" ] && [ -d "$repo/.git" ] || return 1
  [ -n "$(timeout 10 git -C "$repo" status --porcelain 2>/dev/null)" ]
}

refresh_index() {  # import any lair/memory edits + embed a SMALL stale backlog
  if [ "${LBRAIN_ALLOW_DIRTY:-0}" != "1" ] && repo_is_dirty; then
    printf '[%s] REFUSING to refresh: the lbrain working tree is DIRTY.\n  Uncommitted code must not import the live brain (A-432). Commit, or set LBRAIN_ALLOW_DIRTY=1.\n' \
      "$(date -Is)" >>"$LOG" 2>&1
    return 0
  fi
  # Epoch-aware (CSO verdict §8 + W-spec sequencing, 2026-09-01): on an
  # epoch-managed home plain `lbrain import` is REFUSED by design — this
  # function was eating that refusal on every beat (the silent-refusal class at
  # prompt frequency). There: build a delta epoch, and only when a source
  # actually drifted past the current epoch db (a build costs minutes, a beat
  # fires each 15). Every branch logs — refusal/no-op silence is the bug class.
  if [ -f "$LBHOME/epochs/CURRENT" ]; then
    local cur epoch_db drift d
    cur=$(cat "$LBHOME/epochs/CURRENT" 2>/dev/null)
    epoch_db="$LBHOME/epochs/$cur/brain.db"
    if [ -z "$cur" ] || [ ! -f "$epoch_db" ]; then
      printf '[%s] epoch home but CURRENT/db unresolvable (%s) — refusing refresh, fix the home\n' \
        "$(date -Is)" "${cur:-empty}" >>"$LOG" 2>&1
      return 0
    fi
    # Drift check against the brain's OWN configured sources (WATCH_DIRS is the
    # read-delta list and may not match); mtime-only heuristic — the epoch gate
    # stays the authority on what actually lands.
    # Home-scoped source mirror (2026-11-07): a home that scans 9p sources from a Linux-native copy lists
    # `<src>  <dst>` pairs in $LBHOME/source-mirror.conf; synced here, before the drift check, only when the build floor allows a build (a deferred beat walks no 9p). No file, no-op.
    if [ -f "$LBHOME/source-mirror.conf" ] && [ $(( $(date +%s) - $(stat -c %Y "$epoch_db" 2>/dev/null || echo 0) )) -ge "${LBRAIN_BUILD_MIN_SEC:-3600}" ]; then
      local msrc mdst mt0 mrc
      while read -r msrc mdst; do
        case "$msrc" in ''|'#'*) continue ;; esac
        mt0=$(date +%s%N)
        timeout 600 rsync -a --delete --exclude='.git' "$msrc/" "$mdst/" >>"$LOG" 2>&1; mrc=$?
        printf '[%s] source-mirror: %s -> %s rc=%s %sms\n' "$(date -Is)" "$msrc" "$mdst" "$mrc" \
          "$(( ($(date +%s%N) - mt0) / 1000000 ))" >>"$LOG" 2>&1
      done <"$LBHOME/source-mirror.conf"
    fi
    local -a src_dirs=()
    mapfile -t src_dirs < <(sed -n '/^sources = \[/,/^\]/p' "$LBHOME/config.toml" 2>/dev/null | grep -o '"[^"]*"' | tr -d '"')
    [ "${#src_dirs[@]}" -eq 0 ] && src_dirs=("${WATCH_DIRS[@]}")
    drift=""
    for d in "${src_dirs[@]}"; do
      [ -d "$d" ] || continue
      drift=$(find "$d" -name '*.md' -newer "$epoch_db" -print -quit 2>/dev/null)
      [ -n "$drift" ] && break
    done
    # Staged captures are DEBT the beat must name (item-6 inc-1): a spool entry
    # is work the brain cannot serve until a build sweeps it. COMPLETE entries
    # only (meta renames last, so meta presence is the completeness marker).
    # VISIBILITY ONLY until inc-2 lands: `epoch build` does not sweep the spool
    # yet, so triggering a build on staged>0 today would loop a useless
    # minutes-long build every beat. When the inc-2 sweep ships, staged>0
    # becomes a build trigger alongside source drift.
    # inc-2 shipped (2026-09-16): an entry with a .swept.json receipt is ARCHIVED, not staged (CSO P-D), and
    # staged>0 is now a build trigger alongside source drift, as anticipated above.
    local staged=0 swept=0 m
    for m in "$LBHOME"/capture-staging/*.meta.json; do
      [ -f "$m" ] && [ -f "${m%.meta.json}.transcript" ] || continue
      if [ -f "${m%.meta.json}.swept.json" ]; then swept=$((swept+1)); else staged=$((staged+1)); fi
    done
    if [ -n "$drift" ] || [ "$staged" -gt 0 ]; then
      # 2026-11-03 (CTO, measured on katana): with seven seats writing lairs all day every home is "drifted"
      # almost always, so every seat rebuilt its brain on every beat it was due (19 full-corpus builds across
      # five homes in one day, 18k files over the 9p mount each, three running at once at 21:17Z, load 17,
      # Chamber panes dropping). Two brakes, both logged, both overridable by env:
      #   1. a per-home floor between builds (LBRAIN_BUILD_MIN_SEC, default 3600) unless captures are staged;
      #   2. one build at a time per box (flock on LBRAIN_BUILD_LOCK), the others defer to their next beat;
      # and the build itself runs at the lowest CPU/IO priority so the desk and the seats keep their turn.
      #   3. (2026-11-23, Tad: "Brains should not upgrade constantly like that. Every hour is a waste of resources.
      #      Especially for a seat that is not active all the time.") a brain nobody has ASKED since its last build is
      #      not rebuilt: query and search touch <home>/last-used; if that file exists and is older than the current
      #      epoch, the beat skips. A ceiling (LBRAIN_BUILD_MAX_STALE_SEC, default 86400) still rebuilds a drifted brain
      #      once a day, so a process too old to write the marker cannot freeze its home. The floor default is now 6 h.
      local floor="${LBRAIN_BUILD_MIN_SEC:-21600}" age used_at ceil="${LBRAIN_BUILD_MAX_STALE_SEC:-86400}"
      age=$(( $(date +%s) - $(stat -c %Y "$epoch_db" 2>/dev/null || echo 0) ))
      if [ "$staged" -eq 0 ] && [ -f "$LBHOME/last-used" ] && [ "$age" -lt "$ceil" ]; then
        used_at=$(stat -c %Y "$LBHOME/last-used" 2>/dev/null || echo 0)
        if [ "$used_at" -le "$(stat -c %Y "$epoch_db" 2>/dev/null || echo 0)" ]; then
          printf '[%s] epoch home: drift seen but nobody has asked this brain since its last build (%ss ago) — idle, no build\n' \
            "$(date -Is)" "$age" >>"$LOG" 2>&1
          return 0
        fi
      fi
      if [ "$staged" -eq 0 ] && [ "$age" -lt "$floor" ]; then
        printf '[%s] epoch home: drift seen but the current epoch is %ss old (floor %ss) — build deferred to a later beat\n' \
          "$(date -Is)" "$age" "$floor" >>"$LOG" 2>&1
        return 0
      fi
      # 2026-11-13 (workhorse hand, measured): the box lock lived in a sticky world-writable directory (/run/lock, /tmp), so
      # under fs.protected_regular=2 only the user who first created it could open it. The second `exec` also failed
      # silently, flock got a closed fd, and the beat logged "another home is building" every hour: two brains sat
      # frozen for nine days behind a message that named the wrong cause. Now: the lock lives by preference in a
      # non-sticky shared directory (/run/lbrain, tmpfiles.d `d /run/lbrain 2770 root cell -`); the old paths stay as
      # fallbacks; "cannot open" is told apart from "held"; and a home that can open no shared lock builds under a
      # per-user lock and says so loudly on every beat, so the misconfiguration is visible instead of a frozen brain.
      local lockf="" cand lock_open=0
      for cand in "${LBRAIN_BUILD_LOCK:-}" /run/lbrain/epoch-build.lock /run/lock/lbrain-epoch-build.lock /tmp/lbrain-epoch-build.lock; do
        [ -n "$cand" ] || continue
        { [ -w "$cand" ] || { [ ! -e "$cand" ] && [ -w "$(dirname "$cand")" ]; }; } || continue   # a failed exec redirect still prints; test first
        if exec 9>"$cand" 2>/dev/null; then lockf="$cand"; lock_open=1; break; fi
      done
      if [ "$lock_open" -eq 0 ]; then
        lockf="/tmp/lbrain-epoch-build.$(id -u).lock"
        exec 9>"$lockf" 2>/dev/null || { printf '[%s] epoch home: LOCK-UNOPENABLE and no per-user fallback either (%s) — no build this beat\n' \
          "$(date -Is)" "$lockf" >>"$LOG" 2>&1; return 0; }
        printf '[%s] epoch home: LOCK-UNOPENABLE: no shared box lock can be opened by uid %s (tried %s /run/lbrain /run/lock /tmp; fs.protected_regular?) — building under the PER-USER lock %s; install the shared directory: tmpfiles.d "d /run/lbrain 2770 root cell -"\n' \
          "$(date -Is)" "$(id -u)" "${LBRAIN_BUILD_LOCK:-<unset>}" "$lockf" >>"$LOG" 2>&1
      fi
      # With one busy home on a box, a single non-blocking try can lose EVERY beat: measured 2026-12-07, one home
      # deferred on every beat for a day and its epoch went 17 hours stale while another home held the lock.
      # LBRAIN_BUILD_LOCK_WAIT is how many seconds a beat waits for the box lock; unset or 0 keeps the old behaviour
      # (try once, defer). Keep it below the unit's start timeout minus the build timeout.
      if ! flock -w "${LBRAIN_BUILD_LOCK_WAIT:-0}" 9; then
        printf '[%s] epoch home: %s; staged_captures=%s — another home is building on this box (lock %s held); deferred to a later beat\n' \
          "$(date -Is)" "${drift:-no source drift}" "$staged" "$lockf" >>"$LOG" 2>&1
        return 0
      fi
      # K-0030 (CSO 2026-11-20: a refused build was retried three times in thirty minutes, each leaving a ~150 MB .failed
      # copy). A build the engine REFUSED at its gate is TERMINAL for the same inputs: the marker $LBHOME/build-refused,
      # written below, stops the retries until an input changes (config.toml, any source .md, or a capture staged AFTER
      # the refusal) or the owner removes the marker. A transient failure (no .failed copy left) writes no marker.
      local refused="$LBHOME/build-refused" changed="" rd
      if [ -f "$refused" ]; then
        [ "$LBHOME/config.toml" -nt "$refused" ] && changed="config.toml"
        if [ -z "$changed" ]; then
          for rd in "${src_dirs[@]}"; do
            [ -d "$rd" ] || continue
            changed=$(find "$rd" -name '*.md' -newer "$refused" -print -quit 2>/dev/null)
            [ -n "$changed" ] && break
          done
        fi
        [ -z "$changed" ] && changed=$(find "$LBHOME/capture-staging" -maxdepth 1 -name '*.meta.json' -newer "$refused" -print -quit 2>/dev/null)
        if [ -z "$changed" ]; then
          printf '[%s] epoch home: the last build was REFUSED (%s) and no input has changed since — no build. Change the config or a source, or remove %s to retry\n' \
            "$(date -Is)" "$(head -n 1 "$refused" 2>/dev/null)" "$refused" >>"$LOG" 2>&1
          flock -u 9
          return 0
        fi
        printf '[%s] epoch home: an input changed since the refused build (%s) — retrying once\n' "$(date -Is)" "$changed" >>"$LOG" 2>&1
        rm -f "$refused"
      fi
      printf '[%s] epoch home: %s; staged_captures=%s swept=%s — building delta epoch (sweeps the spool; box lock held, nice 19, idle io)\n' \
        "$(date -Is)" "${drift:-no source drift}" "$staged" "$swept" >>"$LOG" 2>&1
      local brc=0 bt0; bt0=$(date +%s)
      nice -n 19 ionice -c 3 timeout "${LBRAIN_BUILD_TIMEOUT:-1800}" "$LB" epoch build >>"$LOG" 2>&1 || brc=$?
      # A build that fails or is killed must say so (2026-11-23: nine hourly builds of one home were killed at the
      # timeout, nothing was logged, the unit reported success and the brain went 11 h stale).
      if [ "$brc" -eq 124 ]; then
        printf '[%s] epoch home: BUILD KILLED at the %ss timeout after %ss; CURRENT is unchanged and STALE; a .building folder is left behind. The home has outgrown the timeout: check its sources and exclude_path_markers\n' \
          "$(date -Is)" "${LBRAIN_BUILD_TIMEOUT:-1800}" "$(( $(date +%s) - bt0 ))" >>"$LOG" 2>&1
      elif [ "$brc" -ne 0 ]; then
        printf '[%s] epoch home: BUILD FAILED rc=%s after %ss; CURRENT is unchanged\n' "$(date -Is)" "$brc" "$(( $(date +%s) - bt0 ))" >>"$LOG" 2>&1
        # K-0030: a .failed copy newer than this build's start is the engine's refusal signal (epoch_build.py keeps the
        # staging as <epoch>.failed on any gate refusal). Record it so the next beat does not build the same inputs again.
        local fdir=""
        fdir=$(find "$LBHOME/epochs" -maxdepth 1 -name '*.failed' -newermt "@$bt0" -print -quit 2>/dev/null)
        if [ -n "$fdir" ]; then
          printf '%s rc=%s at %s\n' "$(basename "$fdir")" "$brc" "$(date -Is)" > "$refused" 2>/dev/null \
            && printf '[%s] epoch home: that failure left %s: a gate REFUSAL. Marked %s; no retry until an input changes\n' \
                 "$(date -Is)" "$(basename "$fdir")" "$refused" >>"$LOG" 2>&1 \
            || printf '[%s] epoch home: REFUSAL seen but %s could not be written — the next beat WILL retry\n' "$(date -Is)" "$refused" >>"$LOG" 2>&1
        fi
      else
        printf '[%s] epoch home: build ok in %ss\n' "$(date -Is)" "$(( $(date +%s) - bt0 ))" >>"$LOG" 2>&1
      fi
      flock -u 9
    else
      printf '[%s] epoch home: no source drift; staged_captures=0 swept=%s — no build\n' \
        "$(date -Is)" "$swept" >>"$LOG" 2>&1
    fi
    return 0
  fi
  timeout 60 "$LB" import >>"$LOG" 2>&1
  local stale
  stale=$("$LB" stats 2>/dev/null | awk -F'[: ]+' '/^chunks:/{c=$2}/^embedded:/{e=$2}END{print (c+0)-(e+0)}')
  if [ "${stale:-0}" -gt 0 ] && [ "${stale:-0}" -le "$EMBED_MAX" ]; then
    timeout 180 "$LB" embed --stale >>"$LOG" 2>&1
  fi
}

emit_delta() {  # print lair/memory files changed since <ref>, for context injection
  local ref="$1" out="" base desc
  for d in "${WATCH_DIRS[@]}"; do
    [ -d "$d" ] || continue
    while IFS= read -r f; do
      [ -z "$f" ] && continue
      base=$(basename "$f")
      [ "$base" = "MEMORY.md" ] && continue   # the index file itself is noise here
      desc=$(grep -m1 '^description:' "$f" 2>/dev/null | sed 's/^description:[[:space:]]*//;s/^["'\'']//;s/["'\'']$//' | cut -c1-110)
      if [ -n "$desc" ]; then out+="  • ${base} — ${desc}"$'\n'; else out+="  • ${base}"$'\n'; fi
    done < <(find "$d" -name '*.md' -newer "$ref" 2>/dev/null | head -25)
  done
  [ -z "$out" ] && return 0
  printf '⟳ LBrain heartbeat — shared lair/memory files OTHER sessions changed since your last sync.\nTreat as fresh ground truth (newest-timestamp-wins); re-read before acting on related work:\n%s\n' "$out"
}

case "$MODE" in
  --hook)
    MARKER="$LBHOME/.heartbeat"
    due "$MARKER" || exit 0
    # READ (synchronous — fast find+grep — so stdout is injected into context):
    # only diff if we have a prior marker to compare against.
    [ -f "$MARKER" ] && emit_delta "$MARKER"
    # WRITE (detached — import can take ~10s; must NOT add latency to the prompt):
    # re-invoke self fully detached so this session's edits reach siblings' index.
    setsid "$0" --refresh-bg >/dev/null 2>&1 < /dev/null &
    touch "$MARKER" 2>/dev/null || true
    ;;
  --refresh-bg)  # internal: detached index refresh launched by --hook
    refresh_index
    ;;
  --cron)
    MARKER="$LBHOME/.heartbeat-cron"
    due "$MARKER" || exit 0
    refresh_index
    touch "$MARKER" 2>/dev/null || true
    ;;
  *)
    echo "usage: lbrain-heartbeat.sh [--hook|--cron]" >&2
    ;;
esac
exit 0
