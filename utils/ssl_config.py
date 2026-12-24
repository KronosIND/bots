"""
SSL/TLS configuration manager for local vs remote services.
Automatically disables SSL verification for local/private networks.
"""

import functools
import ipaddress
import logging
import os
import ssl
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


@functools.lru_cache(maxsize=1)
def _default_ssl_context() -> ssl.SSLContext:
    return ssl.create_default_context()


class SSLConfigManager:
    """
    Manages SSL verification based on endpoint type.

    Local/private network services (LocalAI, SD) don't use SSL.
    Public cloud services (OpenAI) require SSL verification.
    """

    # Local hostnames that never need SSL
    LOCAL_HOSTS = {'localhost', 'localhost.localdomain'}

    # Tailscale CGNAT range used for tailnet node addresses
    TAILSCALE_NETWORK = ipaddress.ip_network('100.64.0.0/10')

    # Tailscale/Tailnet domain suffixes (matched against the end of the hostname)
    TAILSCALE_DOMAINS = ('.tailscale.net', '.ts.net')

    # Plain-text schemes that never use TLS
    PLAINTEXT_SCHEMES = ('http', 'ws')

    @classmethod
    def should_verify_ssl(cls, url: str) -> bool:
        """
        Determine if SSL verification should be enabled for URL.

        Args:
            url: The endpoint URL

        Returns:
            True if SSL should be verified, False otherwise
        """
        if not url:
            return False

        # Check for override environment variable
        override = os.getenv('VERIFY_SSL', '').lower()
        if override == 'always':
            logger.debug("SSL verification forced ON by VERIFY_SSL=always")
            return True
        if override == 'never':
            logger.debug("SSL verification forced OFF by VERIFY_SSL=never")
            return False

        parsed = urlparse(url)
        hostname = parsed.hostname or ''
        scheme = parsed.scheme or 'http'

        # Plain-text connections don't use SSL
        if scheme in cls.PLAINTEXT_SCHEMES:
            logger.debug(f"SSL disabled for plain-text endpoint: {url}")
            return False

        # HTTPS connections - check if private
        if cls._is_private_host(hostname):
            logger.debug(f"SSL disabled for private HTTPS endpoint: {url}")
            return False

        # Public HTTPS - verify SSL
        logger.debug(f"SSL enabled for public HTTPS endpoint: {url}")
        return True

    @classmethod
    def _is_private_host(cls, hostname: str) -> bool:
        """Check if hostname is a local/private address."""
        if not hostname:
            return True

        hostname_lower = hostname.lower().rstrip('.')

        # Check local hosts
        if hostname_lower in cls.LOCAL_HOSTS:
            return True

        # Literal IP addresses: only loopback, RFC 1918/ULA, link-local and tailnet ranges
        try:
            ip = ipaddress.ip_address(hostname_lower.strip('[]'))
        except ValueError:
            ip = None
        if ip is not None:
            if ip.is_loopback or ip.is_private or ip.is_link_local:
                return True
            return ip.version == 4 and ip in cls.TAILSCALE_NETWORK

        # Tailscale MagicDNS names (suffix match only, never substring)
        return hostname_lower.endswith(cls.TAILSCALE_DOMAINS)

    @classmethod
    def get_ssl_context(cls, url: str) -> ssl.SSLContext | bool:
        """
        Get appropriate SSL context for URL.

        Args:
            url: The endpoint URL

        Returns:
            SSLContext for verification, or False to disable verification
        """
        if cls.should_verify_ssl(url):
            return _default_ssl_context()
        return False

    @classmethod
    def get_aiohttp_ssl_param(cls, url: str):
        """
        Get the ssl parameter for aiohttp requests.

        Usage:
            ssl_param = SSLConfigManager.get_aiohttp_ssl_param("https://api.example.com")
            async with session.get(url, ssl=ssl_param) as resp:
                ...
        """
        return cls.get_ssl_context(url)


# Convenience function for quick access
def get_ssl_for_url(url: str):
    """Get SSL context/parameter for a URL."""
    return SSLConfigManager.get_aiohttp_ssl_param(url)
