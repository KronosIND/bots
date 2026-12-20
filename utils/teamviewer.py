"""
TeamViewer remote access functionality.
Uses SSH key-based authentication (no hardcoded passwords).
"""

import asyncio
import logging
import os

logger = logging.getLogger(__name__)


async def _ssh_connect(
    ssh_host: str, ssh_user: str, ssh_key_path: str, timeout: float = 90.0
) -> tuple[bool, str]:
    """Execute the TeamViewer script on the remote host via non-interactive SSH.

    Returns:
        (success, message) tuple
    """
    # List form avoids argument-splitting issues if env vars contain spaces
    ssh_args = [
        "-i", ssh_key_path,
        "-o", "StrictHostKeyChecking=accept-new",  # Trust on first connect, verify thereafter
        "-o", "ConnectTimeout=10",
        "-o", "BatchMode=yes",
        f"{ssh_user}@{ssh_host}",
        "sudo", "/usr/local/bin/teamviewer.sh",
    ]

    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "ssh",
            *ssh_args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(), timeout=timeout
        )
    except asyncio.TimeoutError:
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
        logger.error("TeamViewer SSH command timed out after %.0fs", timeout)
        return False, "SSH command timed out."
    except FileNotFoundError:
        logger.error("ssh binary not found")
        return False, "SSH client is not installed."
    except Exception:
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
        logger.exception("SSH execution error in TeamViewer")
        return False, "Failed to execute SSH command."

    stdout = stdout_bytes.decode("utf-8", errors="ignore").strip()
    stderr = stderr_bytes.decode("utf-8", errors="ignore").strip()

    if proc.returncode == 0:
        if stdout:
            logger.info("Command output: %s", stdout[:500])
        return True, "TeamViewer activated successfully!"

    stderr_lower = stderr.lower()
    if "passphrase" in stderr_lower:
        return False, "SSH key requires passphrase. Please use an unencrypted key."
    if "permission denied" in stderr_lower:
        return False, "SSH key not accepted. Check key permissions and authorized_keys."

    logger.error(
        "TeamViewer SSH failed (exit %s): %s",
        proc.returncode,
        (stderr or stdout)[:500],
    )
    return False, f"TeamViewer command failed (exit code {proc.returncode})."


async def teamviewer(config, message):
    """
    Execute TeamViewer script on remote host via SSH.

    Requires environment variables:
    - TEAMVIEWER_SSH_HOST: SSH host to connect to
    - TEAMVIEWER_SSH_USER: SSH username (default: bot)
    - TEAMVIEWER_SSH_KEY_PATH: Path to SSH private key

    Args:
        config: Bot configuration
        message: Discord message object

    Returns:
        bool: True if successful, False otherwise
    """
    ssh_host = os.getenv("TEAMVIEWER_SSH_HOST")
    ssh_user = os.getenv("TEAMVIEWER_SSH_USER", "bot")
    ssh_key_path = os.getenv("TEAMVIEWER_SSH_KEY_PATH", "/app/config/teamviewer_key")

    if not ssh_host:
        await message.channel.send(
            "❌ TeamViewer not configured. Set TEAMVIEWER_SSH_HOST environment variable."
        )
        logger.error("TEAMVIEWER_SSH_HOST not set")
        return False

    if not os.path.exists(ssh_key_path):
        await message.channel.send(
            "❌ SSH key not found. Ensure key is mounted at the configured path."
        )
        logger.error("SSH key not found at %s", ssh_key_path)
        return False

    logger.info("Connecting to %s as %s", ssh_host, ssh_user)

    try:
        success, msg = await _ssh_connect(ssh_host, ssh_user, ssh_key_path, timeout=90.0)
    except Exception:
        logger.exception("TeamViewer command failed")
        await message.channel.send("❌ An unexpected error occurred.")
        return False

    icon = "✅" if success else "❌"
    await message.channel.send(f"{icon} {msg}")
    return success
