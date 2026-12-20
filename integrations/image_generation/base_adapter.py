"""
Base adapter interface for image generation backends.

This module defines the abstract base class that all image generation
adapters must implement to provide a unified interface for different
Stable Diffusion backends (Automatic1111, ComfyUI, InvokeAI, etc.).
"""

import asyncio
import base64
import binascii
import io
import logging
import re
from abc import ABC, abstractmethod
from typing import Any

import aiohttp
from PIL import Image

DEFAULT_REQUEST_TIMEOUT = 30.0
DEFAULT_GENERATION_TIMEOUT = 300.0

_MODEL_HASH_SUFFIX = re.compile(r"\s*\[[0-9a-fA-F]+\]\s*$")
_MODEL_EXTENSIONS = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf")


class ImageBackendError(RuntimeError):
    """Raised when an image generation backend fails or returns unusable data."""


def normalize_model_name(name: str | None) -> str:
    """Normalize a checkpoint name for comparison across backends.

    Strips the A1111 ``[hash]`` suffix, directories, common weight-file
    extensions and case, so ``"sub/Model.safetensors [abc123]"`` and
    ``"model"`` compare equal.
    """
    if not name:
        return ""
    value = _MODEL_HASH_SUFFIX.sub("", str(name)).strip()
    value = value.replace("\\", "/").rsplit("/", 1)[-1]
    lower = value.lower()
    for ext in _MODEL_EXTENSIONS:
        if lower.endswith(ext):
            lower = lower[: -len(ext)]
            break
    return lower


def request_kwargs(ssl: Any = None, timeout: float | None = None) -> dict[str, Any]:
    """Build aiohttp request kwargs, omitting ``ssl`` when it is not set."""
    kwargs: dict[str, Any] = {}
    if ssl is not None:
        kwargs["ssl"] = ssl
    if timeout is not None:
        kwargs["timeout"] = aiohttp.ClientTimeout(total=timeout)
    return kwargs


def decode_image_bytes(data: bytes) -> Image.Image:
    """Decode raw image bytes into a fully loaded PIL image.

    Raises:
        ValueError: If the bytes are not a decodable image.
    """
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            return im.copy()
    except (OSError, ValueError) as e:
        raise ValueError(f"Could not decode image data: {e}") from e


def decode_base64_image(data: str) -> Image.Image:
    """Decode a base64 (optionally ``data:`` URI) image string.

    Raises:
        ValueError: If the string is not valid base64 or not an image.
    """
    if not isinstance(data, str | bytes):
        raise ValueError(f"Expected base64 string, got {type(data).__name__}")
    if isinstance(data, str) and data.startswith("data:") and "," in data:
        data = data.split(",", 1)[1]
    try:
        raw = base64.b64decode(data, validate=False)
    except (binascii.Error, ValueError) as e:
        raise ValueError(f"Invalid base64 image data: {e}") from e
    return decode_image_bytes(raw)


async def raise_for_backend_status(response: aiohttp.ClientResponse, backend: str) -> None:
    """Raise ImageBackendError including the response body for HTTP errors."""
    if response.status >= 400:
        try:
            body = await response.text()
        except Exception:
            body = ""
        raise ImageBackendError(
            f"{backend} returned HTTP {response.status}: {body[:500]}"
        )


class BaseImageAdapter(ABC):
    """
    Abstract base class for image generation adapters.
    
    All image generation backends must implement this interface to ensure
    consistent behavior across different APIs.
    """

    def __init__(self, config: dict[str, Any]):
        """
        Initialize the adapter with configuration.
        
        Args:
            config: Dictionary containing configuration settings
        """
        self.config = config

    @property
    @abstractmethod
    def name(self) -> str:
        """Return the name of the adapter/backend."""
        pass

    @abstractmethod
    def prepare_payload(self, prompt: str, upscale: bool = False, **kwargs) -> dict[str, Any]:
        """
        Prepare the JSON payload for the image generation API.
        
        Args:
            prompt: The image generation prompt
            upscale: Whether to enable upscaling
            **kwargs: Additional parameters to include in the payload
            
        Returns:
            Dictionary containing the API payload
        """
        pass

    @abstractmethod
    def get_generation_endpoint(self) -> str:
        """
        Return the API endpoint URL for text-to-image generation.
        
        Returns:
            Full URL for the txt2img endpoint
        """
        pass

    @abstractmethod
    def process_response(self, response: dict[str, Any]) -> Image.Image:
        """
        Process the API response and extract the generated image.
        
        Args:
            response: JSON response from the API
            
        Returns:
            PIL Image object
            
        Raises:
            ValueError: If the response cannot be processed
        """
        pass

    @abstractmethod
    def get_options_endpoint(self) -> str:
        """
        Return the API endpoint URL for fetching options.
        
        Returns:
            Full URL for the options endpoint
        """
        pass

    @abstractmethod
    def get_models_endpoint(self) -> str:
        """
        Return the API endpoint URL for fetching available models.
        
        Returns:
            Full URL for the models endpoint
        """
        pass

    @abstractmethod
    def get_refresh_models_endpoint(self) -> str | None:
        """
        Return the API endpoint URL for refreshing model list.
        
        Returns:
            Full URL for the refresh endpoint, or None if not supported
        """
        pass

    @abstractmethod
    def parse_current_model(self, options: dict[str, Any]) -> str | None:
        """
        Extract the current model checkpoint from options response.
        
        Args:
            options: Options dictionary from the API
            
        Returns:
            Current model checkpoint name, or None if not found
        """
        pass

    @abstractmethod
    def create_model_switch_payload(self, model_name: str) -> dict[str, Any]:
        """
        Create the payload for switching models.
        
        Args:
            model_name: Name of the model to switch to
            
        Returns:
            Dictionary containing the model switch payload, or an empty dict
            if the backend has no global model state
        """
        pass

    @abstractmethod
    def parse_models_list(self, models_data: Any) -> list:
        """
        Parse the models list response and return model names.
        
        Args:
            models_data: Raw models data from the API
            
        Returns:
            List of model names
        """
        pass

    async def generate_image(
        self,
        session: aiohttp.ClientSession,
        payload: dict[str, Any],
        *,
        ssl: Any = None,
        timeout_seconds: float = DEFAULT_GENERATION_TIMEOUT,
    ) -> Image.Image:
        """Run a generation request and return the decoded image.

        The default implementation POSTs the payload to the generation endpoint
        and hands the JSON response to ``process_response`` off the event loop.
        Backends with asynchronous job queues override this.

        Raises:
            ImageBackendError: On HTTP errors from the backend.
            ValueError: If the response does not contain a decodable image.
        """
        url = self.get_generation_endpoint()
        async with session.post(
            url, json=payload, **request_kwargs(ssl, timeout_seconds)
        ) as response:
            await raise_for_backend_status(response, self.name)
            data = await response.json(content_type=None)
        return await asyncio.to_thread(self.process_response, data)

    def models_match(self, current: str | None, configured: str | None) -> bool:
        """Return True if two checkpoint identifiers refer to the same model."""
        if not current or not configured:
            return False
        return normalize_model_name(current) == normalize_model_name(configured)

    def get_cache_params(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Return the payload fields that determine the generated image.

        Used as part of the image cache key; adapters strip fields that are
        random per request but do not affect the output.
        """
        return payload

    def get_base_url(self) -> str:
        """
        Get the base URL for the API.
        
        Returns:
            Base URL from configuration
        """
        url = (self.config.get("SDURL", "") or "").rstrip("/")
        logging.debug(f"get_base_url() returning: {url}, config type: {type(self.config)}")
        return url

    def format_prompt(self, prompt: str) -> str:
        """
        Format the prompt by combining with positive prompt from config.
        
        Args:
            prompt: User prompt
            
        Returns:
            Formatted prompt with positive prefix
        """
        positive_prefix = self.config.get("SDPositivePrompt", "") or ""
        if isinstance(prompt, list):
            prompt = " ".join(str(p) for p in prompt if p is not None)
        return positive_prefix + (prompt or "")
