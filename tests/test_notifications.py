from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import klynt_ha_notify as notify


class Notifications(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.config = self.home / ".config" / "klynt-ha-notify"
        self.hooks = self.home / ".klynt" / "hooks"
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {"USER": "example-user", "PATH": os.environ["PATH"]}, clear=True).start()
        patch.object(notify, "config_directory", return_value=self.config).start()

    def run_hook(self, payload):
        output = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), redirect_stdout(output):
            self.assertEqual(notify.run_hook(), 0)
        self.assertIs(json.loads(output.getvalue())["cancel"], False)

    def test_full_payload_contract_for_all_events(self):
        cases = (
            ({"hookName": "tool_call", "tool_call": {"name": "ask_question", "input": {"question": "private"}}},
             "klynt.waiting_for_answer", "Klynt is waiting for your answer."),
            ({"hookName": "agent_end", "turn": {"status": "completed", "outputText": "private"}},
             "klynt.response_completed", "Klynt finished responding to your message."),
            ({"hookName": "agent_error", "error": {"message": "private"}},
             "klynt.response_failed", "Klynt stopped because of an error and needs your attention."),
        )
        for payload, event, message in cases:
            with self.subTest(event=event):
                payload["taskId"] = "example-task"
                self.assertEqual(notify.notification(payload, {}), {
                    "event": event, "actor": {"name": "example-user"}, "message": message,
                    "data": {"message": message, "task_id": "example-task"},
                })

    def test_actor_override_and_opt_in_to_details(self):
        payload = {"hookName": "agent_end", "turn": {"outputText": "detail"}}
        result = notify.notification(payload, {"actorName": "another-user", "includeDetails": True})
        self.assertEqual(result["actor"], {"name": "another-user"})
        self.assertEqual(result["message"], "Klynt finished responding to your message.\n\ndetail")
        self.assertEqual(result["data"]["message"], result["message"])

    def test_completion_preference_and_irrelevant_events(self):
        self.assertIsNone(notify.notification({"hookName": "agent_end"},
                                              {"clients": {"cli": {"responseCompleted": False}}}))
        for payload in (
            {"hookName": "agent_end", "turn": {"status": "aborted"}},
            {"hookName": "agent_error", "parent_agent_id": "root"},
            {"hookName": "tool_call", "tool_call": {"name": "unrelated_tool"}},
        ):
            self.assertIsNone(notify.notification(payload, {}))

    def test_mistake_limit_shutdown_uses_the_failure_payload(self):
        for reason in (
            "Maximum consecutive mistakes reached (3)",
            "mistake_limit_reached",
            "Stopped after 3/3 consecutive mistakes (tool_error) at iteration 4.",
        ):
            with self.subTest(reason=reason):
                payload = {"hookName": "session_shutdown", "reason": reason, "taskId": "example-task"}
                self.assertEqual(notify.notification(payload, {}),
                                 notify.notification({"hookName": "agent_error", "taskId": "example-task"}, {}))
                self.assertTrue(notify.notification(payload, {"includeDetails": True})["message"].endswith(reason))
                self.assertIsNone(notify.notification({**payload, "parent_agent_id": "root"}, {}))

    def test_ordinary_session_shutdown_sends_no_alert(self):
        for reason in (None, "user cancelled", "session closed", "aborted"):
            payload = {"hookName": "session_shutdown", "reason": reason}
            self.assertIsNone(notify.notification(payload, {}))

    def test_missing_and_empty_url_allow_klynt_to_continue(self):
        payload = {"hookName": "agent_end"}
        with patch.object(notify, "build_opener") as opener:
            self.run_hook(payload)
            self.config.mkdir(parents=True)
            notify.webhook_file(self.config).write_text("\n", encoding="utf-8")
            self.run_hook(payload)
            opener.assert_not_called()

    def test_sender_uses_expected_json_and_hides_transport_failure(self):
        self.config.mkdir(parents=True)
        endpoint = "https://example.invalid/api/webhook/example-id"
        notify.webhook_file(self.config).write_text(endpoint, encoding="utf-8")
        opener = Mock()
        opener.open.side_effect = OSError(endpoint)
        payload = {"hookName": "agent_error", "taskId": "example-task"}
        with patch.object(notify, "build_opener", return_value=opener):
            self.run_hook(payload)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(json.loads(request.data), notify.notification(payload, {}))
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 3)
        log = (self.config / "delivery.jsonl").read_text()
        self.assertIn("failed:OSError", log)
        self.assertNotIn(endpoint, log)

    @unittest.skipIf(os.name != "posix", "CLI hooks run on Unix-like systems")
    def test_installer_is_repeatable_and_keeps_existing_configuration(self):
        output = io.StringIO()
        launcher = Path(sys.executable)
        with redirect_stdout(output):
            notify.install_hooks(launcher, self.hooks, self.config)
            self.assertIn("Set up notifications", output.getvalue())
        self.config.mkdir(parents=True)
        url_file = notify.webhook_file(self.config)
        url_file.write_text("example-private-url", encoding="utf-8")
        output = io.StringIO()
        with redirect_stdout(output):
            notify.install_hooks(launcher, self.hooks, self.config)
        self.assertNotIn("Set up notifications", output.getvalue())
        self.assertNotIn("example-private-url", output.getvalue())
        self.assertEqual(url_file.read_text(), "example-private-url")
        self.assertEqual({p.name for p in self.hooks.iterdir()}, {*notify.HOOK_NAMES, "klynt_ha_notify.py"})
        plugin = self.hooks.parent / "plugins" / "klynt-ha-notify.js"
        self.assertIn("/libexec/mistake-limit.js", plugin.read_text())

    @unittest.skipIf(os.name != "posix", "CLI hooks run on Unix-like systems")
    def test_install_preserves_conflicts_and_unrelated_hooks(self):
        self.hooks.mkdir(parents=True)
        conflict = self.hooks / "TaskComplete.py"
        unrelated = self.hooks / "PostToolUse.py"
        for path in (conflict, unrelated):
            path.write_text("existing hook", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "manual integration"):
            notify.install_hooks(Path(sys.executable), self.hooks, self.config)
        self.assertEqual({p.name for p in self.hooks.iterdir()}, {conflict.name, unrelated.name})
        self.assertEqual(conflict.read_text(), "existing hook")

    @unittest.skipIf(os.name != "posix", "CLI hooks run on Unix-like systems")
    def test_unavailable_brew_launcher_allows_klynt_to_continue(self):
        launcher = self.home / "klynt-ha-notify"
        launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        launcher.chmod(0o700)
        with redirect_stdout(io.StringIO()):
            notify.install_hooks(launcher, self.hooks, self.config)
        launcher.unlink()
        result = subprocess.run([sys.executable, str(self.hooks / "TaskComplete.py")],
                                input='{"hookName":"agent_end"}', capture_output=True, text=True, check=True)
        self.assertIs(json.loads(result.stdout)["cancel"], False)


if __name__ == "__main__":
    unittest.main()
