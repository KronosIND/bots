"""First-run pairing with the OpenClaw gateway."""

import json

import aiohttp
import pytest

from tests.fixtures.web_mocks import WebSocket, skip_sleeps
from utils import device_registration as reg
from utils.openclaw import OpenClawClient

CHALLENGE = {"type": "event", "event": "connect.challenge", "payload": {"nonce": "n1"}}


def gateway(connect=None, rotate=None, greeting=(CHALLENGE,)):
    def answer(frame):
        body = connect if frame["method"] == "connect" else rotate
        if body is None:
            return [aiohttp.WSMsgType.CLOSED]
        return [{"type": "event", "event": "tick"}, {"type": "res", "id": frame["id"], **body}]
    return WebSocket(answer, greeting)


PAIRED = {"connect": {"ok": True}, "rotate": {"ok": True, "result": {"token": "new-token"}}}
PENDING = {"connect": {"ok": False, "error": {"details": {"requestId": "r1"}}}}


@pytest.fixture
def config_path(temp_dir):
    path = temp_dir / "config.json"

    def write(**changes):
        path.write_text(json.dumps({
            "Name": "Bot", "OpenClawGateway": "http://gw.test", "OpenClawToken": "token",
            "OpenClawDeviceIdentityPath": str(temp_dir / "ids" / "id.json"), **changes}))
        return str(path)

    return write


def test_identity_is_readable_by_the_client():
    identity = reg.generate_device_identity()
    signed = reg._build_signed_device(identity, nonce="n", device_token="t", client_id="c", client_mode="m",
                                      role="r", scopes=["s"])
    assert signed["id"] == identity["deviceId"]
    assert signed["publicKey"] == OpenClawClient._public_key_pem_to_base64url(identity["publicKeyPem"])
    assert reg._private_key_pem_to_seed(identity["privateKeyPem"]) == (
        OpenClawClient._private_key_pem_to_seed(identity["privateKeyPem"]))
    with pytest.raises(RuntimeError, match="does not match"):
        reg._build_signed_device({**identity, "deviceId": "x"}, nonce="n", device_token="t", client_id="c",
                                 client_mode="m", role="r", scopes=[])


class TestPairing:
    async def attempt(self, web, socket=None, url="http://gw.test"):
        web.sockets = [socket] if socket else []
        return await reg._try_pair_and_rotate(url, "token", reg.generate_device_identity(), "")

    async def test_paired_device_gets_a_token(self, web):
        socket = gateway(**PAIRED)
        assert await self.attempt(web, socket, "https://gw.test/") == ("new-token", None)
        assert web.requests[0].url == "wss://gw.test" and web.requests[0].ssl is not None
        assert socket.sent[0]["params"]["auth"] == {"deviceToken": "token"}
        assert socket.sent[1]["method"] == "device.token.rotate"

    async def test_unknown_device_gets_a_request_id(self, web):
        assert await self.attempt(web, gateway(**PENDING)) == (None, "r1")

    @pytest.mark.parametrize("script", [
        {"greeting": ()},
        {"greeting": (aiohttp.WSMsgType.CLOSED,)},
        {"connect": None},
        {"connect": {"ok": True}, "rotate": {"ok": False, "error": "no"}},
        {"connect": {"ok": True}, "rotate": None},
    ])
    async def test_other_failures(self, web, script):
        assert await self.attempt(web, gateway(**script)) == (None, None)

    async def test_gateway_is_off(self, web):
        assert await self.attempt(web) == (None, None)


class TestEnsureRegistered:
    async def test_first_run_saves_identity_and_token(self, web, config_path, temp_dir):
        web.sockets = [gateway(**PAIRED)]
        path = config_path()
        await reg.ensure_device_registered(path)
        saved = json.loads(open(path).read())
        assert saved["OpenClawDeviceToken"] == "new-token" and saved["Name"] == "Bot"
        identity = json.loads((temp_dir / "ids" / "id.json").read_text())

        web.requests.clear()
        await reg.ensure_device_registered(path)
        assert web.requests == []
        assert json.loads((temp_dir / "ids" / "id.json").read_text()) == identity

    @pytest.mark.parametrize("url", ["http://gw.test", "http://localhost:1"])
    async def test_waits_for_approval(self, web, config_path, monkeypatch, url):
        naps = skip_sleeps(monkeypatch)
        web.sockets = [gateway(**PENDING), gateway(**PENDING), gateway(**PAIRED)]
        path = config_path(OpenClawGateway=url)
        await reg.ensure_device_registered(path)
        assert json.loads(open(path).read())["OpenClawDeviceToken"] == "new-token"
        assert naps == [reg.RETRY_INTERVAL_S] * 2

    async def test_starts_without_a_token_in_the_end(self, web, config_path, monkeypatch):
        monkeypatch.setattr(reg, "APPROVAL_TIMEOUT_S", 0)
        path = config_path()
        await reg.ensure_device_registered(path)
        assert "OpenClawDeviceToken" not in json.loads(open(path).read())

    async def test_skipped_without_a_gateway(self, web, config_path, temp_dir):
        await reg.ensure_device_registered(config_path(OpenClawToken=""))
        assert web.requests == [] and not (temp_dir / "ids").exists()

    async def test_default_identity_path(self, config_path, monkeypatch, temp_dir):
        seen = []

        def path(value):
            seen.append(str(value))
            return temp_dir / "default.json"

        monkeypatch.setattr(reg, "Path", path)
        (temp_dir / "default.json").write_text("{}")
        with pytest.raises(FileNotFoundError):
            await reg.ensure_device_registered(config_path(Name="My Bot", OpenClawDeviceIdentityPath=""))
        assert seen == ["/app/config/my-bot-device-identity.json"]
