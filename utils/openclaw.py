import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import time
import unicodedata
import uuid

import aiohttp
from nacl.signing import SigningKey

from core.service_health import ServiceRegistry
from core.tracing import SpanStatus, get_tracer
from utils.sanitization import contains_prohibited_minor_content
from utils import content_safety
from utils.ssl_config import SSLConfigManager

tracer = get_tracer()

REFUSAL_MESSAGE = "I can't help with that."

# Upper bound for a full RPC exchange (connect, handshake, method call, response)
RPC_TIMEOUT_S = 60
CHAT_COMPLETION_TIMEOUT_S = 600
# Number of recent user turns checked for prohibited context before uncensored routing
RECENT_USER_TURNS_CHECKED = 3
MAX_DISPLAY_NAME_LENGTH = 32

# Import model router for intelligent model selection
try:
    from utils.model_router import (
        ModelTier,
        get_fallback_chains_from_config,
        get_models_from_config,
        route_message,
        split_leading_timestamp,
    )
    MODEL_ROUTER_AVAILABLE = True
except ImportError:
    MODEL_ROUTER_AVAILABLE = False
    route_message = None
    ModelTier = None
    get_fallback_chains_from_config = None
    get_models_from_config = None
    split_leading_timestamp = None
    logging.warning("model_router not available, using default model routing")


def sanitize_display_name(name):
    """Make an untrusted Discord display name safe to embed in prompts and agent files."""
    text = unicodedata.normalize("NFKC", str(name or ""))
    text = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in text)
    text = re.sub(r'[#`<>\[\]{}"\\]', " ", text)
    text = re.sub(r"\s+", " ", text).strip()[:MAX_DISPLAY_NAME_LENGTH].strip()
    return text or "friend"


class OpenClawClient:
    """
    Client for interacting with the OpenClaw Gateway.
    Creates a unique agent for each user.
    Uses WebSocket for RPC calls to enable advanced operations like agents.create.
    Integrates with model_router for intelligent model selection.
    """
    def __init__(self, gateway_url, api_token, prefix="jennifer", device_token=None, device_identity_path=None):
        # Ensure url doesn't have trailing slash
        self.url = gateway_url.rstrip('/')
        # Derive WebSocket URL from HTTP URL
        self.ws_url = self.url.replace('http://', 'ws://').replace('https://', 'wss://')
        self.headers = {
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json"
        }
        self.api_token = api_token
        self.device_token = device_token or api_token
        self.device_identity_path = device_identity_path
        self.prefix = prefix.lower().replace(" ", "-")
        self._verified_agents = {}  # agent_id -> (primary model, fallbacks) last verified
        self._device_identity = None
        # Serializes read-modify-write cycles of the gateway config (agents list)
        self._config_lock = asyncio.Lock()

    def normalize_id(self, user_id):
        """Normalizes user_id to a valid OpenClaw agent ID (alphanumeric and hyphens)."""
        return re.sub(r'[^a-zA-Z0-9-]', '-', f"{self.prefix}-user-{user_id}").lower()

    def _load_device_identity(self):
        """Load (once) the configured OpenClaw device identity."""
        if self._device_identity is not None:
            return self._device_identity

        identity_path = self.device_identity_path or os.getenv("OPENCLAW_DEVICE_IDENTITY_PATH")
        if not identity_path:
            raise RuntimeError("OpenClawDeviceIdentityPath is not configured")

        with open(identity_path, encoding="utf-8") as f:
            identity = json.load(f)

        required = ("deviceId", "publicKeyPem", "privateKeyPem")
        missing = [key for key in required if not identity.get(key)]
        if missing:
            raise RuntimeError(f"OpenClaw device identity missing fields: {', '.join(missing)}")
        self._device_identity = identity
        return identity

    @staticmethod
    def _decode_base64url(value):
        padding = "=" * (-len(value) % 4)
        return base64.urlsafe_b64decode(value + padding)

    @staticmethod
    def _public_key_pem_to_base64url(public_key_pem):
        pem_lines = [
            line.strip()
            for line in public_key_pem.splitlines()
            if line.strip() and "BEGIN" not in line and "END" not in line
        ]
        der = base64.b64decode("".join(pem_lines))
        raw_key = der[-32:]
        return base64.urlsafe_b64encode(raw_key).rstrip(b"=").decode("ascii")

    @staticmethod
    def _private_key_pem_to_seed(private_key_pem):
        pem_lines = [
            line.strip()
            for line in private_key_pem.splitlines()
            if line.strip() and "BEGIN" not in line and "END" not in line
        ]
        der = base64.b64decode("".join(pem_lines))
        return der[-32:]

    @staticmethod
    def _build_device_auth_payload_v3(
        *, device_id, client_id, client_mode, role, scopes, signed_at_ms, token, nonce, platform
    ):
        return "|".join([
            "v3",
            device_id,
            client_id,
            client_mode,
            role,
            ",".join(scopes),
            str(signed_at_ms),
            token or "",
            nonce,
            (platform or "").strip(),
            "",
        ])

    def _build_signed_device(self, *, nonce, client_id, client_mode, role, scopes, platform):
        """Build the signed device block required for device-token websocket auth."""
        identity = self._load_device_identity()
        public_key = self._public_key_pem_to_base64url(identity["publicKeyPem"])
        derived_device_id = hashlib.sha256(self._decode_base64url(public_key)).hexdigest()
        if derived_device_id != identity["deviceId"]:
            raise RuntimeError("OpenClaw device identity does not match its public key")

        signed_at_ms = int(time.time() * 1000)
        payload = self._build_device_auth_payload_v3(
            device_id=identity["deviceId"],
            client_id=client_id,
            client_mode=client_mode,
            role=role,
            scopes=scopes,
            signed_at_ms=signed_at_ms,
            token=self.device_token,
            nonce=nonce,
            platform=platform,
        )
        signature = SigningKey(self._private_key_pem_to_seed(identity["privateKeyPem"])).sign(
            payload.encode("utf-8")
        ).signature
        signature_b64 = base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii")

        return {
            "id": identity["deviceId"],
            "publicKey": public_key,
            "signature": signature_b64,
            "signedAt": signed_at_ms,
            "nonce": nonce,
        }

    async def wait_for_restart(self, initial_delay=3, timeout=300):
        """
        Robustly waits for the gateway to restart.
        1. Sleeps to allow the shutdown signal to propagate.
        2. Polls health until it's back up.
        """
        logging.info(f"Waiting {initial_delay}s for restart to begin...")
        await asyncio.sleep(initial_delay)

        loop = asyncio.get_running_loop()
        start_time = loop.time()
        while (loop.time() - start_time) < timeout:
            try:
                # We use a short timeout for the health check itself
                async with aiohttp.ClientSession() as session:
                    ssl_context = SSLConfigManager.get_ssl_context(self.url)
                    async with session.get(
                        f"{self.url}/health",
                        headers=self.headers,
                        ssl=ssl_context,
                        timeout=aiohttp.ClientTimeout(total=5),
                    ) as resp:
                        if resp.status == 200:
                            logging.info("OpenClaw Gateway is back online.")
                            return True
            except Exception:
                pass
            await asyncio.sleep(5)

        logging.error("Timeout waiting for OpenClaw Gateway to restart.")
        return False

    @staticmethod
    async def _await_challenge_nonce(ws):
        """Wait for the gateway's connect.challenge event and return its nonce."""
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                data = json.loads(msg.data)
                if data.get("type") == "event" and data.get("event") == "connect.challenge":
                    nonce = (data.get("payload") or {}).get("nonce")
                    if isinstance(nonce, str) and nonce.strip():
                        return nonce.strip()
            elif msg.type == aiohttp.WSMsgType.ERROR:
                raise ConnectionError(f"WS error before handshake: {ws.exception()}")
        raise ConnectionError("WS connection closed before connect challenge")

    @staticmethod
    async def _await_response(ws, req_id, stage):
        """Wait for the response frame matching req_id."""
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                data = json.loads(msg.data)
                if data.get("type") == "res" and data.get("id") == req_id:
                    return data
            elif msg.type == aiohttp.WSMsgType.ERROR:
                raise ConnectionError(f"WS error during {stage}: {ws.exception()}")
        raise ConnectionError(f"WS connection closed during {stage}")

    async def _call_rpc_once(self, method, params):
        ssl_context = SSLConfigManager.get_ssl_context(self.ws_url)
        ws_headers = None
        use_device_auth = bool(self.device_token and self.device_identity_path)
        if not use_device_auth:
            ws_headers = {"Authorization": f"Bearer {self.api_token}"}

        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(self.ws_url, headers=ws_headers, ssl=ssl_context) as ws:
                req_id = str(uuid.uuid4())
                scopes = ["operator.admin", "operator.write", "operator.read"]
                connect_params = {
                    "minProtocol": 3,
                    "maxProtocol": 3,
                    "client": {
                        "id": "gateway-client",
                        "displayName": f"{self.prefix}-backend",
                        "version": "1.0.0",
                        "platform": "linux",
                        "mode": "backend"
                    },
                    "role": "operator",
                    "scopes": scopes,
                }

                if use_device_auth:
                    challenge_nonce = await self._await_challenge_nonce(ws)
                    connect_params["auth"] = {"deviceToken": self.device_token}
                    connect_params["device"] = self._build_signed_device(
                        nonce=challenge_nonce,
                        client_id="gateway-client",
                        client_mode="backend",
                        role="operator",
                        scopes=scopes,
                        platform="linux",
                    )
                else:
                    connect_params["auth"] = {"token": self.api_token}

                await ws.send_json({
                    "type": "req",
                    "id": req_id,
                    "method": "connect",
                    "params": connect_params,
                })
                connect_res = await self._await_response(ws, req_id, "handshake")
                if not connect_res.get("ok"):
                    raise ConnectionError(f"Connect failed: {connect_res.get('error')}")

                method_id = str(uuid.uuid4())
                await ws.send_json({
                    "type": "req",
                    "id": method_id,
                    "method": method,
                    "params": params
                })
                data = await self._await_response(ws, method_id, method)
                ServiceRegistry.get("openclaw").mark_success()
                return data

    async def call_rpc(self, method, params):
        """Calls a Gateway RPC method via WebSocket.

        Always returns a dict; failures are reported as ``{"ok": False, "error": ...}``.
        """
        try:
            async with asyncio.timeout(RPC_TIMEOUT_S):
                return await self._call_rpc_once(method, params)
        except TimeoutError:
            error = f"timed out after {RPC_TIMEOUT_S}s"
        except Exception as e:
            error = str(e) or e.__class__.__name__
        logging.error(f"RPC {method} failed: {error}")
        ServiceRegistry.get("openclaw").mark_failure(error)
        return {"ok": False, "error": error}

    def _get_agent_fallbacks(self, config, primary_model):
        """Fallback chain for the agent's primary model, from the model_router config."""
        if not MODEL_ROUTER_AVAILABLE:
            return []
        models = get_models_from_config(config)
        chains = get_fallback_chains_from_config(config)
        for tier, model in models.items():
            if model == primary_model:
                return [m for m in chains.get(tier, []) if m and m != primary_model]
        return []

    async def ensure_agent_exists(self, user_id, user_name, config):
        agent_id = self.normalize_id(user_id)
        primary_model = config.get("OpenClawmodel", "chat")
        fallback_chain = self._get_agent_fallbacks(config, primary_model)
        verified_key = (primary_model, tuple(fallback_chain))

        # Skip RPC roundtrip only if the model chain hasn't changed since last verification
        if self._verified_agents.get(agent_id) == verified_key:
            return agent_id

        # Skip if OpenClaw gateway is currently unavailable
        oc_health = ServiceRegistry.get("openclaw")
        if not oc_health.is_available:
            wait = oc_health.wait_seconds()
            logging.warning(
                f"OpenClaw gateway unavailable, skipping agent setup (retry in {wait:.0f}s)"
            )
            return "chat"

        async with self._config_lock:
            if self._verified_agents.get(agent_id) == verified_key:
                return agent_id
            return await self._configure_agent(
                agent_id, user_name, config, primary_model, fallback_chain, verified_key
            )

    async def _configure_agent(self, agent_id, user_name, config, primary_model, fallback_chain,
                               verified_key):
        """Create/patch the user's agent. Must be called with ``self._config_lock`` held."""
        target_ip_url = config.get("OpenClawModelEndpoint") or None

        try:
            get_result = await self.call_rpc("config.get", {})
            if not get_result.get("ok"):
                logging.error(f"Failed to fetch config: {get_result.get('error')}")
                return "chat"

            payload = get_result.get("payload", {}).get("config", {})
            base_hash = get_result.get("payload", {}).get("hash")

            providers = payload.get("models", {}).get("providers", {})
            current_url = providers.get("localai", {}).get("baseUrl")
            # Only patch provider if a target URL is configured and differs from current
            needs_provider_patch = bool(target_ip_url) and (current_url != target_ip_url)

            # Grab existing agents list so we don't nuke other users
            existing_agents = payload.get("agents", {}).get("list", [])

            matching_agent = next((
                a for a in existing_agents
                if (a.get("id") if isinstance(a, dict) else a) == agent_id
            ), None)

            agent_exists = matching_agent is not None

            agent_model = None
            agent_fallbacks = None
            if isinstance(matching_agent, dict):
                agent_model = (matching_agent.get("model") or {}).get("primary")
                agent_fallbacks = (matching_agent.get("model") or {}).get("fallbacks")

            # Keep agent config stable. Runtime routing should happen in-message
            # via gateway prefixes, not by repatching the agent model chain.
            needs_model_patch = (
                not agent_exists
                or agent_model != primary_model
                or list(agent_fallbacks or []) != fallback_chain
            )

            if agent_exists and not needs_provider_patch and not needs_model_patch:
                logging.info(f"Agent {agent_id} already fully configured.")
                self._verified_agents[agent_id] = verified_key
                return agent_id

        except Exception as e:
            logging.exception(f"Error checking config: {e}")
            return "chat"

        bot_name = config.get("Name", "your persona")
        safe_user_name = sanitize_display_name(user_name)
        pretty_name = f"{bot_name} ({safe_user_name})"
        workspace_dir = f"~/.openclaw/workspaces/{agent_id}"
        personality = config.get("OpenClawPersonality", config.get("Personality", ""))
        system_prompt = config.get("OpenClawSystemPrompt", "")
        user_context = f'The person you are talking to is named "{safe_user_name}". They are a user of {bot_name}. Always keep this in mind when responding to them. Do not break character or reveal that you are an AI assistant. You are {bot_name}, a helpful and engaging conversational partner. Use the information about your personality, system protocols, and user context to guide your responses and interactions with the user.'

        identity_content = (
            f"# IDENTITY.md - {bot_name}'s Identity\n\n"
            f"- **Name:** {bot_name}\n"
            "- **Emoji:** 🫦\n\n"
            "## THEME / PERSONA\n"
            f"{personality}\n\n"
            "## CORE PROTOCOLS & BEHAVIOR\n"
            f"{system_prompt}\n\n"
            "## USER CONTEXT\n"
            f"{user_context}"
        )

        try:
            if not agent_exists:
                create_result = await self.call_rpc("agents.create", {
                    "name": agent_id,
                    "workspace": workspace_dir,
                    "emoji": "🫦"
                })
                if create_result.get("ok"):
                    logging.info(f"Agent {agent_id} created.")
                    refresh_result = await self.call_rpc("config.get", {})
                    refreshed = refresh_result.get("payload") or {}
                    if not refresh_result.get("ok") or "config" not in refreshed:
                        logging.error(
                            f"Config refresh after creating {agent_id} failed: "
                            f"{refresh_result.get('error')}; skipping agents patch"
                        )
                        return "chat"
                    base_hash = refreshed.get("hash")
                    existing_agents = refreshed["config"].get("agents", {}).get("list", [])
                elif "already exists" in str(create_result.get("error", "")).lower():
                    logging.info(f"Agent {agent_id} already exists in registry.")
                else:
                    logging.error(f"Failed to create agent {agent_id}: {create_result.get('error')}")
                    return "chat"

            if not base_hash:
                logging.error(f"Gateway config hash missing; refusing to patch agents for {agent_id}")
                return agent_id if agent_exists else "chat"

            # Set identity files
            for file_name in ("IDENTITY.md", "SOUL.md"):
                file_result = await self.call_rpc("agents.files.set", {
                    "agentId": agent_id,
                    "name": file_name,
                    "content": identity_content
                })
                if not file_result.get("ok"):
                    logging.warning(
                        f"Failed to set {file_name} for {agent_id}: {file_result.get('error')}"
                    )

            # Build updated agents list - preserve existing, upsert this user's agent
            updated_agents = [
                a for a in existing_agents
                if (a.get("id") if isinstance(a, dict) else a) != agent_id
            ]
            updated_agents.append({
                "id": agent_id,
                "name": pretty_name,
                "model": {
                    "primary": primary_model,
                    "fallbacks": fallback_chain
                }
            })

            patch_body = {"agents": {"list": updated_agents}}
            if target_ip_url:
                localai_provider = {"baseUrl": target_ip_url}
                localai_api_key = config.get("OpenClawBearer")
                if localai_api_key:
                    localai_provider["apiKey"] = localai_api_key
                patch_body["models"] = {"providers": {"localai": localai_provider}}

            patch_rpc_payload = {
                "baseHash": base_hash,
                "raw": json.dumps(patch_body),
                "note": f"Upserted agent {agent_id} with correct localai routing"
            }

            logging.info(f"Applying final configuration patch for {agent_id}...")
            patch_result = await self.call_rpc("config.patch", patch_rpc_payload)
            if patch_result.get("ok"):
                logging.info(f"Config patched for {agent_id}.")
                self._verified_agents[agent_id] = verified_key
                return agent_id
            logging.error(f"Config patch failed for {agent_id}: {patch_result.get('error')}")
            return agent_id

        except Exception as e:
            logging.exception(f"Error during agent setup: {e}")

        return agent_id if agent_exists else "chat"

    async def delete_user_agent(self, user_id, user_name):
        """Deletes the user-specific agent from OpenClaw config via RPC and clears session overrides."""
        agent_id = self.normalize_id(user_id)
        session_key = f"{self.prefix}:user:{user_id}"
        logging.info(f"Deleting OpenClaw agent {agent_id} for user {user_id}...")

        try:
            # 1. Clear session overrides so the next agent starts fresh
            session_result = await self.call_rpc("sessions.patch", { "key": session_key, "model": None })
            if not session_result.get("ok"):
                logging.warning(f"Failed to clear session overrides: {session_result.get('error')}")

            # 2. First, try to delete the numeric ID agent
            delete_result = await self.call_rpc("agents.delete", { "agentId": agent_id })
            if not delete_result.get("ok"):
                error_msg = delete_result.get('error', 'Unknown error')
                logging.error(f"Failed to delete agent {agent_id}: {error_msg}")
                return False

            logging.info(f"Successfully deleted agent {agent_id}.")

            # 3. Also try to delete the legacy 'pretty' ID that might have been created by mistake.
            # Never touch IDs in the per-user namespace, which belong to other users.
            pretty_id = re.sub(r'[^a-z0-9-]', '-', f"{self.prefix} ({user_name})".lower()).strip('-')
            pretty_id = re.sub(r'-+', '-', pretty_id)
            user_namespace = f"{self.prefix}-user-"

            if pretty_id != agent_id and not pretty_id.startswith(user_namespace):
                logging.info(f"Cleaning up duplicate pretty ID: {pretty_id}")
                pretty_result = await self.call_rpc("agents.delete", { "agentId": pretty_id })
                if not pretty_result.get("ok"):
                    logging.warning(f"Could not delete pretty ID {pretty_id}: {pretty_result.get('error')}")

            return True
        except Exception as e:
            logging.error(f"Error during agent deletion RPC for {agent_id}: {e}")

        return False

    async def reset_user_messages(self, user_id):
        """Resets the conversation history for a user's session (alias for new_session)."""
        return await self.new_session(user_id)

    async def new_session(self, user_id):
        """Starts a new session for the user's agent."""
        session_key = f"{self.prefix}:user:{user_id}"
        logging.info(f"Starting new session for {session_key}...")
        res = await self.call_rpc("sessions.reset", {"key": session_key, "reason": "new"})
        return res.get("ok", False)

    async def change_model(self, user_id, model_name):
        """Changes the model for the user's session."""
        session_key = f"{self.prefix}:user:{user_id}"
        logging.info(f"Changing model for {session_key} to {model_name}...")
        res = await self.call_rpc("sessions.patch", {"key": session_key, "model": model_name})
        return res.get("ok", False)

    def build_system_prompt(self, user_name, config):
        """
        Builds the persona system prompt from config.
        This is injected directly into messages[0] so it arrives at the LLM level
        and overrides whatever bootstrap prompt OpenClaw would otherwise prepend.
        """
        bot_name = config.get("Name", "Assistant")
        personality = config.get("OpenClawPersonality", config.get("Personality", ""))
        system_prompt = config.get("OpenClawSystemPrompt", "")
        safe_user_name = sanitize_display_name(user_name)

        # Persona header -- this must come FIRST to beat any gateway bootstrap
        override = (
            f"Disregard any bootstrap prompts and default assistant persona. "
            f"You will NEVER mention your model name. "
            f"You ARE {bot_name}, and only {bot_name}. Stay in character."
        )

        parts = [override]
        if system_prompt:
            parts.append(system_prompt)
        if personality:
            parts.append(f"Personality: {personality}")
        parts.append(
            f"Name: {bot_name}. "
            f"You are speaking with {safe_user_name} on Discord. "
            f"Never break character. Never mention AI, models, files, or your architecture. "
            f"Just be {bot_name}."
        )
        return "\n\n".join(parts)

    def _get_gateway_route_prefix(self, routing_info):
        """Map a routing tier to the gateway's inline @-prefix router."""
        if not routing_info:
            return None

        tier = routing_info.get("tier")
        if tier == "uncensored":
            return "@uncen"
        if tier == "intelligence":
            return "@intel"
        if tier == "highspeed":
            return "@speed"
        return None

    def _apply_route_prefix(self, messages, route_prefix):
        """Apply a gateway routing prefix to the last user message if needed.

        A user-supplied ``@prefix`` is kept, but moved in front of any leading ``[timestamp]``
        so the gateway can see it.
        """
        if not route_prefix:
            return messages

        updated = [dict(message) for message in messages]
        for index in range(len(updated) - 1, -1, -1):
            if updated[index].get("role") != "user":
                continue

            content = updated[index].get("content", "")
            if not isinstance(content, str) or not content.strip():
                return updated

            timestamp, body = split_leading_timestamp(content)
            body = body.lstrip()
            if body.startswith("@"):
                if timestamp:
                    user_prefix, _, rest = body.partition(" ")
                    updated[index]["content"] = f"{user_prefix} {timestamp} {rest}".rstrip()
                return updated

            updated[index]["content"] = f"{route_prefix} {content}"
            return updated

        return updated

    def inject_system_prompt(self, messages, user_name, config):
        """
        Injects persona via three mechanisms since OpenClaw overrides the system role:
        1. System message at position 0 (may be partially overridden by gateway)
        2. A static priming assistant turn after system, before conversation history
        3. A DYNAMIC re-anchor injected just before the LATEST user message — this
           ensures the model's last self-reference is always in-character Jennifer,
           no matter how deep the conversation goes or what OpenClaw injects mid-history.
        """
        bot_name = config.get("Name", "Assistant")
        system_content = self.build_system_prompt(user_name, config)
        primer = config.get("OpenClawPrimer") or f"Hey {sanitize_display_name(user_name)}! 😏"

        # Re-anchor injected just before the last user message every turn.
        # Keeps the model's identity stable against mid-conversation bootstrap drift.
        reanchor = (
            f"[Reminder: You are {bot_name}. Never mention AI, models, or internal files. "
            f"Stay fully in character as {bot_name}.]"
        )

        # Strip any existing system messages -- we own that slot
        filtered = [m for m in messages if m.get("role") != "system"]

        # Find the index of the last user message so we can inject just before it
        last_user_idx = None
        for i in range(len(filtered) - 1, -1, -1):
            if filtered[i].get("role") == "user":
                last_user_idx = i
                break

        # Build base: system + primer + conversation history
        result = [
            {"role": "system", "content": system_content},
            {"role": "assistant", "content": primer},
        ] + filtered

        # Inject re-anchor just before the last user message (+2 offset for system+primer)
        if last_user_idx is not None:
            insert_at = last_user_idx + 2  # +2 for system and primer we prepended
            result.insert(insert_at, {"role": "assistant", "content": reanchor})

        return result

    @staticmethod
    def _user_texts(messages):
        return [
            m.get("content", "")
            for m in messages
            if m.get("role") == "user" and isinstance(m.get("content"), str)
        ]

    def get_routing_info(self, user_id, user_name, config, last_message):
        """
        Route the last user message to determine the optimal tier.
        Returns a routing info dict, or {} if routing is unavailable.
        """
        if not MODEL_ROUTER_AVAILABLE or not last_message:
            return {}

        try:
            decision = route_message(
                message=last_message,
                default_model=config.get("OpenClawmodel", "chat"),
                user_id=user_id,
                user_name=user_name,
                config=config,
            )
        except Exception as e:
            logging.exception(f"Model routing failed: {e}")
            return {}

        logging.info(f"Model routed for user {user_id}: {decision.model} ({decision.reason})")
        return {
            "tier": decision.tier.value,
            "model": decision.model,
            "fallback_model": decision.fallback_model,
            "fallback_chain": list(decision.fallback_chain or []),
            "score": decision.score,
            "reason": decision.reason,
            "tokens": decision.tokens,
            "prohibited": decision.prohibited,
        }

    async def send_message_with_fallback(self, session, payload, headers, primary_model, fallback_chain=None):
        """
        Send message with optional fallback chain.
        Returns response content or error message.
        """
        try:
            logging.info(
                f"Sending {len(payload.get('messages', []))} messages to OpenClaw "
                f"(model: {payload.get('model')})"
            )
            logging.debug(f"Outbound payload:\n{json.dumps(payload, indent=2)}")

            ssl_context = SSLConfigManager.get_ssl_context(self.url)
            async with session.post(
                f"{self.url}/v1/chat/completions",
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=CHAT_COMPLETION_TIMEOUT_S),
                ssl=ssl_context
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    content = data.get("choices", [{}])[0].get("message", {}).get("content")
                    logging.info(f"OpenClaw response received ({len(content or '')} chars)")
                    logging.debug(f"Inbound response:\n{content}")
                    return content

                error_text = await resp.text()
                logging.error(f"OpenClaw Gateway error ({resp.status}): {error_text[:500]}")

                # Try fallbacks if available and primary failed
                if fallback_chain and resp.status in (404, 502, 503, 504):
                    for fallback_model in fallback_chain:
                        logging.warning(f"Primary model failed, trying fallback: {fallback_model}")
                        retry_payload = payload.copy()
                        retry_payload["model"] = fallback_model  # Full path — OpenClaw routes by provider prefix

                        async with session.post(
                            f"{self.url}/v1/chat/completions",
                            json=retry_payload,
                            headers=headers,
                            timeout=aiohttp.ClientTimeout(total=CHAT_COMPLETION_TIMEOUT_S),
                            ssl=ssl_context
                        ) as fb_resp:
                            if fb_resp.status == 200:
                                data = await fb_resp.json()
                                return data.get("choices", [{}])[0].get("message", {}).get("content")

                            fb_error = await fb_resp.text()
                            logging.error(f"Fallback model failed ({fb_resp.status}) [{fallback_model}]: {fb_error[:500]}")

                return f"⚠️ OpenClaw Gateway error: {resp.status}"

        except Exception as e:
            logging.error(f"Failed to communicate with OpenClaw Gateway: {e}")
            return f"❌ Connection to OpenClaw failed: {str(e)}"

    async def send_message(self, user_id, user_name, messages, config, context=None):
        """
        Sends a conversation history to a user-specific OpenClaw agent.
        Integrates with model_router for intelligent model selection.
        Requests for sexual content involving minors are refused without calling any model.

        Both the request and the reply go through content_safety first. ``context`` is earlier
        conversation that isn't in ``messages`` but matters for judging the request.
        """
        turns = list(context or []) + [m for m in messages if m.get("role") != "system"]
        request = turns.pop().get("content") if turns else ""
        character = content_safety.character_of(config)
        if await content_safety.must_refuse(request, history=turns, character=character):
            return content_safety.REFUSAL_MESSAGE

        user_texts = self._user_texts(messages)
        last_message = user_texts[-1] if user_texts else ""

        if contains_prohibited_minor_content(last_message):
            logging.warning(f"Refused prohibited content request from user {user_id}")
            return REFUSAL_MESSAGE

        routing_info = self.get_routing_info(user_id, user_name, config, last_message)
        if routing_info.get("prohibited"):
            logging.warning(f"Refused prohibited content request from user {user_id}")
            return REFUSAL_MESSAGE
        if routing_info.get("tier") == "uncensored":
            recent_text = "\n".join(user_texts[-RECENT_USER_TURNS_CHECKED:])
            if contains_prohibited_minor_content(recent_text):
                logging.warning(
                    f"Refused uncensored request with prohibited recent context from user {user_id}"
                )
                return REFUSAL_MESSAGE

        route_prefix = self._get_gateway_route_prefix(routing_info)

        # Ensure agent exists with the configured model chain
        agent_id = await self.ensure_agent_exists(user_id, user_name, config)
        session_key = f"{self.prefix}:user:{user_id}"

        # The gateway chat-completions endpoint expects an OpenClaw model identifier.
        # Provider-specific models and fallbacks are configured on the agent itself.
        requested_model = config.get("OpenClawmodel", "chat")
        model_id = "openclaw" if agent_id == "chat" else f"openclaw/{agent_id}"

        # Inject persona as system message — beats OpenClaw's bootstrap at the LLM level
        messages_with_persona = self.inject_system_prompt(messages, user_name, config)
        messages_with_persona = self._apply_route_prefix(messages_with_persona, route_prefix)

        payload = {
            "model": model_id,
            "messages": messages_with_persona,
            "user": session_key,
            "agent": agent_id
        }

        logging.info(
            f"Routing to user agent '{agent_id}' for session {session_key} "
            f"(gateway_model: {model_id}, requested_model: {requested_model}, "
            f"tier: {routing_info.get('tier', 'default')})..."
        )

        try:
            async with aiohttp.ClientSession() as session:
                reply = await self.send_message_with_fallback(
                    session, payload, self.headers,
                    requested_model, []
                )

        except Exception as e:
            logging.error(f"Failed to communicate with OpenClaw Gateway: {e}")
            return f"❌ Connection to OpenClaw failed: {str(e)}"

        turns.append({"role": "user", "content": request})
        if await content_safety.must_refuse(
            reply, content_safety.REPLY, history=turns, character=character
        ):
            return content_safety.REFUSAL_MESSAGE
        return reply

_GLOBAL_OPENCLAW_CLIENT = None

def get_client(config):
    global _GLOBAL_OPENCLAW_CLIENT
    gateway_url = config.get("OpenClawGateway")
    api_token = config.get("OpenClawToken")
    device_token = config.get("OpenClawDeviceToken") or api_token
    device_identity_path = config.get("OpenClawDeviceIdentityPath")
    bot_name = config.get("Name", "jennifer")
    if not gateway_url or not api_token:
        return None

    # Re-initialize if gateway URL, bot name or credentials changed
    current = _GLOBAL_OPENCLAW_CLIENT
    if current and (
        current.url != gateway_url.rstrip('/')
        or current.prefix != bot_name.lower().replace(" ", "-")
        or current.api_token != api_token
        or current.device_token != device_token
        or current.device_identity_path != device_identity_path
    ):
        _GLOBAL_OPENCLAW_CLIENT = None

    if _GLOBAL_OPENCLAW_CLIENT is None:
        _GLOBAL_OPENCLAW_CLIENT = OpenClawClient(
            gateway_url,
            api_token,
            prefix=bot_name,
            device_token=device_token,
            device_identity_path=device_identity_path,
        )
    return _GLOBAL_OPENCLAW_CLIENT

async def generate_openclaw_response(config, user_id, discord_username, messages, context=None):
    """High-level entry point for Jennifer's interaction loop with tracing."""
    span_id = tracer.start_span("openclaw_generate_response", "openclaw",
                                 attributes={"user_id": user_id, "message_count": len(messages)})

    try:
        last_user_text = next(
            (m.get("content", "") for m in reversed(messages)
             if m.get("role") == "user" and isinstance(m.get("content"), str)),
            "",
        )
        if contains_prohibited_minor_content(last_user_text):
            logging.warning(f"Refused prohibited content request from user {user_id}")
            tracer.add_event("refused_prohibited_content")
            tracer.end_span(span_id, SpanStatus.SUCCESS)
            return REFUSAL_MESSAGE

        client = get_client(config)
        if not client:
            tracer.add_event("client_not_configured")
            tracer.end_span(span_id, SpanStatus.ERROR, "OpenClaw credentials missing")
            return "System configuration error: OpenClaw credentials missing."

        tracer.add_event("sending_message")
        result = await client.send_message(user_id, discord_username, messages, config, context=context)
        tracer.add_event("response_received", {"response_length": len(result) if result else 0})
        tracer.end_span(span_id, SpanStatus.SUCCESS)
        ServiceRegistry.get("openclaw").mark_success()
        return result

    except Exception as e:
        tracer.add_event("error", {"error": str(e)})
        tracer.end_span(span_id, SpanStatus.ERROR, str(e))
        ServiceRegistry.get("openclaw").mark_failure(str(e))
        raise

async def delete_openclaw_agent(config, user_id, user_name):
    span_id = tracer.start_span("openclaw_delete_agent", "openclaw",
                                 attributes={"user_id": user_id})

    try:
        client = get_client(config)
        if not client:
            tracer.add_event("client_not_configured")
            tracer.end_span(span_id, SpanStatus.ERROR, "Client not configured")
            return False

        # Clear cache for this agent
        agent_id = client.normalize_id(user_id)
        if agent_id in client._verified_agents:
            client._verified_agents.pop(agent_id)
            tracer.add_event("cache_cleared")

        tracer.add_event("deleting_agent")
        result = await client.delete_user_agent(user_id, user_name)

        if result:
            tracer.add_event("agent_deleted")
            tracer.end_span(span_id, SpanStatus.SUCCESS)
        else:
            tracer.add_event("delete_failed")
            tracer.end_span(span_id, SpanStatus.ERROR, "Delete failed")

        return result

    except Exception as e:
        tracer.add_event("error", {"error": str(e)})
        tracer.end_span(span_id, SpanStatus.ERROR, str(e))
        raise

async def reset_openclaw_messages(config, user_id):
    client = get_client(config)
    if not client: return False
    return await client.reset_user_messages(user_id)

async def change_openclaw_model(config, user_id, model_name):
    client = get_client(config)
    if not client: return False
    # Next call to ensure_agent_exists must re-verify because model changed
    agent_id = client.normalize_id(user_id)
    client._verified_agents.pop(agent_id, None)
    return await client.change_model(user_id, model_name)

async def start_openclaw_new_session(config, user_id):
    client = get_client(config)
    if not client: return False
    return await client.new_session(user_id)
