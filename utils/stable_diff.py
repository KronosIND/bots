import asyncio
import base64
import io
import logging
import os

import aiohttp

from integrations.image_generation import (
    PromptFormatter,
    create_adapter,
)
from integrations.image_generation.base_adapter import DEFAULT_GENERATION_TIMEOUT
from utils import content_safety
from utils.sanitization import contains_prohibited_minor_content
from utils.ssl_config import SSLConfigManager


def _config_from_env() -> dict:
    """Build an image generation config dict from SD_* environment variables.

    Raises:
        ValueError: If a numeric environment variable is malformed.
    """
    return {
        "SDURL": os.environ.get("SD_API_URL", ""),
        "SDPositivePrompt": os.environ.get("SD_POSITIVE_PROMPT", ""),
        "SDNegativePrompt": os.environ.get("SD_NEGATIVE_PROMPT", ""),
        "SDSteps": int(os.environ.get("SD_STEPS", 20)),
        "SDWidth": int(os.environ.get("SD_WIDTH", 512)),
        "SDHeight": int(os.environ.get("SD_HEIGHT", 512)),
        "SDSampler": os.environ.get("SD_SAMPLER", "DPM++ 2M"),
        "SDScheduler": os.environ.get("SD_SCHEDULER", "automatic"),
        "SDConfig": float(os.environ.get("SD_CFG_SCALE", 7.0)),
        "SDmodel": os.environ.get("SD_MODEL", ""),
        "SDClipSkip": int(os.environ.get("SD_CLIP_SKIP", 0)),
        "SDBackend": os.environ.get("SD_BACKEND", "automatic1111"),
    }


async def generate_image_with_sd(prompt: str) -> str:
    """
    Generates an image using a remote Stable Diffusion API.

    Retrieves Stable Diffusion parameters from environment variables.  These
    environment variables should be set by the calling agent.

    Args:
        prompt (str): The text prompt to be appended to the base
                       positive prompt configured for the tool.

    Returns:
        str: A base64 encoded string of the generated image.
             Returns an error message string if image generation fails
             or if the API returns an unexpected response.


    Environment Variables:
        SD_API_URL: The URL of the Stable Diffusion API.
        SD_POSITIVE_PROMPT: The base positive prompt.
        SD_NEGATIVE_PROMPT: The negative prompt.
        SD_STEPS: The number of steps for image generation.
        SD_WIDTH: The width of the generated image.
        SD_HEIGHT: The height of the generated image.
        SD_SAMPLER: The sampler to use.
        SD_SCHEDULER: The scheduler to use.
        SD_CFG_SCALE: The Classifier-Free Guidance scale.
        SD_MODEL: The Stable Diffusion model checkpoint to use.
        SD_CLIP_SKIP: The number of CLIP layers to skip.
        SD_BACKEND: The backend to use (automatic1111, comfyui, invokeai).
                    Defaults to automatic1111.
    """
    if contains_prohibited_minor_content(prompt if isinstance(prompt, str) else str(prompt)):
        logging.warning("Refused prohibited prompt in generate_image_with_sd")
        return "Error: I can't help with that."

    try:
        config = _config_from_env()
    except ValueError as e:
        error_msg = f"Invalid SD_* environment variable: {e}"
        logging.error(error_msg)
        return f"Error: {error_msg}"

    if not config["SDURL"]:
        return "Error: SD_API_URL environment variable not set"

    full_prompt = f"{config['SDPositivePrompt']} {prompt}"
    if await content_safety.must_refuse(full_prompt, content_safety.IMAGE):
        return f"Error: {content_safety.REFUSAL_MESSAGE}"

    try:
        adapter = create_adapter(config.get("SDBackend", "automatic1111"), config)
        formatter = PromptFormatter(adapter)
        json_payload = formatter.format_prompt(prompt, upscale=False)
    except Exception as e:
        error_msg = f"Error preparing request: {str(e)}"
        logging.error(error_msg)
        return f"Error: {error_msg}"

    try:
        ssl_context = SSLConfigManager.get_ssl_context(adapter.get_base_url())
        async with aiohttp.ClientSession() as session:
            image = await adapter.generate_image(
                session, json_payload, ssl=ssl_context, timeout_seconds=DEFAULT_GENERATION_TIMEOUT
            )

        if image is None:
            return "Error: Failed to generate image"

        def _encode() -> str:
            buffered = io.BytesIO()
            image.save(buffered, format="PNG")
            return base64.b64encode(buffered.getvalue()).decode()

        return await asyncio.to_thread(_encode)

    except Exception as e:
        error_msg = f"Error during image generation: {str(e)}"
        logging.error(error_msg)
        return f"Error: {error_msg}"
