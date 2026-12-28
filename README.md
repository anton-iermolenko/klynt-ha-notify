# Klynt Home Assistant notifications

Send Home Assistant notifications when the Klynt CLI asks a question, finishes a response, or stops with an error or after repeated mistakes. Hook delivery is best effort. An absent or empty webhook file leaves Klynt running normally, and network requests time out after three seconds.

## Install with Homebrew

```sh
brew install anton-iermolenko/repack/klynt-ha-notify
klynt-ha-notify install-hooks
```

For automatic setup on fresh containers, add the formula and Homebrew Bundle setup step to your Brewfile:

```ruby
tap "anton-iermolenko/repack"
brew "anton-iermolenko/repack/klynt-ha-notify", trusted: true,
     postinstall: '"${HOMEBREW_PREFIX}/opt/klynt-ha-notify/bin/klynt-ha-notify" install-hooks'
```

The setup command writes executable hooks to `~/.klynt/hooks/`, or `$KLYNT_DIR/hooks/` if set. It also registers a bundled mistake-limit observer in the matching `plugins/` directory. The observer acts only for sessions whose client is `klynt-cli` (the pre-rebrand `cline-cli` is also accepted). Run setup as the user who runs the CLI. Setup preserves unrelated hooks and stops before overwriting a conflicting file. If the webhook file needs to be set up, the command prints its location.

## Configure Home Assistant

Use [the example automation](home-assistant-automation.example.yaml) in your Home Assistant configuration. Set `klynt_webhook_id` in its private `secrets.yaml` to a long random value, then choose the notification action or device you want. Copy the full webhook URL into a private file readable by the Klynt CLI user:

```sh
install -d -m 0700 "$HOME/.config/klynt-ha-notify"
install -m 0600 /run/secrets/klynt-ha-webhook-url \
  "$HOME/.config/klynt-ha-notify/webhook-url"
```

Use the path to your own secret source in place of `/run/secrets/klynt-ha-webhook-url`. The file contains one line, such as `https://ha.example.invalid/api/webhook/<private-webhook-id>`. The full URL is a credential. Set `KLYNT_HA_WEBHOOK_FILE` to use a directly mounted file instead. The example automation accepts requests from the local network. Test delivery from the machine or container running Klynt and confirm the automation ran in Home Assistant's traces.

Optional settings go in `~/.config/klynt-ha-notify/settings.json`. See [the example](settings.example.json). `actorName` sets your automation's routing identity and defaults to the CLI user's name. `clients.cli.responseCompleted` defaults to `true`. `includeDetails` defaults to `false`; when enabled, up to 1,500 characters of the question, response, or error can be included in the webhook. The sender rereads settings and the URL on each event. The local `delivery.jsonl` log records delivery status and event type.

## Events and payload

| CLI hook | Home Assistant event |
| --- | --- |
| `PreToolUse.py` for a question tool | `klynt.waiting_for_answer` |
| `TaskComplete.py` after a successful response | `klynt.response_completed` |
| `TaskError.py` after a terminal error | `klynt.response_failed` |
| Bundled observer when the CLI stops after too many consecutive mistakes | `klynt.response_failed` |

```json
{
  "event": "klynt.waiting_for_answer",
  "actor": { "name": "example-user" },
  "message": "Klynt is waiting for your answer.",
  "data": {
    "message": "Klynt is waiting for your answer.",
    "task_id": "example-task"
  }
}
```

The payload uses `trigger.json` in Home Assistant. Delivery uses one JSON POST per matching CLI event. A successful HTTP response confirms the request, and the Home Assistant trace shows whether the automation ran.

Run the test suite with `python3 -B -m unittest discover -s tests -v`.
