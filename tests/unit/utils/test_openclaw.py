"""The OpenClaw gateway client: websocket calls, agent setup, routing and fallbacks."""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from nacl.signing import SigningKey

from core.service_health import ServiceRegistry
from tests.fixtures.web_mocks import WebSocket, skip_sleeps
from utils import openclaw
from utils.device_registration import generate_device_identity
from utils.openclaw import OpenClawClient

CONFIG = {
    "Name": "Test Bot",
    "OpenClawPersonality": "friendly",
    "OpenClawSystemPrompt": "be kind",
    "OpenClawGateway": "http://gw.test/",
    "OpenClawToken": "token",
    "OpenClawmodel": "zai/fast",
}
AGENT = "test-bot-user-1"
CHALLENGE = {"type": "event", "event": "connect.challenge", "payload": {"nonce": " n1 "}}


@pytest.fixture
def client():
    return OpenClawClient("http://gw.test/", "token", prefix="Test Bot")


@pytest.fixture
def the_client(client, monkeypatch):
    """Make the module-level helpers use ``client``."""
    monkeypatch.setattr(openclaw, "_GLOBAL_OPENCLAW_CLIENT", client)
    return client


@pytest.fixture
def identity_file(temp_dir):
    path = temp_dir / "id.json"
    path.write_text(json.dumps(generate_device_identity()))
    return path


def accept(result=None, ok=True, **extra):
    """A gateway that accepts the connection and answers the call after some noise."""
    def answer(frame):
        if frame["method"] == "connect":
            return [{"type": "event", "event": "tick"}, {"type": "res", "id": frame["id"], "ok": True}]
        return [{"type": "res", "id": "other"}, {"type": "res", "id": frame["id"], "ok": ok, **extra}]
    return answer


class TestRpc:
    async def test_call_with_a_token(self, client, web):
        socket = WebSocket(accept(payload={"x": 1}))
        web.sockets = [socket]
        assert (await client.call_rpc("config.get", {"a": 1}))["payload"] == {"x": 1}
        assert web.requests[0].url == "ws://gw.test"
        assert web.requests[0].headers == {"Authorization": "Bearer token"}
        assert socket.sent[0]["params"]["auth"] == {"token": "token"}
        assert (socket.sent[1]["method"], socket.sent[1]["params"]) == ("config.get", {"a": 1})

    async def test_call_with_a_device_signature(self, web, identity_file):
        identity = json.loads(identity_file.read_text())
        client = OpenClawClient("https://gw.test", "token", "bot", "device-token", str(identity_file))
        socket = WebSocket(accept(), [{"type": "event", "event": "tick"}, CHALLENGE])
        web.sockets = [socket]
        assert (await client.call_rpc("x", {}))["ok"] is True
        assert (web.requests[0].url, web.requests[0].headers) == ("wss://gw.test", None)
        connect = socket.sent[0]["params"]
        assert connect["auth"] == {"deviceToken": "device-token"}
        device = connect["device"]
        assert (device["id"], device["nonce"]) == (identity["deviceId"], "n1")
        signed = "|".join([
            "v3", identity["deviceId"], "gateway-client", "backend", "operator", ",".join(connect["scopes"]),
            str(device["signedAt"]), "device-token", "n1", "linux", ""])
        key = SigningKey(client._private_key_pem_to_seed(identity["privateKeyPem"])).verify_key
        key.verify(signed.encode(), client._decode_base64url(device["signature"]))
        assert hashlib.sha256(bytes(key)).hexdigest() == identity["deviceId"]

    @pytest.mark.parametrize("answer, problem", [
        (lambda f: [{"type": "res", "id": f["id"], "ok": False, "error": "nope"}], "nope"),
        (lambda f: [aiohttp.WSMsgType.CLOSED], "during handshake"),
        (lambda f: [{"type": "res", "id": f["id"], "ok": True}] if f["method"] == "connect"
            else [aiohttp.WSMsgType.ERROR], "during config.get"),
    ])
    async def test_failures_are_returned_and_counted(self, client, web, answer, problem):
        web.sockets = [WebSocket(answer)]
        result = await client.call_rpc("config.get", {})
        assert result["ok"] is False and problem in result["error"]
        assert ServiceRegistry.get("openclaw")._failure_count == 1

    @pytest.mark.parametrize("greeting, problem", [
        ([aiohttp.WSMsgType.CLOSED], "before handshake"),
        ([], "missing nonce"),
    ])
    async def test_device_login_without_a_challenge(self, web, identity_file, greeting, problem):
        client = OpenClawClient("http://gw.test", "token", "bot", "device-token", str(identity_file))
        web.sockets = [WebSocket(accept(), greeting)]
        assert problem in (await client.call_rpc("x", {}))["error"]

    def test_identity_problems(self, client, identity_file, monkeypatch):
        monkeypatch.delenv("OPENCLAW_DEVICE_IDENTITY_PATH", raising=False)
        with pytest.raises(RuntimeError, match="not configured"):
            client._load_device_identity()

        monkeypatch.setenv("OPENCLAW_DEVICE_IDENTITY_PATH", str(identity_file))
        identity = client._load_device_identity()
        identity_file.write_text(json.dumps({**identity, "deviceId": "someone else"}))
        with pytest.raises(RuntimeError, match="does not match"):
            client._build_signed_device(nonce="n", client_id="c", client_mode="m", role="r", scopes=[],
                                        platform="linux")
        identity_file.write_text(json.dumps({"deviceId": "x"}))
        with pytest.raises(RuntimeError, match="publicKeyPem, privateKeyPem"):
            client._load_device_identity()


class TestRestart:
    async def test_waits_until_healthy(self, client, web, monkeypatch):
        naps = skip_sleeps(monkeypatch)
        web.on("GET", "/health", error=aiohttp.ClientError("down")).on("GET", "/health", status=503)
        web.on("GET", "/health")
        assert await client.wait_for_restart() is True
        assert naps == [3, 5, 5]

    async def test_gives_up(self, client, monkeypatch):
        skip_sleeps(monkeypatch)
        assert await client.wait_for_restart(timeout=0) is False


class Gateway:
    """Stands in for call_rpc with a config that can be read and patched."""

    def __init__(self, agents=(), base_url=None):
        self.calls = []
        self.fail = {}
        self.config = {"agents": {"list": list(agents)},
                       "models": {"providers": {"localai": {"baseUrl": base_url}}}}

    async def __call__(self, method, params):
        self.calls.append((method, params))
        if method in self.fail:
            if isinstance(self.fail[method], Exception):
                raise self.fail[method]
            return {"ok": False, "error": self.fail[method]}
        if method == "config.get":
            return {"ok": True, "payload": {"config": self.config, "hash": "h1"}}
        return {"ok": True}

    def methods(self):
        return [method for method, _ in self.calls]

    def patch(self):
        return json.loads(dict(self.calls)["config.patch"]["raw"])


class TestAgentSetup:
    @pytest.fixture
    def gateway(self, client):
        client.call_rpc = Gateway([{"id": "someone"}, "plain-id"])
        return client.call_rpc

    async def test_new_user_gets_an_agent(self, client, gateway):
        config = {**CONFIG, "OpenClawModelEndpoint": "http://local.test"}
        assert await client.ensure_agent_exists(1, "Sam", config) == AGENT
        assert gateway.methods() == [
            "config.get", "agents.create", "config.get", "agents.files.set", "agents.files.set", "config.patch"]
        patch = gateway.patch()
        assert [a if isinstance(a, str) else a["id"] for a in patch["agents"]["list"]] == [
            "someone", "plain-id", AGENT]
        assert patch["models"]["providers"]["localai"]["baseUrl"] == "http://local.test"
        identity = gateway.calls[3][1]["content"]
        assert "friendly" in identity and "be kind" in identity and "Sam" in identity

        gateway.calls.clear()
        assert await client.ensure_agent_exists(1, "Sam", config) == AGENT
        assert gateway.calls == []

    async def test_ready_agent_is_left_alone(self, client, gateway):
        gateway.config["agents"]["list"].append({"id": AGENT, "model": {"primary": "zai/fast"}})
        assert await client.ensure_agent_exists(1, "Sam", CONFIG) == AGENT
        assert gateway.methods() == ["config.get"]

    async def test_changed_model_is_patched(self, client, gateway):
        gateway.config["agents"]["list"].append({"id": AGENT, "model": {"primary": "old"}})
        config = {**CONFIG, "_routing": {"fallback_chain": ["zai/other"]}}
        await client.ensure_agent_exists(1, "Sam", config)
        assert "agents.create" not in gateway.methods()
        assert gateway.patch()["agents"]["list"][-1]["model"] == {
            "primary": "zai/fast", "fallbacks": ["zai/other"]}

    @pytest.mark.parametrize("error", ["Already exists", "disk full"])
    async def test_create_errors_do_not_stop_the_patch(self, client, gateway, error):
        gateway.fail["agents.create"] = error
        assert await client.ensure_agent_exists(1, "Sam", CONFIG) == AGENT
        assert gateway.methods()[-1] == "config.patch"

    async def test_failed_patch_is_tried_again_next_time(self, client, gateway):
        gateway.fail["config.patch"] = "conflict"
        assert await client.ensure_agent_exists(1, "Sam", CONFIG) == AGENT
        assert client._verified_agents == {}

    @pytest.mark.parametrize("method", ["config.get", "agents.create"])
    @pytest.mark.parametrize("error", ["no", RuntimeError("no")])
    async def test_shared_agent_when_setup_breaks(self, client, gateway, method, error):
        gateway.fail[method] = error
        expected = AGENT if (method, error) == ("agents.create", "no") else "chat"
        assert await client.ensure_agent_exists(1, "Sam", CONFIG) == expected

    async def test_shared_agent_while_the_gateway_is_down(self, client, gateway):
        for _ in range(3):
            ServiceRegistry.get("openclaw").mark_failure("x")
        assert await client.ensure_agent_exists(1, "Sam", CONFIG) == "chat"
        assert gateway.calls == []


class TestAgentHelpers:
    @pytest.fixture
    def gateway(self, the_client):
        the_client.call_rpc = Gateway()
        return the_client.call_rpc

    async def test_delete(self, the_client, gateway):
        the_client._verified_agents[AGENT] = "x"
        assert await openclaw.delete_openclaw_agent(CONFIG, 1, "Sam") is True
        assert the_client._verified_agents == {}
        assert gateway.calls[0] == ("sessions.patch", {"key": "test-bot:user:1", "model": None})
        assert gateway.calls[1] == ("agents.delete", {"agentId": AGENT})

    async def test_delete_failure(self, the_client, gateway):
        gateway.fail = {"sessions.patch": "x", "agents.delete": "x"}
        assert await openclaw.delete_openclaw_agent(CONFIG, 1, "Sam") is False
        gateway.fail = {"agents.delete": RuntimeError("x")}
        assert await openclaw.delete_openclaw_agent(CONFIG, 1, "Sam") is False
        the_client.delete_user_agent = AsyncMock(side_effect=RuntimeError("x"))
        with pytest.raises(RuntimeError):
            await openclaw.delete_openclaw_agent(CONFIG, 1, "Sam")

    async def test_session_helpers(self, the_client, gateway):
        the_client._verified_agents[AGENT] = "x"
        assert await openclaw.reset_openclaw_messages(CONFIG, 1) is True
        assert await openclaw.start_openclaw_new_session(CONFIG, 1) is True
        assert await openclaw.change_openclaw_model(CONFIG, 1, "zai/other") is True
        key = "test-bot:user:1"
        assert gateway.calls == [("sessions.reset", {"key": key, "reason": "new"})] * 2 + [
            ("sessions.patch", {"key": key, "model": "zai/other"})]
        assert the_client._verified_agents == {}

    async def test_without_credentials(self):
        assert openclaw.get_client({}) is None
        assert await openclaw.reset_openclaw_messages({}, 1) is False
        assert await openclaw.start_openclaw_new_session({}, 1) is False
        assert await openclaw.change_openclaw_model({}, 1, "m") is False
        assert await openclaw.delete_openclaw_agent({}, 1, "Sam") is False
        assert "credentials missing" in await openclaw.generate_openclaw_response({}, 1, "Sam", [])

    def test_client_is_reused_until_the_gateway_changes(self, the_client):
        assert openclaw.get_client(CONFIG) is the_client
        other = openclaw.get_client({**CONFIG, "OpenClawGateway": "http://other.test"})
        assert other is not the_client and other.url == "http://other.test"


class TestSending:
    @pytest.fixture(autouse=True)
    def ready_agent(self, client):
        client.ensure_agent_exists = AsyncMock(return_value=AGENT)

    def reply(self, text):
        return {"choices": [{"message": {"content": text}}]}

    async def test_payload(self, client, web):
        web.on("POST", "/v1/chat/completions", self.reply("hi Sam"))
        messages = [{"role": "system", "content": "old"}, {"role": "user", "content": "hello"},
                    {"role": "assistant", "content": "hey"}, {"role": "user", "content": "how are you"}]
        assert await client.send_message(1, "Sam", messages, CONFIG) == "hi Sam"
        payload = web.requests[0].json
        assert (payload["agent"], payload["user"]) == (AGENT, "test-bot:user:1")
        roles = [m["role"] for m in payload["messages"]]
        assert roles == ["system", "assistant", "user", "assistant", "assistant", "user"]
        assert "friendly" in payload["messages"][0]["content"] and "be kind" in payload["messages"][0]["content"]
        assert "old" not in str(payload["messages"])

    async def test_fallback_models_are_tried_in_order(self, client, web, monkeypatch):
        decision = SimpleNamespace(model="a", reason="r", tier=SimpleNamespace(value="t"), fallback_model="b",
                                   fallback_chain=["b", "c"], score=1, tokens=2)
        monkeypatch.setattr(openclaw, "route_message", lambda **kwargs: decision)
        web.on("POST", "/v1", status=503).on("POST", "/v1", status=500).on("POST", "/v1", self.reply("ok"))
        assert await client.send_message(1, "Sam", [{"role": "user", "content": "x"}], dict(CONFIG)) == "ok"
        assert [r.json["model"] for r in web.requests] == ["a", "b", "c"]

    async def test_single_fallback_model(self, client, web, monkeypatch):
        decision = MagicMock(model="a", fallback_model="b", fallback_chain=None)
        monkeypatch.setattr(openclaw, "route_message", lambda **kwargs: decision)
        web.on("POST", "/v1", status=502)
        reply = await client.send_message(1, "Sam", [{"role": "user", "content": "x"}], dict(CONFIG))
        assert "error: 502" in reply
        assert [r.json["model"] for r in web.requests] == ["a", "b"]

    async def test_client_errors_are_not_retried(self, client, web):
        web.on("POST", "/v1", status=401)
        assert "401" in await client.send_message(1, "Sam", [{"role": "user", "content": "x"}], CONFIG)
        assert len(web.requests) == 1

    async def test_connection_problem_is_reported(self, client, web):
        assert "failed" in (await client.send_message(1, "Sam", [{"role": "user", "content": "x"}], CONFIG)).lower()

    async def test_session_problem_is_reported(self, client, monkeypatch):
        monkeypatch.setattr(aiohttp, "ClientSession", MagicMock(side_effect=RuntimeError("no sockets")))
        assert "no sockets" in await client.send_message(1, "Sam", [{"role": "user", "content": "x"}], CONFIG)

    async def test_routing_needs_a_user_message(self, client, monkeypatch):
        for messages in ([], [{"role": "assistant", "content": "x"}]):
            assert await client.route_and_update_config(1, "Sam", CONFIG, messages) is CONFIG
        monkeypatch.setattr(openclaw, "route_message", MagicMock(side_effect=RuntimeError("x")))
        assert await client.route_and_update_config(1, "Sam", CONFIG, [{"role": "user", "content": "x"}]) is CONFIG

    def test_no_reminder_without_a_user_message(self, client):
        assert len(client.inject_system_prompt([], "Sam", CONFIG)) == 2

    async def test_entry_point(self, the_client):
        the_client.send_message = AsyncMock(return_value="hi")
        assert await openclaw.generate_openclaw_response(CONFIG, 1, "Sam", []) == "hi"
        the_client.send_message.side_effect = RuntimeError("x")
        with pytest.raises(RuntimeError):
            await openclaw.generate_openclaw_response(CONFIG, 1, "Sam", [])
        assert ServiceRegistry.get("openclaw")._failure_count == 1


async def test_routed_model_does_not_leak_into_the_shared_config(client, minimal_config_dict):
    """Routing one message must not change the model everybody else gets."""
    from core.config import JenniferConfig

    config = JenniferConfig._migrate_legacy(minimal_config_dict)
    routed = await client.route_and_update_config(1, "Sam", config, [{"role": "user", "content": "@kimi hi"}])
    assert routed["OpenClawmodel"] != "test-model"
    assert config["OpenClawmodel"] == "test-model"
    assert config.get("_routing") is None
