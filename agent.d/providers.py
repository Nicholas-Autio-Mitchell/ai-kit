"""Read-only provider login and model checks for AI Kit."""
import json
import os
import re
import shutil
import subprocess
import sys

issues = []

def warn(message):
    issues.append(message)
    print("  ! " + message)


def probe(*command):
    try:
        return subprocess.check_output(
            command, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8
        ).decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return None


def json_probe(*command):
    try:
        result = json.loads(probe(*command) or "{}")
        return result if isinstance(result, dict) else {}
    except ValueError:
        return {}


if shutil.which("claude"):
    model = os.getenv("AGENT_CLAUDE_MODEL") or "opus"
    if json_probe("claude", "auth", "status", "--json").get("loggedIn") is True:
        print(f"  ✓ Claude signed in. Requested model {model} resolves at launch.")
    else:
        warn("Claude sign-in unconfirmed. Check 'claude auth status' or run 'claude auth login'.")

if shutil.which("codex"):
    if probe("codex", "login", "status") is None:
        warn("Codex sign-in unconfirmed. Check 'codex login status' or run 'codex login'.")
    else:
        print("  ✓ Codex signed in.")
        models = json_probe("codex", "debug", "models").get("models")
        requested = os.getenv("AGENT_CODEX_MODEL") or "gpt-6.3-astra"
        if isinstance(models, list) and models:
            models = [m for m in models if isinstance(m, dict) and m.get("slug")]
            if any(m["slug"] == requested for m in models):
                print(f"  ✓ Codex catalogue lists {requested}.")
            else:
                warn(f"Codex catalogue does not list {requested}. Check AGENT_CODEX_MODEL.")
        else:
            warn("Codex model catalogue unavailable. Check 'codex debug models'.")

if shutil.which("cursor-agent"):
    if json_probe("cursor-agent", "status", "--format", "json").get("isAuthenticated") is not True:
        warn("Cursor sign-in unconfirmed. Check 'cursor-agent status' or run 'cursor-agent login'.")
    else:
        print("  ✓ Cursor signed in.")
        catalog = probe("cursor-agent", "models") or ""
        ids = set(re.findall(r"^(\S+) - ", catalog, re.MULTILINE))
        requested = os.getenv("AGENT_GEMINI_MODEL") or "gemini-4-neon-xhigh"
        family, _, params = requested.partition("[")
        effort = re.search(r"(?:^|,)\s*reasoning_effort=([^,\]]+)", params)
        entry = family + "-" + effort[1] if effort else family
        if entry in ids:
            print(f"  ✓ Cursor catalogue lists {entry}.")
        elif not effort and any(f"{family}-{level}" in ids for level in ("low", "medium", "high", "xhigh", "max")):
            print(f"  ✓ Cursor catalogue lists the {family} family. Requested parameters resolve at launch.")
        elif ids:
            warn(f"Cursor catalogue does not list {entry}. Check AGENT_GEMINI_MODEL.")
        else:
            warn("Cursor model catalogue unavailable. Check 'cursor-agent models'.")

if issues and "--required" in sys.argv:
    sys.exit(1)
