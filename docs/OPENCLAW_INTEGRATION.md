# OpenClaw integration

The bot talks to an OpenClaw gateway (`OpenClawGateway`, `OpenClawToken`) over HTTP
(`/v1/chat/completions`) and over the gateway's WebSocket RPC. This page lists what the bot
reads and writes on the shared host so that other tools can stay out of its way, and vice versa.

## Gateway config keys the bot patches (`config.patch`)

`OpenClawClient.ensure_agent_exists()` in `utils/openclaw.py` runs before a chat request whenever
a user's agent is missing or its model chain differs from the routed one. It calls `config.get`,
then `config.patch` with the `baseHash` it just read (optimistic concurrency: if another writer
changed the config in between, the gateway is expected to reject the patch; the bot logs the
error and tries again on the next message).

The patch body contains only:

| Key | What is written |
|---|---|
| `agents.list` | The **whole list** is re-sent: every existing entry as read, with this user's entry replaced or appended as `{"id": "<name>-user-<discord id>", "name": "<Name> (<user>)", "model": {"primary": <routed model>, "fallbacks": [<fallback chain>]}}` |
| `models.providers.localai.baseUrl` | Only when `OpenClawModelEndpoint` is set: that URL |
| `models.providers.localai.apiKey` | Only when `OpenClawModelEndpoint` is set: `OpenClawBearer` (default `password`) |

`<name>` is the config `Name`, lower-cased with spaces as hyphens (`jennifer`, `lauren`, ...).

Guidance for other tools that write the gateway config:

* Do not hand-edit or overwrite `agents.list` entries whose id starts with `<name>-user-`; the bot
  will put its own `model.primary` / `model.fallbacks` back on the next message.
* Because `agents.list` is replaced as a whole, an entry another tool adds between the bot's
  `config.get` and `config.patch` is protected only by the `baseHash` check. Always patch with a
  fresh `baseHash` and retry on a hash mismatch, as the bot does.
* Leave `models.providers.localai.baseUrl` / `.apiKey` to the bot if `OpenClawModelEndpoint` is
  set, or leave `OpenClawModelEndpoint` empty and manage the provider elsewhere. Not both.
* The bot writes no other config keys.

Other RPC methods used (they do not go through `config.patch`):

| Method | When | Scope |
|---|---|---|
| `agents.create` | first message from a user | agent `<name>-user-<discord id>`, workspace `~/.openclaw/workspaces/<agent id>` |
| `agents.files.set` | with every agent upsert | `IDENTITY.md` and `SOUL.md` of that agent |
| `agents.delete` | `!recreate agent` / `!reset agent` | that agent (and a legacy "pretty" id built from `Name` and the user name) |
| `sessions.patch` | `!change model` / agent deletion | session `<name>:user:<discord id>` |
| `sessions.reset` | `!new session` | same session |

## Operator stop flag

File: `$ROOT/skills/enforce-safety/state/kill/GLOBAL.flag`, where `ROOT` is
`$OPENCLAW_ROOT_HOME` or `~/.openclaw`. Override the full path with `OPENCLAW_STOP_FLAG`.
Content: JSON `{"ts": "<ISO-8601 UTC>", "reason": "<text>"}`; **existence alone means stop**.

While the flag exists the bot starts no new chat, image or video generation
(`utils/operator_state.py`):

* chat messages get the short reply "Paused by operator" and are not added to history;
* `!draw` / `!send` / `!txt2vid` are answered the same way and nothing is queued; tasks already
  queued are answered with the pause message when their turn comes;
* `!status` shows "Operator Stop Flag: Paused by operator" with the flag's `ts` and `reason`;
* music, voice-channel and admin commands keep working.

The check is cached for 5 seconds. A missing file or directory means "not stopped". Only an
error while looking for the flag (for example a permission error) fails open, with a warning in
the log. The bot never creates or removes the flag.

In Docker the flag is outside the container. Mount its directory read-only and set the variable
(example in `docker-compose-lauren.yml`):

```yaml
    volumes:
      - ${HOME}/.openclaw/skills/enforce-safety/state/kill:/openclaw/kill:ro
    environment:
      - OPENCLAW_STOP_FLAG=/openclaw/kill/GLOBAL.flag
```

Mount the directory, not the file, so that a flag created later becomes visible.

## Shared budget file

File: `$ROOT/skills/model-router/.budget_info` (override: `OPENCLAW_BUDGET_FILE`), written by the
model-router skill: one line `spent:limit:percent:use_or` (USD spent, USD limit, integer percent,
`true` if the figure came from the OpenRouter API).

`route_and_update_config()` reads it (cached 5 s) and passes `spent` and `limit` to
`utils/model_router.route_message()`:

* at 90 % of the limit or more, the `intelligence` tier is downgraded to `highspeed`;
* at 95 % or more, score-based routing is forced to `highspeed`.

Explicit prefixes (`@kimi`, `@uncensored`, ...) and the `uncensored` content route are decided
before the budget check and are not affected. If the file is absent or unparsable the router is
called exactly as before (no budget pressure). The bot never writes the file.

Tier names are the shared vocabulary: `highspeed`, `intelligence`, `uncensored`
(`model_router` section of the config; `ModelTier` in `utils/model_router.py`).

## Logging

Outbound chat requests and inbound replies are logged at INFO with ids and sizes only (model,
agent, session, message count, characters). Full payloads are logged at DEBUG.
