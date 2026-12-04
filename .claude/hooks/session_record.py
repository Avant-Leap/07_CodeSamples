#!/usr/bin/env python3
"""AvantLeap session record for this repository (SessionEnd hook).

Installed into each AvantLeap repository as `.claude/hooks/session_record.py` by
`00_AvantleapCore/00_Infrastructure/lib/install_repo_session_hook.py`. Do not edit the installed
copies: change this file in 00_AvantleapCore and run the installer again.

When 00_AvantleapCore is on this machine, it hands the session to the brain's own hook, which writes
this repository's record in `_inbox/sessions/` and the brain's copy for triage. When it is not, it
writes this repository's record itself: who worked here (Claude account, git user, computer) and what
changed. It never breaks a session: every failure exits 0.
"""
import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CORES = [os.environ.get("AVANTLEAP_CORE", ""), str(REPO.parent / "00_AvantleapCore"),
         "C:/02_Avantleap/00_AvantleapCore", "~/Documents/Avantleap/00_AvantleapCore"]


def git(*args):
    try:
        r = subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True,
                           encoding="utf-8", timeout=15)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def account():
    places = [Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json"] if os.environ.get("CLAUDE_CONFIG_DIR") else []
    for p in places + [Path.home() / ".claude.json"]:
        try:
            a = json.loads(p.read_text(encoding="utf-8")).get("oauthAccount") or {}
            if a.get("emailAddress"):
                return a["emailAddress"] + (f" ({a.get('displayName')})" if a.get("displayName") else "")
        except Exception:
            continue
    return ""


def main():
    raw = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
    for c in CORES:
        hook = Path(c).expanduser() / "00_Infrastructure" / "brain" / "hooks.py" if c else None
        if hook and hook.is_file():
            subprocess.run([sys.executable, str(hook), "session-end"], input=raw, text=True, timeout=25)
            return
    data = json.loads(raw) if raw.strip() else {}
    changed = [l for l in git("status", "--porcelain").splitlines() if l.strip()]
    commits = git("log", "--since=18 hours ago", "--format=%h %s").splitlines()
    if not changed and not commits:
        return
    now = datetime.now(timezone.utc)
    sid = str(data.get("session_id") or "unknown")
    L = [f"# Session record {now:%Y-%m-%d %H:%M} UTC", "",
         "> Captured automatically by the SessionEnd hook: who worked in this repository, and what they did.",
         "> Written here because 00_AvantleapCore is not on this machine, so the brain has no copy.", "",
         f"- Session: `{sid}`"]
    if account():
        L.append(f"- Account: `{account()}`")
    L += [f"- Git user: {git('config', 'user.name')} <{git('config', 'user.email')}>",
          f"- Computer: `{platform.node()}`", f"- Repository: `{REPO.name}`",
          f"- Branch: `{git('rev-parse', '--abbrev-ref', 'HEAD') or '?'}`"]
    if commits:
        L += ["", "## Commits in the last 18 hours", ""] + [f"- {c}" for c in commits[:30]]
    if changed:
        L += ["", f"## Uncommitted changes ({len(changed)})", ""] + [f"- `{c.strip()}`" for c in changed[:40]]
    out = REPO / "_inbox" / "sessions"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{now:%y%m%d_%H%M%S}_{sid[:8]}.md").write_text("\n".join(L) + "\n", encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
