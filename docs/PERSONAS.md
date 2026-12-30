# Personas: running the bot as "Lauren" (or anyone else)

The bot's identity is configuration, not code. The Python package still says "Jennifer" in class
names (`JenniferBot`, `JenniferConfig`), but everything a user sees comes from the config file.
"Lauren" (the 2024 predecessor of this repository, now archived) is therefore just a second
config file.

## What makes a persona

| Config key | Effect |
|---|---|
| `Name` | Name the bot answers to, name in prompts, `!status` title, log file (`logs/<name>.log`), history file (`<Name>_message_histories.json`), and the OpenClaw prefix: agents are `<name>-user-<discord id>`, sessions `<name>:user:<discord id>` |
| `Personality` | Persona text for the OpenAI-compatible fallback backends |
| `Appearance` | Visual description used when the bot draws itself |
| `OpenClawPersonality` (or legacy `OpenClawPersona`) | Persona text for the OpenClaw route (falls back to `Personality`) |
| `OpenClawSystemPrompt`, `OpenClawPrimer` | Behaviour rules and first in-character line on the OpenClaw route |
| `SileroSpeaker` | TTS voice (`en_0` .. `en_117`) |
| `OpenaiTTSBackend`, `OpenaiTTSVoiceModel`, `recognizer` | Other voice settings |
| `DiscordToken` | Each persona needs its own Discord application and token |

No prompt, persona or model choice loosens content safety (`utils/content_safety.py`); it is
always on for every persona.

## Run Lauren next to Jennifer

`docker-compose-jennifer.yml` is name-specific (project `jennifer`, container `jennifer`, `./config`,
`./data`, `./logs`). A second persona needs its own container name and its own config, data and
log directories; `docker-compose-lauren.yml` provides exactly that with the same image:

```bash
mkdir -p config-lauren data-lauren logs-lauren
cp config.lauren.json.template config-lauren/config.json
# edit config-lauren/config.json: DiscordToken, Personality, channels, backends
docker-compose -f docker-compose-lauren.yml up -d
docker logs -f lauren
```

`config-lauren/config.json` is covered by `.gitignore` (`**/*config.json*`). Never commit it.

Both bots can share the same LLM / Stable Diffusion / OpenClaw backends. Because the OpenClaw
prefix comes from `Name`, their agents and sessions do not collide.

For any other persona, copy `docker-compose-lauren.yml` and replace `lauren` throughout, or run
without Docker:

```bash
CONFIG_PATH=config-lauren/config.json python app.py
```

(Outside Docker the queue databases still live in `/app/data`, so use one container or one
host per persona.)

## Coming from the old `lauren` repository

The old `config/config.json` works almost unchanged. Differences:

| Old `lauren` key | Here |
|---|---|
| `SDModel` (used by `lauren20.py` / `lauren_improved.py`) | `SDmodel` |
| `UseComfy: true` | `SDBackend: "comfyui"` and `SDComfyURL` |
| `ComfyURL` | `SDComfyURL` |
| secondary endpoint reused `OpenaiModel` | set `SecondaryOpenaiModel` explicitly |
| `steps`, `additional_steps` (prompt-writing guide) | still accepted in the file but no longer read; put that guidance in `SDOpenAI` |

All other keys (`DiscordToken`, `Name`, `Personality`, `Appearance`, `AllowedChannels`,
`AllowedDMUsers`, `AllowDMResponses`, `IgnoredUsers`, `IgnoredWords`, `OnlyWhenCalled`, `bot_user`,
`History_Length`, `LogLevel`, `OpenAPIEndpoint`, `OpenAPIKey`, `OpenaiModel`,
`SecondaryOpenAPIEndpoint`, `SecondaryOpenAPIKey`, `SDURL`, `SDPositivePrompt`,
`SDNegativePrompt`, `SDSteps`, `SDHeight`, `SDWidth`, `SDSampler`, `SDScheduler`, `SDConfig`,
`SDClipSkip`, `SDOpenAI`, `SileroSpeaker`, `recognizer`) keep their names. See
`core/config.py` (`JenniferConfig._migrate_legacy`) for the full list and defaults.
