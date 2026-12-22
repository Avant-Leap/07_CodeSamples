#!/usr/bin/env python3
"""AvantLeap session record for this repository (SessionEnd hook).

Installed into each AvantLeap repository as `.claude/hooks/session_record.py` by
`00_AvantleapCore/00_Infrastructure/lib/install_repo_session_hook.py`. Do not edit the installed
copies: change this file in 00_AvantleapCore and run the installer again.

When 00_AvantleapCore is on this machine, it hands the session to the brain's own hook, which writes
this repository's record in `_inbox/sessions/` and the brain's copy for triage. When it is not, it
writes this repository's record itself: who worked here (Claude account, git user, computer) and what
changed. It never breaks a session: every failure exits 0.

Core is looked for in $AVANTLEAP_CORE, next to this repository, and in ~/Documents/Avantleap. Its
hooks.py runs only when the user owns it and no one else can change it (`trusted`): a folder that
other local users can write, such as one made in the root of C:\\ with the default permissions, would
let them run code as this user at the end of every session. A Core that fails the check is skipped,
and this repository's own record says so.
"""
import json
import os
import platform
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CORES = [os.environ.get("AVANTLEAP_CORE", ""), str(REPO.parent / "00_AvantleapCore"),
         "~/Documents/Avantleap/00_AvantleapCore"]

# Windows principals that stand for "other users": Everyone, Authenticated Users, Users, Interactive,
# Anonymous, Guests. A SID that ends in -513 is a domain's Domain Users.
_BROAD = {"WD", "S-1-1-0", "AU", "S-1-5-11", "BU", "S-1-5-32-545", "IU", "S-1-5-4", "AN", "S-1-5-7",
          "BG", "S-1-5-32-546", "DU"}
# Owners that are not another user: SYSTEM, Administrators, TrustedInstaller.
_SAFE_OWNERS = {"SY", "S-1-5-18", "BA", "S-1-5-32-544",
                "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"}
# SDDL access codes as bits, and the bits that let a principal change, replace or delete a file or folder:
# write/add file (0x2), append/add folder (0x4), delete child (0x40), delete, write DAC, write owner,
# generic all and write, maximum allowed.
_CODES = {"GA": 0x10000000, "GR": 0x80000000, "GW": 0x40000000, "GX": 0x20000000, "RC": 0x20000,
          "SD": 0x10000, "WD": 0x40000, "WO": 0x80000, "RP": 0x10, "WP": 0x20, "CC": 0x1, "DC": 0x2,
          "LC": 0x4, "SW": 0x8, "LO": 0x80, "DT": 0x40, "CR": 0x100, "FA": 0x1F01FF, "FR": 0x120089,
          "FW": 0x120116, "FX": 0x1200A0}
_WRITE = 0x2 | 0x4 | 0x40 | 0x10000 | 0x40000 | 0x80000 | 0x10000000 | 0x40000000 | 0x2000000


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


# ── who may change a file ─────────────────────────────────────────────────────────────────────────


def _sddl(path):
    """The owner and DACL of `path` as an SDDL string (Windows)."""
    import ctypes
    from ctypes import wintypes
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi.GetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p,
                                             ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                             ctypes.POINTER(ctypes.c_void_p)]
    advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    info = 0x1 | 0x4  # OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
    sd = ctypes.c_void_p()
    rc = advapi.GetNamedSecurityInfoW(str(path), 1, info, None, None, None, None, ctypes.byref(sd))
    if rc:
        raise OSError(rc, "GetNamedSecurityInfoW failed", str(path))
    try:
        text = ctypes.c_void_p()
        if not advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(sd, 1, info, ctypes.byref(text), None):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return ctypes.wstring_at(text.value)
        finally:
            kernel.LocalFree(text)
    finally:
        kernel.LocalFree(sd)


def _user_sid():
    out = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, timeout=10).stdout
    return out.strip().split(",")[-1].strip().strip('"')


def _mask(rights):
    if rights.lower().startswith("0x"):
        return int(rights, 16)
    bits = 0
    for i in range(0, len(rights), 2):
        bits |= _CODES.get(rights[i:i + 2], _WRITE)  # an unknown code counts as write
    return bits


def sddl_problem(sddl, user_sid):
    """Why an object with this security descriptor could be changed by another user, or "" if it cannot."""
    m = re.match(r"O:(.+?)(?=[DGS]:|$)", sddl)
    owner = m.group(1) if m else ""
    if owner != user_sid and owner not in _SAFE_OWNERS:
        return f"owned by {owner or 'nobody'}"
    dacl = re.search(r"D:([^()]*)((?:\([^)]*\))*)", sddl)
    if not dacl:
        return "open to everyone (it has no access list)"
    for ace in re.findall(r"\(([^)]*)\)", dacl.group(2)):
        parts = ace.split(";")
        if len(parts) < 6 or parts[0] != "A" or "IO" in parts[1]:
            continue
        sid = parts[5]
        if (sid in _BROAD or sid.endswith("-513")) and _mask(parts[2]) & _WRITE:
            return f"writable by {sid}"
    return ""


def trusted(hook, root):
    """(True, "") when `hook` and every folder from it up to `root` belong to this user and no other user
    can change them; else (False, why). Any doubt (an error reading the permissions) counts as untrusted."""
    try:
        hook = Path(hook).resolve()
        root = Path(root).resolve()
        chain = [hook] + [p for p in hook.parents if p == root or root in p.parents]
        if os.name == "nt":
            user = _user_sid()
            if not user.startswith("S-1-"):
                return False, "the current user's SID could not be read"
            for p in chain:
                why = sddl_problem(_sddl(p), user)
                if why:
                    return False, f"{p} is {why}"
        else:
            for p in chain:
                st = p.stat()
                if st.st_uid not in (os.getuid(), 0):
                    return False, f"{p} is owned by uid {st.st_uid}"
                if st.st_mode & 0o022:
                    return False, f"{p} can be written by its group or by others"
        return True, ""
    except Exception as e:  # noqa: BLE001 - fail closed
        return False, f"its permissions could not be read ({type(e).__name__})"


# ── the hook ──────────────────────────────────────────────────────────────────────────────────────


def main():
    raw = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
    refused = ""
    for c in CORES:
        if not c:
            continue
        core = Path(c).expanduser()
        hook = core / "00_Infrastructure" / "brain" / "hooks.py"
        if not hook.is_file():
            continue
        ok, why = trusted(hook, core)
        if ok:
            subprocess.run([sys.executable, str(hook), "session-end"], input=raw, text=True, timeout=25)
            return
        refused = refused or f"{core} was not used: {why}."
    data = json.loads(raw) if raw.strip() else {}
    changed = [l for l in git("status", "--porcelain").splitlines() if l.strip()]
    commits = git("log", "--since=18 hours ago", "--format=%h %s").splitlines()
    if not changed and not commits:
        return
    now = datetime.now(timezone.utc)
    sid = str(data.get("session_id") or "unknown")
    why_here = (f"> Written here because the 00_AvantleapCore on this machine can be changed by other users ({refused}),"
                " so its hook was not run." if refused else
                "> Written here because 00_AvantleapCore is not on this machine, so the brain has no copy.")
    L = [f"# Session record {now:%Y-%m-%d %H:%M} UTC", "",
         "> Captured automatically by the SessionEnd hook: who worked in this repository, and what they did.",
         why_here, "", f"- Session: `{sid}`"]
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
