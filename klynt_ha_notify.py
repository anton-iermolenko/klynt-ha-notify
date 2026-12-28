#!/usr/bin/env python3
"""Send Klynt CLI lifecycle notifications to a Home Assistant webhook."""

import argparse
from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


HOOK_NAMES = ("PreToolUse.py", "TaskComplete.py", "TaskError.py")
QUESTION_TOOLS = ("ask_question", "ask_followup_question", "plan_mode_respond")
MISTAKE_LIMIT = re.compile(
    r"\b(?:max(?:imum)? consecutive mistakes reached|mistake_limit_reached|"
    r"stopped after \d+/\d+ consecutive mistakes)\b", re.IGNORECASE,
)
MAX_INPUT = 1024 * 1024
CONTINUE = '{"cancel": false, "contextModification": "", "errorMessage": ""}'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def config_directory():
    return Path.home() / ".config" / "klynt-ha-notify"


def webhook_file(config_dir):
    override = os.environ.get("KLYNT_HA_WEBHOOK_FILE")
    return Path(override).expanduser() if override else config_dir / "webhook-url"


def read_settings(config_dir):
    override = os.environ.get("KLYNT_HA_NOTIFY_SETTINGS_FILE")
    path = Path(override).expanduser() if override else config_dir / "settings.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return settings if isinstance(settings, dict) else {}


def response_completed_enabled(settings):
    clients = settings.get("clients")
    cli = clients.get("cli") if isinstance(clients, dict) else None
    if isinstance(cli, dict) and isinstance(cli.get("responseCompleted"), bool):
        return cli["responseCompleted"]
    return settings.get("responseCompleted") is not False


def notification(payload, settings):
    if not isinstance(payload, dict) or payload.get("parent_agent_id"):
        return None

    hook = payload.get("hookName")
    detail = ""
    if hook == "tool_call":
        tool = payload.get("tool_call")
        if not isinstance(tool, dict) or tool.get("name") not in QUESTION_TOOLS:
            return None
        parameters = tool.get("input")
        if isinstance(parameters, dict):
            detail = parameters.get("question") or parameters.get("response")
        event = "klynt.waiting_for_answer"
        message = "Klynt is waiting for your answer."
    elif hook == "agent_end":
        turn = payload.get("turn")
        if isinstance(turn, dict):
            if turn.get("status", "completed") != "completed":
                return None
            detail = turn.get("outputText")
        if not response_completed_enabled(settings):
            return None
        event = "klynt.response_completed"
        message = "Klynt finished responding to your message."
    elif hook in ("agent_error", "session_shutdown"):
        if hook == "session_shutdown":
            detail = payload.get("reason")
            if not isinstance(detail, str) or not MISTAKE_LIMIT.search(detail):
                return None
        else:
            error = payload.get("error")
            if isinstance(error, dict):
                detail = error.get("message")
        event = "klynt.response_failed"
        message = "Klynt stopped because of an error and needs your attention."
    else:
        return None

    if settings.get("includeDetails") is True and isinstance(detail, str) and detail.strip():
        message += "\n\n" + detail.strip()[:1500]
    actor = settings.get("actorName")
    if not isinstance(actor, str) or not actor.strip():
        actor = os.environ.get("USER") or getpass.getuser()
    task_id = payload.get("taskId")
    return {
        "event": event,
        "actor": {"name": actor},
        "message": message,
        "data": {"message": message, "task_id": task_id if isinstance(task_id, str) else ""},
    }


def record_status(config_dir, event, status):
    try:
        config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = config_dir / "delivery.jsonl"
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a") as log:
            log.write(json.dumps({
                "time": datetime.now(timezone.utc).isoformat(),
                "event": event,
                "status": status,
            }) + "\n")
    except OSError:
        pass


def send(body, config_dir):
    try:
        url = webhook_file(config_dir).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        record_status(config_dir, body["event"], "webhook_file_unreadable")
        return
    if not url:
        return

    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
            record_status(config_dir, body["event"], "invalid_url")
            return
        request = Request(url, data=json.dumps(body).encode("utf-8"),
                          headers={"Content-Type": "application/json"}, method="POST")
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=3) as response:
            status = "sent" if 200 <= response.status < 300 else "http_error"
    except Exception as error:
        status = "failed:" + type(error).__name__
    record_status(config_dir, body["event"], status)


def run_hook():
    try:
        raw = sys.stdin.read(MAX_INPUT + 1)
        if len(raw) <= MAX_INPUT:
            config_dir = config_directory()
            body = notification(json.loads(raw), read_settings(config_dir))
            if body is not None:
                send(body, config_dir)
    except Exception:
        pass
    print(CONTINUE)
    return 0


def hook_files(launcher):
    wrapper = b"#!/usr/bin/env python3\nfrom klynt_ha_notify import main\n\nmain()\n"
    bridge = f'''#!/usr/bin/env python3
import os


def main():
    command = {str(launcher)!r}
    try:
        os.execv(command, [command])
    except OSError:
        print({CONTINUE!r})


if __name__ == "__main__":
    main()
'''.encode("utf-8")
    return {"klynt_ha_notify.py": bridge, **dict.fromkeys(HOOK_NAMES, wrapper)}


def install_hooks(launcher, hooks_dir, config_dir):
    if not launcher.is_file() or not os.access(launcher, os.X_OK):
        raise ValueError("Install the Homebrew package before installing the hooks.")

    files = {hooks_dir / name: (contents, 0o700) for name, contents in hook_files(launcher).items()}
    plugin = hooks_dir.parent / "plugins" / "klynt-ha-notify.js"
    bundled_plugin = launcher.parent.parent / "libexec" / "mistake-limit.js"
    plugin_import = f"export {{ default }} from {json.dumps(str(bundled_plugin))};\n"
    files[plugin] = (plugin_import.encode("utf-8"), 0o600)

    existing = set()
    for target, (contents, mode) in files.items():
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError(f"Existing hook needs manual integration: {target}")
        if target.is_file():
            if target.read_bytes() != contents or (mode & 0o100 and not os.access(target, os.X_OK)):
                raise ValueError(f"Existing hook needs manual integration: {target}")
            existing.add(target)

    created = []
    try:
        for target, (contents, mode) in files.items():
            if target in existing:
                continue
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=target.parent) as staged:
                staged.write(contents)
                staged.flush()
                os.fchmod(staged.fileno(), mode)
                os.link(staged.name, target)
                created.append(target)
    except OSError:
        for target in reversed(created):
            target.unlink()
        raise

    print(f"Klynt CLI hooks installed in {hooks_dir}")
    print(f"Klynt CLI mistake-limit observer installed in {plugin}")
    path = webhook_file(config_dir)
    try:
        configured = bool(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        configured = False
    if not configured:
        print(f"Set up notifications by saving the Home Assistant webhook URL in {path} (mode 0600).")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", choices=("install-hooks",),
                        help="install executable Klynt CLI hooks for the current user")
    args = parser.parse_args()
    if args.command == "install-hooks":
        klynt_home = os.environ.get("KLYNT_DIR")
        hooks_dir = (Path(klynt_home).expanduser() if klynt_home else Path.home() / ".klynt") / "hooks"
        # The formula invokes this file through its stable opt path.
        launcher = Path(__file__).absolute().parents[1] / "bin" / "klynt-ha-notify"
        try:
            install_hooks(launcher, hooks_dir, config_directory())
        except (OSError, ValueError) as error:
            parser.exit(1, f"klynt-ha-notify: {error}\n")
        return 0
    return run_hook()


if __name__ == "__main__":
    raise SystemExit(main())
