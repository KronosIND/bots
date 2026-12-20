"""
Secure secrets management for Jennifer Bot.
Allows sensitive API keys to be stored encrypted at rest.

The master key is resolved in this order:
    1. ``JENNIFER_VAULT_KEY`` environment variable (the key itself).
    2. ``JENNIFER_VAULT_KEY_FILE`` environment variable (path, e.g. a Docker secret).
    3. The ``key_path`` passed to ``SecretVault`` (default ``config/master.key``).

Keep the key outside the volume that holds ``secrets.enc`` in production;
otherwise anyone who can read the vault can also read the key.
"""

import os
import logging
from pathlib import Path
from typing import Dict, Optional
from cryptography.fernet import Fernet

logger = logging.getLogger(__name__)

class SecretVault:
    """Manages encrypted secrets using Fernet symmetric encryption."""

    def __init__(self, key_path: str = "config/master.key", vault_path: str = "config/secrets.enc"):
        self.key_path = Path(os.getenv("JENNIFER_VAULT_KEY_FILE") or key_path)
        self.vault_path = Path(vault_path)
        self.fernet: Optional[Fernet] = None

    def _get_fernet(self, create: bool = False) -> Optional[Fernet]:
        """Return the Fernet instance, loading (or optionally creating) the key lazily."""
        if self.fernet is not None:
            return self.fernet

        env_key = os.getenv("JENNIFER_VAULT_KEY")
        if env_key:
            self.fernet = Fernet(env_key.strip().encode())
            return self.fernet

        if self.key_path.exists():
            with open(self.key_path, "rb") as f:
                self.fernet = Fernet(f.read().strip())
            return self.fernet

        if not create:
            return None

        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        key = Fernet.generate_key()
        fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key)
        logger.info(f"Generated new master vault key at {self.key_path}.")
        self.fernet = Fernet(key)
        return self.fernet

    def encrypt_secret(self, secret_value: str) -> str:
        """Encrypt a plaintext secret, creating the master key if needed."""
        return self._get_fernet(create=True).encrypt(secret_value.encode()).decode()

    def decrypt_secret(self, encrypted_value: str) -> str:
        """Decrypt an encrypted secret."""
        try:
            fernet = self._get_fernet()
            if fernet is None:
                logger.error("Cannot decrypt secret: no vault master key available")
                return ""
            return fernet.decrypt(encrypted_value.encode()).decode()
        except Exception as e:
            logger.error(f"Failed to decrypt secret: {type(e).__name__}")
            return ""

    def get_secret(self, key: str) -> Optional[str]:
        """On-demand decryption of a secret from the vault."""
        if not self.vault_path.exists():
            return None

        try:
            with open(self.vault_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if "=" in line:
                        v_key, encrypted_val = line.split("=", 1)
                        if v_key == key:
                            return self.decrypt_secret(encrypted_val)
        except Exception as e:
            logger.error(f"Error reading secret {key}: {e}")
        return None

    def get_all_decrypted(self) -> Dict[str, str]:
        """Return all secrets decrypted. Use sparingly!"""
        secrets = {}
        if not self.vault_path.exists():
            return secrets

        try:
            with open(self.vault_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if "=" in line and not line.startswith("#"):
                        key, val = line.split("=", 1)
                        decrypted = self.decrypt_secret(val)
                        if decrypted:
                            secrets[key] = decrypted
        except Exception as e:
            logger.error(f"Error loading secrets vault: {e}")
        return secrets

# Global vault instance
vault = SecretVault()
