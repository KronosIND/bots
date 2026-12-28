"""
ComfyUI API adapter for image generation.

This module provides an adapter for the ComfyUI API, which uses a node-based
workflow system for image generation. The adapter converts standard parameters
into ComfyUI-compatible workflow JSON.

Queueing the workflow, polling for the result and downloading the image are done
by the callers (utils/image_gen.py and utils/stable_diff.py).
"""

import base64
import io
import logging
import random
import uuid
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

from PIL import Image

from integrations.image_generation.base_adapter import BaseImageAdapter

_MODEL_NODE = "1"
_POSITIVE_NODE = "2"
_NEGATIVE_NODE = "3"
_LATENT_NODE = "4"
_KSAMPLER_NODE = "5"
_VAE_DECODE_NODE = "6"
_SAVE_NODE = "7"


class ComfyUIAdapter(BaseImageAdapter):
    """
    Adapter for ComfyUI API.

    ComfyUI uses a node-based workflow system. This adapter creates
    a simplified workflow for text-to-image generation.
    """

    @property
    def name(self) -> str:
        return "comfyui"

    def _create_workflow(self, prompt: str, upscale: bool = False, **kwargs) -> Dict[str, Any]:
        """
        Create a ComfyUI workflow for text-to-image generation.

        Args:
            prompt: The image generation prompt
            upscale: Whether to enable upscaling (not yet implemented)
            **kwargs: Additional parameters

        Returns:
            ComfyUI workflow dictionary
        """
        formatted_prompt = self.format_prompt(prompt)
        negative_prompt = kwargs.get("negative_prompt", self.config.get("SDNegativePrompt", ""))

        steps = kwargs.get("steps", self.config.get("SDSteps", 20))
        cfg_scale = kwargs.get("cfg_scale", self.config.get("SDConfig", 7))
        width = kwargs.get("width", self.config.get("SDWidth", 512))
        height = kwargs.get("height", self.config.get("SDHeight", 512))
        model = kwargs.get("model", self.config.get("SDmodel", "model.safetensors"))
        sampler = kwargs.get("sampler", self.config.get("SDSampler", "dpmpp_2m"))
        scheduler = kwargs.get("scheduler", self.config.get("SDScheduler", "normal"))
        seed = kwargs.get("seed")
        if seed is None or seed < 0:
            seed = random.randint(0, 2**32 - 1)

        return {
            "prompt": {
                _MODEL_NODE: {
                    "inputs": {"ckpt_name": model},
                    "class_type": "CheckpointLoaderSimple",
                },
                _POSITIVE_NODE: {
                    "inputs": {"text": formatted_prompt, "clip": [_MODEL_NODE, 1]},
                    "class_type": "CLIPTextEncode",
                },
                _NEGATIVE_NODE: {
                    "inputs": {"text": negative_prompt, "clip": [_MODEL_NODE, 1]},
                    "class_type": "CLIPTextEncode",
                },
                _LATENT_NODE: {
                    "inputs": {"width": width, "height": height, "batch_size": 1},
                    "class_type": "EmptyLatentImage",
                },
                _KSAMPLER_NODE: {
                    "inputs": {
                        "seed": seed,
                        "steps": steps,
                        "cfg": cfg_scale,
                        "sampler_name": self._convert_sampler(sampler),
                        "scheduler": self._convert_scheduler(scheduler),
                        "denoise": 1.0,
                        "model": [_MODEL_NODE, 0],
                        "positive": [_POSITIVE_NODE, 0],
                        "negative": [_NEGATIVE_NODE, 0],
                        "latent_image": [_LATENT_NODE, 0],
                    },
                    "class_type": "KSampler",
                },
                _VAE_DECODE_NODE: {
                    "inputs": {"samples": [_KSAMPLER_NODE, 0], "vae": [_MODEL_NODE, 2]},
                    "class_type": "VAEDecode",
                },
                _SAVE_NODE: {
                    "inputs": {"filename_prefix": "ComfyUI", "images": [_VAE_DECODE_NODE, 0]},
                    "class_type": "SaveImage",
                },
            },
            "client_id": str(uuid.uuid4()),
        }

    def _convert_sampler(self, sampler: str) -> str:
        """Convert Automatic1111 sampler name to ComfyUI format."""
        sampler_map = {
            "DPM++ 2M": "dpmpp_2m",
            "DPM++ SDE": "dpmpp_sde",
            "DPM++ 2M SDE": "dpmpp_2m_sde",
            "DPM++ 2S a": "dpmpp_2s_ancestral",
            "Euler": "euler",
            "Euler a": "euler_ancestral",
            "Heun": "heun",
            "LMS": "lms",
            "DDIM": "ddim",
            "PLMS": "plms",
            "UniPC": "uni_pc",
        }
        return sampler_map.get(sampler, sampler.lower().replace(" ", "_"))

    def _convert_scheduler(self, scheduler: str) -> str:
        """Convert Automatic1111 scheduler name to ComfyUI format."""
        scheduler_map = {
            "automatic": "normal",
            "uniform": "normal",
            "karras": "karras",
            "exponential": "exponential",
            "polyexponential": "polyexponential",
        }
        return scheduler_map.get(scheduler, "normal")

    def prepare_payload(self, prompt: str, upscale: bool = False, **kwargs) -> Dict[str, Any]:
        """
        Prepare the JSON payload for ComfyUI API.

        ComfyUI uses a workflow-based system, so we create a workflow
        that represents the text-to-image generation.

        Args:
            prompt: The image generation prompt
            upscale: Whether to enable upscaling
            **kwargs: Additional parameters

        Returns:
            ComfyUI workflow dictionary
        """
        return self._create_workflow(prompt, upscale, **kwargs)

    def get_cache_params(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Leave out ``client_id``: it is random per request and doesn't change the image."""
        return {key: value for key, value in payload.items() if key != "client_id"}

    def get_generation_endpoint(self) -> str:
        """Return the prompt endpoint URL for ComfyUI."""
        return f"{self.get_base_url()}/prompt"

    def get_history_endpoint(self, prompt_id: str) -> str:
        """Return the history endpoint URL for retrieving results."""
        return f"{self.get_base_url()}/history/{prompt_id}"

    def get_image_endpoint(self, filename: str, subfolder: str = "", folder_type: str = "output") -> str:
        """Return the image endpoint URL for retrieving generated images."""
        query = urlencode({"filename": filename, "subfolder": subfolder or "", "type": folder_type})
        return f"{self.get_base_url()}/view?{query}"

    def process_response(self, response: Dict[str, Any]) -> Image.Image:
        """
        Process ComfyUI API response.

        Note: ComfyUI returns a prompt_id that must be used to poll for
        results. This method only handles responses that already carry
        base64 ``image_data``.

        Args:
            response: JSON response from ComfyUI API (should contain prompt_id)

        Returns:
            PIL Image object

        Raises:
            ValueError: If the response format is invalid
        """
        try:
            if not response.get("prompt_id"):
                raise ValueError("No prompt_id in ComfyUI response")

            if "image_data" in response:
                return Image.open(io.BytesIO(base64.b64decode(response["image_data"])))

            raise ValueError("ComfyUI response requires separate image fetching")

        except Exception as e:
            error_msg = f"Failed to process ComfyUI response: {str(e)}"
            logging.error(error_msg)
            raise ValueError(error_msg) from e

    def get_options_endpoint(self) -> str:
        """Return the system stats endpoint (ComfyUI doesn't have direct options)."""
        return f"{self.get_base_url()}/system_stats"

    def get_models_endpoint(self) -> str:
        """Return the object_info endpoint for getting model info."""
        return f"{self.get_base_url()}/object_info/CheckpointLoaderSimple"

    def get_refresh_models_endpoint(self) -> Optional[str]:
        """ComfyUI doesn't have a direct refresh endpoint."""
        return None

    def parse_current_model(self, options: Dict[str, Any]) -> Optional[str]:
        """
        Extract the current model from system stats.

        Note: ComfyUI doesn't maintain a 'current model' state like A1111.
        This returns None as the model is specified per-workflow.
        """
        return None

    def create_model_switch_payload(self, model_name: str) -> Dict[str, Any]:
        """
        Create the payload for switching models.

        Note: ComfyUI doesn't have a global model switch endpoint.
        Models are specified per-workflow.
        """
        return {}

    def parse_models_list(self, models_data: Any) -> List[str]:
        """
        Parse the models list from ComfyUI object_info response.

        Supports both the legacy ``[[names...], {...}]`` input spec and the
        newer ``["COMBO", {"options": [names...]}]`` form.

        Args:
            models_data: Raw models data from the CheckpointLoaderSimple endpoint

        Returns:
            List of model names
        """
        try:
            if not isinstance(models_data, dict):
                return []
            inputs = models_data.get("CheckpointLoaderSimple", {}).get("input", {})
            spec = inputs.get("required", {}).get("ckpt_name")
            if not isinstance(spec, list) or not spec:
                return []
            first = spec[0]
            if isinstance(first, list):
                return [str(name) for name in first]
            if first == "COMBO" and len(spec) > 1 and isinstance(spec[1], dict):
                options = spec[1].get("options", [])
                if isinstance(options, list):
                    return [str(name) for name in options]
            return []
        except Exception as e:
            logging.error(f"Failed to parse ComfyUI models list: {e}")
            return []

    def get_queue_endpoint(self) -> str:
        """Return the queue endpoint URL for checking job status."""
        return f"{self.get_base_url()}/queue"
