"""When certificates are checked, and the TeamViewer command over SSH."""

import asyncio
import ssl
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from utils import teamviewer
from utils.ssl_config import SSLConfigManager, get_ssl_for_url


class TestSsl:
    @pytest.fixture(autouse=True)
    def no_override(self, monkeypatch):
        monkeypatch.delenv("VERIFY_SSL", raising=False)

    @pytest.mark.parametrize("url, checked", [
        ("", False),
        ("http://example.com", False),
        ("https://example.com", True),
        ("https://localhost:8443", False),
        ("https://192.168.0.9", False),
        ("https://box.tail1234.ts.net", False),
        ("https://172.32.0.1", True),
        ("https://", False),
    ])
    def test_which_hosts_are_checked(self, url, checked):
        assert SSLConfigManager.should_verify_ssl(url) is checked
        assert isinstance(get_ssl_for_url(url), ssl.SSLContext if checked else bool)

    @pytest.mark.parametrize("value, checked", [("always", True), ("NEVER", False)])
    def test_override(self, monkeypatch, value, checked):
        monkeypatch.setenv("VERIFY_SSL", value)
        for url in ("https://example.com", "https://localhost"):
            assert SSLConfigManager.should_verify_ssl(url) is checked


class TestSsh:
    @pytest.fixture
    def ssh(self, monkeypatch):
        connection = MagicMock(before=b"started")
        pexpect = SimpleNamespace(spawn=MagicMock(return_value=connection), EOF="EOF", TIMEOUT="TIMEOUT")
        monkeypatch.setitem(sys.modules, "pexpect", pexpect)
        connection.spawn = pexpect.spawn
        return connection

    @pytest.mark.parametrize("answers, result", [
        ([1, 0], (True, "TeamViewer activated successfully!")),
        ([1, 1], (True, "TeamViewer activated successfully!")),
        ([1, 2], (False, "Command timed out.")),
        ([0], (False, "SSH key requires passphrase. Please use an unencrypted key.")),
        ([2], (False, "SSH key not accepted. Check key permissions and authorized_keys.")),
        ([3], (False, "SSH connection closed unexpectedly.")),
        ([4], (False, "SSH connection timed out.")),
        (RuntimeError("no ssh"), (False, "Failed to execute SSH command.")),
    ])
    def test_connection(self, ssh, answers, result):
        ssh.expect.side_effect = answers
        assert teamviewer._ssh_connect_sync("host", "user", "/key") == result
        assert ssh.spawn.call_args.args[1][-1] == "user@host"
        assert ssh.sendline.called == (answers in ([1, 0], [1, 1], [1, 2]))


class TestTeamviewerCommand:
    @pytest.fixture
    def message(self, monkeypatch, temp_dir):
        key = temp_dir / "key"
        key.write_text("k")
        monkeypatch.setenv("TEAMVIEWER_SSH_HOST", "host")
        monkeypatch.setenv("TEAMVIEWER_SSH_USER", "user")
        monkeypatch.setenv("TEAMVIEWER_SSH_KEY_PATH", str(key))
        return MagicMock(channel=MagicMock(send=AsyncMock()))

    @pytest.mark.parametrize("result, text", [((True, "done"), "✅ done"), ((False, "no"), "❌ no")])
    async def test_result_is_reported(self, message, monkeypatch, result, text):
        connect = MagicMock(return_value=result)
        monkeypatch.setattr(teamviewer, "_ssh_connect_sync", connect)
        assert await teamviewer.teamviewer(None, message) is result[0]
        message.channel.send.assert_awaited_once_with(text)
        assert connect.call_args.args[:2] == ("host", "user")

    @pytest.mark.parametrize("error, text", [(asyncio.TimeoutError(), "timed out"), (OSError(), "unexpected")])
    async def test_errors_are_reported(self, message, monkeypatch, error, text):
        monkeypatch.setattr(teamviewer, "_ssh_connect_sync", MagicMock(side_effect=error))
        assert await teamviewer.teamviewer(None, message) is False
        assert text in message.channel.send.await_args.args[0]

    @pytest.mark.parametrize("name, value, text", [
        ("TEAMVIEWER_SSH_HOST", "", "not configured"),
        ("TEAMVIEWER_SSH_KEY_PATH", "/no/such/key", "key not found"),
    ])
    async def test_missing_settings(self, message, monkeypatch, name, value, text):
        monkeypatch.setenv(name, value)
        assert await teamviewer.teamviewer(None, message) is False
        assert text in message.channel.send.await_args.args[0]
