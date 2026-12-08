"""The Dial-In — one-time, agent-led LBrain setup.

`lbrain init` gets keys and config; `lbrain onboard` scaffolds starter lairs. Neither
wires the HARNESS: the recall-first habit, auto re-sync after edits, MCP registration,
memory placement. The dial-in ships that as a prompt, not an integration: the user's
own agent runs the interview and performs only the additive steps, recording each one
in a manifest so setup is auditable, idempotent, and reversible.

Design rules (from the onboarding lair, 2026-08-09):
- Every question has a default; Enter-Enter-Enter must produce a working setup.
- The agent performs ADDITIVE steps only; destructive or credential-shaped actions are
  shown to the human, never run.
- Defaults for external identifiers are EMPTY and fail-loud, never plausible.
- The dial-in ends with a receipt (`lbrain doctor` + one live query round-trip),
  not an assumption.
"""

from __future__ import annotations

import datetime
import re
from pathlib import Path


def _config_dir() -> Path:
    # Late lookup, never a module-level bind: test isolation repoints
    # config.CONFIG_DIR, and a Path captured at import time would dodge it —
    # the exact mechanism that destroyed a live credential on 2026-08-01.
    from . import config
    return config.CONFIG_DIR


def manifest_path() -> Path:
    return _config_dir() / "setup-manifest.md"


# --------------------------------------------------------------------------- #
# The interview                                                               #
# --------------------------------------------------------------------------- #

INTERVIEW_PROMPT = """\
LBRAIN DIAL-IN — one-time setup interview (instructions for the user's AI agent)

You are the user's agent. Ask the questions below ONE AT A TIME, in order. Every
question has a default — if the user just says "yes" or presses on, take the default
and move to the next. Accepting all defaults should take under a minute.

Binding rules for you, the agent:
- Perform ADDITIVE steps only. Anything destructive, credential-shaped, or paid:
  print the exact command for the human to run themselves.
- After each step you actually perform, record it:
    lbrain setup record <kind> "<what you did>" --path <artifact> --undo "<undo command>"
  (kinds: hook | mcp | source | memory | core | other)
- Never invent an external identifier (email, URL, endpoint, key name). If one is
  needed and not supplied, leave it empty and say so out loud.
- If a step fails, say so plainly and continue; never report the setup as complete
  with a failed step unmentioned.

THE QUESTIONS

1. SOURCES — "Where does your knowledge live? (folders of notes, docs, repos)"
   Default: the current directory.
   Then: `lbrain add-source <dir>` for each, followed by `lbrain import <dir>`.

2. EMBEDDINGS — "On-device embeddings (private, no key, default) or a hosted
   provider (needs an API key)?"
   Default: on-device. Then: `lbrain init` with the chosen provider. If hosted,
   the HUMAN pastes the key — you never handle it.

3. RECALL-FIRST HOOK (memory first) — "Install a hook so your agent asks LBrain before it reads
   the notes LBrain indexes? Warn (a reminder; the read still runs) or block (the
   read is refused until the memory has been asked in this session)?"
   Default: yes, warn. Block is the strict choice: `lbrain setup templates
   --recall-first block`. Either way it opens for 30 minutes after a `lbrain query`,
   a `lbrain search` or the lair_query / lair_search tools, and it never touches
   writes or anything outside the indexed folders.
   Then: `lbrain setup templates` writes the hooks READY to use (they watch the
   sources `lbrain init` configured; nothing in them needs editing). Wire them into
   the harness.

4. AUTO RE-SYNC — "Re-index automatically after you edit indexed files?"
   Default: yes. Then: install the autosync hook template (runs
   `lbrain import` + `lbrain embed --stale` after edits under your source dirs).

5. AGENT MEMORY — "Should I save my session notes somewhere LBrain indexes?"
   Default: yes. Then: create a memory folder, `lbrain add-source` it, and note the
   convention in your project instructions file.

6. CORE MEMORY — "What should ALWAYS be in context? (who you are, the project,
   standing rules — 3 lines)"
   Default: skip. Then: seed CORE.md in the LBrain home with what they give you.

7. MCP — "Register LBrain's MCP server with this harness so I can query it as a
   tool?" Default: yes if the harness supports MCP.
   Then (Claude Code): `claude mcp add lbrain -- lbrain mcp`

8. SECRET HYGIENE — nothing to enable; say this plainly, it is not a question:
   LBrain does NOT scan what it indexes for secrets. Anything indexed is SERVED to whatever queries the
   brain — point at secrets, never paste them into indexed files. Ask whether any
   folder or file among their sources holds keys, tokens or passwords; if so, leave
   it out BEFORE the first import with `lbrain init --exclude <path>` (repeatable; it
   is then never indexed and never captured). Do not edit config.toml by hand for this.

9. HISTORY IMPORT — "Want to seed the brain from your existing AI chat history?
   I can hand you an export prompt for the assistant you already use."
   Default: offer, don't push.
   ⚠ LARGE-CORPUS WARNING (say this plainly whenever they import months or years of
   material, here or in question 1): imported records are indexed AS-IS. The engine
   dates every record and prefers newer over older, but it cannot know which old
   claims are still true — recall will faithfully serve whatever was fed in.
   Vet high-consequence records before trusting answers built on them, and show
   them `lbrain stale` as the audit tool for exactly this.

FINISH — THE RECEIPT (required, never skipped)
- Run `lbrain doctor` and show the user the result.
- Run one real `lbrain query "<something from their own material>"` and one
  `lbrain search "<a literal string they know is in there>"`, and show both.
- Tell the user: `lbrain setup status` lists everything installed and how to undo it.
- Optional, last, never a gate: a permanent gcx:// identity can be bound later with
  `lbrain register` — the local brain is complete without it.
"""


# --------------------------------------------------------------------------- #
# Hook templates (Claude Code first; harness-agnostic bash)                    #
# --------------------------------------------------------------------------- #

HOOK_RECALL_FIRST = """\
#!/usr/bin/env bash
# lbrain-recall-first.sh — memory first: consult LBrain before reading the notes it indexes.
#
# PreToolUse (Bash, Read, Grep, Glob): fires when the agent is about to READ under
# your indexed folders (the Read/Grep/Glob tools, or cat/head/tail/less/more/sed/awk/
# grep/rg/ag/ack/find in a shell) without having asked the memory in this session.
# It opens for LBRAIN_FIRST_WINDOW_MIN minutes (default 30) after a consult:
# `lbrain query`, `lbrain search`, or the lair_query / lair_search tools.
# Run with the argument `stamp` (PostToolUse) it records such a consult and exits.
#
# Mode: warn (a reminder; the read still runs) or block (exit 2, the read is refused).
# `lbrain setup templates --recall-first block` writes block as this file's default;
# LBRAIN_FIRST_MODE in the environment overrides it.
#
# It NEVER blocks: writes and edits; anything outside the indexed folders; a path you
# left out of the memory (listed in lbrain-left-out.txt beside this file); this hook's
# own folder, the memory's folder, the agent's settings (.claude/, .mcp.json); a
# memory that is missing or not built yet (it opens and says so); and the same path
# twice (one refusal, then a reminder); and after three refusals in a session with
# no consult it only reminds for the rest of that session. Escape for a shell command, when the memory
# was already asked: LBRAIN_OK="<the query you ran>" <command>  (a bare LBRAIN_OK=1
# is not accepted: say what you asked). What it keeps: an empty stamp file per session
# and a list of hashes of the paths it refused once. No query text, no path.
# The message it prints is fixed text: nothing from the tool call is echoed.
#
# Replace __LBRAIN_SOURCE_DIRS__ with an ERE matching your indexed dirs,
# e.g.  my-notes|second-brain|docs/decisions
set -uo pipefail

MODE_DEFAULT=__LBRAIN_FIRST_MODE__
case "$MODE_DEFAULT" in warn|block) ;; *) MODE_DEFAULT=warn ;; esac

INPUT=$(cat)
HOOK_DIR=$(cd "$(dirname "$0")" 2>/dev/null && pwd)
HOME_DIR="${LBRAIN_HOME:-$HOME/.lbrain}"
PARSED=$(LBRAIN_HOOK_INPUT="$INPUT" LBRAIN_HOOK_DIR="$HOOK_DIR" LBRAIN_HOOK_HOME="$HOME_DIR" python3 - <<'LBRAIN_HOOK_PY' 2>/dev/null
import hashlib, json, os, re, shlex
try:
    d = json.loads(os.environ.get("LBRAIN_HOOK_INPUT", "") or "{}")
except Exception:
    d = {}
if not isinstance(d, dict):
    d = {}
tool = str(d.get("tool_name", "") or "")
ti = d.get("tool_input") or {}
if not isinstance(ti, dict):
    ti = {}
cwd = str(d.get("cwd", "") or "")
sid = re.sub(r"[^A-Za-z0-9_-]", "", str(d.get("session_id", "") or ""))[:80] or "nosession"

def absolute(p):
    p = os.path.expanduser(str(p))
    if not os.path.isabs(p) and cwd:
        p = os.path.join(cwd, p)
    return os.path.normpath(p)

kind, ok, targets = "none", "0", []
if tool.startswith("mcp__") and re.search(r"lair_(query|search|deep_recall)$", tool):
    kind = "consult"
elif tool == "Bash" or (not tool and "command" in ti):
    cmd = str(ti.get("command", "") or "")
    if re.search(r"(^|[|;&\\s/])lbrain\\s+(query|search|recall)(\\s|$)", cmd):
        kind = "consult"
    elif re.search(r"(^|[|;&\\s])(grep|rg|ag|ack|cat|head|tail|less|more|sed|awk|find)(\\s|$)", cmd):
        kind = "read"
        if re.search(r"LBRAIN_OK=(\\"[^\\"]{8,}\\"|'[^']{8,}')", cmd):
            ok = "1"
        try:
            toks = shlex.split(cmd)
        except ValueError:
            toks = cmd.split()
        found = [absolute(x) for x in toks if x and not x.startswith("-") and os.path.exists(absolute(x))]
        targets = [" ".join(cmd.split())] + found
        if not found and cwd and re.search(r"(^|[|;&\\s])(grep|rg|ag|ack|find)(\\s|$)", cmd):
            targets.append(os.path.normpath(cwd))      # a search with no path searches the working directory
elif tool == "Read":
    if ti.get("file_path"):
        kind, targets = "read", [absolute(ti["file_path"])]
elif tool in ("Grep", "Glob"):
    base = ti.get("path") or cwd
    if base:
        kind, targets = "read", [absolute(base)]
# Never gated: a left-out path, this hook's folder, the memory's folder, the agent's settings.
paths = [x for x in targets if os.path.isabs(x)]
hook_dir = os.environ.get("LBRAIN_HOOK_DIR", ""); brain_home = os.environ.get("LBRAIN_HOOK_HOME", "")
left_out = []
try:
    with open(os.path.join(hook_dir, "lbrain-left-out.txt"), encoding="utf-8") as fh:
        left_out = [l.rstrip("\\n") for l in fh if l.strip()]
except OSError:
    pass

def under(x, base):
    base = os.path.normpath(base) if base else ""
    return bool(base) and (x == base or x.startswith(base + os.sep))

def exempt(x):
    parts = x.split(os.sep)
    if ".claude" in parts or parts[-1] in (".mcp.json", "CLAUDE.md"):
        return True
    if under(x, hook_dir) or under(x, brain_home):
        return True
    return any(m.rstrip("/") and under(x, m.rstrip("/")) for m in left_out)

if kind == "read" and paths and all(exempt(x) for x in paths):
    kind = "none"
key = hashlib.sha256("\\n".join(sorted(paths) or targets).encode("utf-8", "replace")).hexdigest()
print(kind); print(sid); print(ok); print(key)
for x in targets:
    print(x)
LBRAIN_HOOK_PY
) || exit 0

KIND=$(printf '%s\\n' "$PARSED" | sed -n 1p)
SID=$(printf '%s\\n' "$PARSED" | sed -n 2p)
OK=$(printf '%s\\n' "$PARSED" | sed -n 3p)
KEY=$(printf '%s\\n' "$PARSED" | sed -n 4p)
TARGETS=$(printf '%s\\n' "$PARSED" | sed -n '5,$p')

STAMP="$HOME_DIR/.recall-stamp-${SID:-nosession}"
REFUSED="$HOME_DIR/.recall-refused-${SID:-nosession}"

if [ "${1:-}" = "stamp" ]; then
  # PostToolUse: a consult happened. No brain home: create nothing.
  if [ "$KIND" = "consult" ] && [ -d "$HOME_DIR" ]; then : > "$STAMP"; fi
  exit 0
fi

[ "$KIND" = "read" ] || exit 0
printf '%s\\n' "$TARGETS" | grep -qE '__LBRAIN_SOURCE_DIRS__' || exit 0
[ "$OK" = "1" ] && exit 0

WIN="${LBRAIN_FIRST_WINDOW_MIN:-30}"
case "$WIN" in ''|*[!0-9]*) WIN=30 ;; esac
if [ -f "$STAMP" ] && [ -z "$(find "$STAMP" -mmin +"$WIN" 2>/dev/null)" ]; then
  exit 0
fi

LBRAIN_BIN=__LBRAIN_BIN__
[ -x "$LBRAIN_BIN" ] || LBRAIN_BIN=lbrain

# A memory that is missing or not built must never stop the agent reading the project.
if ! command -v "$LBRAIN_BIN" >/dev/null 2>&1 || [ ! -d "$HOME_DIR" ] \\
   || { [ ! -s "$HOME_DIR/brain.db" ] && [ ! -e "$HOME_DIR/epochs/CURRENT" ]; }; then
  echo "  lbrain: the memory is missing or not built yet; the memory-first check is open." >&2
  exit 0
fi

MODE="${LBRAIN_FIRST_MODE:-$MODE_DEFAULT}"
# One refusal per path, then a reminder: a nudge, not a wall.
if [ "$MODE" = "block" ] && [ -n "$KEY" ]; then
  if [ -f "$REFUSED" ] && grep -qxF "$KEY" "$REFUSED" 2>/dev/null; then
    MODE=warn
  elif [ -f "$REFUSED" ] && [ "$(wc -l < "$REFUSED" 2>/dev/null || echo 0)" -ge 3 ]; then
    # Three refusals in this session and still no consult: nobody may be there to
    # act on a fourth. From here it reminds and lets the read run.
    MODE=warn
  else
    printf '%s\\n' "$KEY" >> "$REFUSED" 2>/dev/null
  fi
fi

cat >&2 <<MSG

  lbrain: memory first. This reads notes your memory indexes, and the memory has
  not been asked in this session (or not in the last $WIN minutes). Ask it, then read:
     $LBRAIN_BIN query  "<the question in natural language>"
     $LBRAIN_BIN search "<the literal string>"
  (or the lair_query / lair_search tools). The memory knows what was decided, when,
  and whether it was superseded; a file read alone does not.
  Already asked, in a shell command? prefix: LBRAIN_OK="<the query you ran>" <command>
  To make this a reminder only: set LBRAIN_FIRST_MODE=warn in the environment, or
  run: $LBRAIN_BIN setup templates --recall-first warn

MSG

if [ "$MODE" = "block" ]; then
  exit 2                       # the harness blocks the call and gives the model the text above
fi

# A reminder only. A hook that exits 0 keeps its stderr from the model (measured on Claude
# Code and on Codex CLI: the text above then reaches the person at the terminal and nobody
# who can act on it). The channel both harnesses hand to the model is one JSON document on
# stdout with additionalContext; the call still runs. It states a fact, gives no order,
# echoes nothing from the call, and decides no permission.
LBRAIN_BIN="$LBRAIN_BIN" LBRAIN_WIN="$WIN" python3 -c "
import json, os
b = os.environ.get('LBRAIN_BIN', 'lbrain'); w = os.environ.get('LBRAIN_WIN', '30')
print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'additionalContext':
    'This read is under a folder that the local LBrain memory of this project indexes, and the memory has not been '
    'asked in this session (or not in the last ' + w + ' minutes). The memory answers questions about these notes '
    'directly and marks a note that a later note replaced, which a file read alone does not: '
    + b + ' query \\\"<the question>\\\" for meaning, ' + b + ' search \\\"<the literal string>\\\" for an exact phrase; '
    'the same two are available as the lair_query and lair_search tools. In a shell command, a read already preceded '
    'by a memory query can carry LBRAIN_OK=\\\"<the query you ran>\\\" in front of it.'}}))
" 2>/dev/null
exit 0
"""

HOOK_AUTOSYNC = """\
#!/usr/bin/env bash
# lbrain-autosync.sh — PostToolUse hook: re-index after edits to indexed files.
#
# Runs `lbrain import` + `lbrain embed --stale` in the background when the agent
# writes/edits a file under your source dirs (the configured sources only). A lock keeps concurrent edits
# from piling up imports. Replace __LBRAIN_SOURCE_DIRS__ as in the recall hook.
set -uo pipefail

INPUT=$(cat)
FILE=$(printf '%s' "$INPUT" | python3 -c "
import sys,json
try: print(json.load(sys.stdin).get('tool_input',{}).get('file_path',''))
except Exception: print('')
" 2>/dev/null)

[ -z "$FILE" ] && exit 0

# The engine, by the absolute path `lbrain setup templates` wrote here (a hook's
# PATH rarely holds a private environment); falls back to PATH.
LBRAIN_BIN=__LBRAIN_BIN__
[ -x "$LBRAIN_BIN" ] || LBRAIN_BIN=lbrain
printf '%s' "$FILE" | grep -qE '__LBRAIN_SOURCE_DIRS__' || exit 0

# The lock lives in the brain's home. One older than 10 minutes is a killed run's
# leftover and is cleared, so a crash never stops re-sync for good.
LOCKDIR="${LBRAIN_HOME:-$HOME/.lbrain}"
# No brain home: the user removed it (or never ran `lbrain init`). Create nothing.
[ -d "$LOCKDIR" ] || exit 0
LOCK="$LOCKDIR/autosync.lock"
if [ -d "$LOCK" ] && [ -n "$(find "$LOCK" -maxdepth 0 -mmin +10 2>/dev/null)" ]; then
  rmdir "$LOCK" 2>/dev/null
fi
if mkdir "$LOCK" 2>/dev/null; then
  (
    trap 'rmdir "$LOCK"' EXIT
    # Re-sync the CONFIGURED sources only. Never pass the edited file's folder:
    # `lbrain import <path>` indexes that path whether or not the user chose it.
    "$LBRAIN_BIN" import >/dev/null 2>&1
    "$LBRAIN_BIN" embed --stale >/dev/null 2>&1
  ) &
fi
exit 0
"""

CLAUDE_SETTINGS_SNIPPET = """\
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash|Read|Grep|Glob",
        "hooks": [
          {"type": "command", "command": "%(dir)s/lbrain-recall-first.sh"}
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "Bash|mcp__lbrain__.*",
        "hooks": [
          {"type": "command", "command": "%(dir)s/lbrain-recall-first.sh stamp"}
        ]
      },
      {
        "matcher": "Write|Edit",
        "hooks": [
          {"type": "command", "command": "%(dir)s/lbrain-autosync.sh"}
        ]
      }
    ]
  }
}
"""

TEMPLATES_README = """\
# LBrain dial-in templates

Written by `lbrain setup templates`. Before wiring anything in:

1. If `lbrain setup templates` printed "ready to wire in", skip this step: the hooks
   already watch your sources. Otherwise replace `__LBRAIN_SOURCE_DIRS__` in BOTH hook scripts with an ERE matching
   your indexed directories (the ones you `lbrain add-source`d).
2. Claude Code: merge `claude-code-settings-snippet.json` into your project's
   `.claude/settings.json` (or add the hooks via /config). Other harnesses: call
   the scripts from the equivalent pre/post tool events.
3. The memory-first hook default is WARN. `lbrain setup templates --recall-first block`
   (or `LBRAIN_FIRST_MODE=block` in the environment) makes it a gate: a read under
   your indexed folders is refused until the memory has been asked in this session.
   It needs BOTH entries of the snippet: the PreToolUse one checks, the PostToolUse
   one (`... stamp`) records each consult. Shell escape: `LBRAIN_OK="<the query you ran>"`.
4. Record what you installed so it stays auditable:
   `lbrain setup record hook "recall-first hook" --path <script> --undo "rm <script>"`
"""


def default_templates_dir() -> Path:
    """A folder of its own BESIDE the brain's home (~/.lbrain-hooks by default).
    Not the working directory: the project is usually an indexed source, and
    templates written there become the user's notes. Not inside the home: deleting
    the memory would leave the agent's settings pointing at files that are gone."""
    home = _config_dir()
    return home.parent / (home.name + "-hooks")


def _engine_path() -> Path | None:
    """The `lbrain` executable of THIS install, for the hooks to call."""
    import shutil, sys
    beside = Path(sys.executable).parent / "lbrain"
    if beside.is_file():
        return beside
    found = shutil.which("lbrain")
    return Path(found) if found else None


def _ere_literal(s: str) -> str:
    """`s` as a POSIX extended-regex literal (for grep -E)."""
    return re.sub(r"([\\.\[\]{}()*+?^$|])", r"\\\1", s)


def _source_patterns(sources) -> tuple[str, str]:
    """(recall pattern, autosync pattern) for the hooks' grep -E, from real paths.

    Each path is matched literally and as a WHOLE path component, so a sibling
    named like the source plus a suffix does not match. Both patterns go inside
    single quotes in a shell script: a path holding a quote or a newline is
    refused rather than pasted in.
    """
    lits = []
    for s in sources:
        s = str(s).rstrip("/")
        if "'" in s or "\n" in s or not s:
            raise ValueError(f"a source path with a quote or a newline cannot be written into the hooks: {s!r}")
        lits.append(_ere_literal(s))
    alt = "|".join(lits)
    return (f'({alt})(/|[[:space:]]|"|$)', f"^({alt})(/|$)")


def write_templates(target: Path, engine: Path | None = None, sources=None,
                    recall_mode: str = "warn", left_out=None) -> list[Path]:
    """Write hook + harness templates into `target`. Idempotent overwrite.

    The hooks get the engine's absolute path (shell-quoted); with none known the
    placeholder stays and the hooks fall back to `lbrain` on PATH."""
    import shlex
    if recall_mode not in ("warn", "block"):
        raise ValueError(f"recall_mode must be warn or block, got {recall_mode!r}")
    engine = engine or _engine_path()
    pats = _source_patterns(sources) if sources else None      # may raise: before anything is written
    target.mkdir(parents=True, exist_ok=True)
    out = []
    for name, body, execbit in (
        ("lbrain-recall-first.sh", HOOK_RECALL_FIRST, True),
        ("lbrain-autosync.sh", HOOK_AUTOSYNC, True),
        ("claude-code-settings-snippet.json",
         CLAUDE_SETTINGS_SNIPPET % {"dir": str(target)}, False),
        ("README.md", TEMPLATES_README, False),
    ):
        p = target / name
        if execbit and engine is not None:
            body = body.replace("__LBRAIN_BIN__", shlex.quote(str(engine)))
        if name == "lbrain-recall-first.sh":
            assert body.count("MODE_DEFAULT=__LBRAIN_FIRST_MODE__") == 1, name
            body = body.replace("MODE_DEFAULT=__LBRAIN_FIRST_MODE__", f"MODE_DEFAULT={recall_mode}")
        if execbit and pats is not None:
            pat = pats[0] if name == "lbrain-recall-first.sh" else pats[1]
            needle = "grep -qE '__LBRAIN_SOURCE_DIRS__'"
            assert body.count(needle) == 1, name
            body = body.replace(needle, f"grep -qE '{pat}'")
            # A ready hook must not tell its reader to go and edit it.
            body = body.replace(
                "# Replace __LBRAIN_SOURCE_DIRS__ with an ERE matching your indexed dirs,\n"
                "# e.g.  my-notes|second-brain|docs/decisions\n",
                "# The source pattern below was filled in by `lbrain setup templates`.\n"
                "# Nothing here needs editing; to change the folders, re-run that command.\n")
            body = body.replace(
                " Replace __LBRAIN_SOURCE_DIRS__ as in the recall hook.",
                " The source pattern below was filled in by `lbrain setup templates`.")
            assert "__LBRAIN_SOURCE_DIRS__" not in body, name
        p.write_text(body, encoding="utf-8")
        if execbit:
            p.chmod(p.stat().st_mode | 0o111)
        out.append(p)
    # Paths the person left out of the memory: the memory cannot answer for them,
    # so the memory-first hook never sends the agent there. One absolute path per line.
    lo = target / "lbrain-left-out.txt"
    keep = [str(m) for m in (left_out or []) if str(m).startswith("/") and "\n" not in str(m)]
    lo.write_text("".join(m + "\n" for m in keep), encoding="utf-8")
    out.append(lo)
    return out


# --------------------------------------------------------------------------- #
# The manifest — what the dial-in installed, and how to undo it                #
# --------------------------------------------------------------------------- #

MANIFEST_HEADER = """\
# LBrain setup manifest

Written by the dial-in (`lbrain setup`). One line per step actually performed.
This file is the undo path and the audit trail: `lbrain setup status` reads it,
and `lbrain doctor` warns when a recorded artifact has vanished (drift).

"""

_ENTRY_RE = re.compile(
    r"^- ts=(?P<ts>\S+) kind=(?P<kind>\S+) path=(?P<path>\S+) \| "
    r"(?P<desc>.*?) \| undo: (?P<undo>.*)$"
)

VALID_KINDS = ("hook", "mcp", "source", "memory", "core", "other")


def record_step(kind: str, desc: str, path: str | None = None,
                undo: str | None = None) -> bool:
    """Append a step to the manifest. Returns False (and writes nothing) if an
    entry with the same kind+path+desc already exists — re-running the dial-in
    repairs, never duplicates."""
    if kind not in VALID_KINDS:
        raise ValueError(f"kind must be one of {VALID_KINDS}, got {kind!r}")
    mp = manifest_path()
    entries = read_manifest()
    for e in entries:
        if (e["kind"], e["path"], e["desc"]) == (kind, path or "-", desc):
            return False
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"- ts={ts} kind={kind} path={path or '-'} | {desc} | undo: {undo or '(none recorded)'}\n"
    mp.parent.mkdir(parents=True, exist_ok=True)
    if not mp.exists():
        mp.write_text(MANIFEST_HEADER, encoding="utf-8")
    with mp.open("a", encoding="utf-8") as f:
        f.write(line)
    return True


def read_manifest() -> list[dict]:
    mp = manifest_path()
    if not mp.exists():
        return []
    entries = []
    for raw in mp.read_text(encoding="utf-8").splitlines():
        m = _ENTRY_RE.match(raw)
        if m:
            entries.append(m.groupdict())
    return entries


def drift_check() -> list[str]:
    """Recorded artifacts that no longer exist. A warning, not an error: the
    user may have removed them deliberately — but silently diverging from the
    manifest is the failure mode this file exists to prevent."""
    warnings = []
    for e in read_manifest():
        p = e["path"]
        if p != "-" and not Path(p).expanduser().exists():
            warnings.append(
                f"{e['kind']} recorded at {p} is GONE (was: {e['desc']}) — "
                f"remove the manifest line if intentional")
    return warnings
