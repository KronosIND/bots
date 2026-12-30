# Text backends

For every chat reply the bot tries, in this order (`utils/utility_functions.py`,
`generate_response`):

1. **OpenClaw gateway** - used when `OpenClawGateway` and `OpenClawToken` are set.
2. **`OpenAPIEndpoint`** (+ `OpenAPIKey`, `OpenaiModel`) - any OpenAI-compatible API.
3. **`SecondaryOpenAPIEndpoint`** (+ `SecondaryOpenAPIKey`, `SecondaryOpenaiModel`).

An endpoint is skipped when it is empty or `"disabled"`, or when its key is empty. Content safety
(`utils/content_safety.py`) and the operator stop flag apply to all three.

## text-generation-webui (replaces `jennifer_backend`)

The `jennifer_backend` repository was a snapshot of
[oobabooga/text-generation-webui](https://github.com/oobabooga/text-generation-webui) and is
retired. Use upstream directly; the bot only needs its OpenAI-compatible API.

1. Install upstream text-generation-webui and start it with the API enabled and reachable from
   the bot host:

   ```bash
   ./start_linux.sh --api --listen          # API on port 5000
   # optional: --api-key <key>  --api-port <port>
   ```

   With upstream's Docker setup the API port is `HOST_API_PORT` / `CONTAINER_API_PORT` in
   `docker/.env` (default 5000); add `--api` to `CMD_FLAGS.txt`.

2. Load a model in the web UI (or with `--model <name>`).

3. Point the bot at it in `config/config.json`:

   ```json
   "OpenAPIEndpoint": "http://<host>:5000/v1",
   "OpenAPIKey": "<the --api-key value, or any non-empty string if none was set>",
   "OpenaiModel": "<model name as listed by GET /v1/models>"
   ```

   The key must be non-empty or the endpoint is skipped. To use it as the second fallback
   instead, set `SecondaryOpenAPIEndpoint`, `SecondaryOpenAPIKey` and `SecondaryOpenaiModel` the
   same way.

4. Check it from the bot host:

   ```bash
   curl http://<host>:5000/v1/models
   ```

To make text-generation-webui the *only* text backend, leave `OpenClawGateway` / `OpenClawToken`
empty. Note that the content-safety meaning check needs the OpenClaw gateway; without it the bot
refuses anything sexual and every image or video (see AGENTS.md, "Content Safety").

The few local customisations `jennifer_backend` carried (Bark speaker, Docker helper scripts,
gradio pin) are described in that repository's `OVERLAY.md`.
