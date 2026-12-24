"""
InvokeAI API adapter for image generation.

This module provides an adapter for the InvokeAI (v4+) API. Generation goes
through the session queue: a node graph is enqueued with
``/api/v1/queue/{queue_id}/enqueue_batch``, the resulting queue item is polled
until it completes, and the output image is downloaded from
``/api/v1/images/i/{image_name}/full``.
"""

import asyncio
import logging
import random
import uuid
from typing import Any
from urllib.parse import quote

import aiohttp
from PIL import Image

from integrations.image_generation.base_adapter import (
    DEFAULT_GENERATION_TIMEOUT,
    DEFAULT_REQUEST_TIMEOUT,
    BaseImageAdapter,
    ImageBackendError,
    decode_base64_image,
    decode_image_bytes,
    normalize_model_name,
    raise_for_backend_status,
    request_kwargs,
)

DEFAULT_QUEUE_ID = "default"
_SEED_MAX = 2**32 - 1
_TERMINAL_FAILURE_STATES = {"failed", "canceled"}

_OUTPUT_NODE = "l2i"

_A1111_TO_INVOKE_SCHEDULER = {
    "DPM++ 2M": "dpmpp_2m",
    "DPM++ 2M SDE": "dpmpp_2m_sde",
    "DPM++ SDE": "dpmpp_sde",
    "DPM++ 2S a": "dpmpp_2s",
    "Euler": "euler",
    "Euler a": "euler_a",
    "Heun": "heun",
    "LMS": "lms",
    "DDIM": "ddim",
    "PLMS": "pndm",
    "UniPC": "unipc",
    "DPM2": "kdpm_2",
    "DPM2 a": "kdpm_2_a",
    "DEIS": "deis",
    "LCM": "lcm",
}
_KARRAS_CAPABLE = {
    "dpmpp_2m", "dpmpp_2m_sde", "dpmpp_sde", "dpmpp_2s", "euler", "heun",
    "lms", "kdpm_2", "kdpm_2_a", "unipc", "deis",
}
_INVOKE_SCHEDULERS = (
    set(_A1111_TO_INVOKE_SCHEDULER.values())
    | {f"{name}_k" for name in _KARRAS_CAPABLE}
    | {"ddpm", "tcd"}
)


class InvokeAIAdapter(BaseImageAdapter):
    """
    Adapter for InvokeAI API.
    
    InvokeAI provides a RESTful API with a session queue that executes
    node graphs for text-to-image and other workflows.
    """

    @property
    def name(self) -> str:
        return "invokeai"

    @property
    def queue_id(self) -> str:
        return DEFAULT_QUEUE_ID

    def _convert_sampler(self, sampler: str) -> str:
        """Convert sampler name to InvokeAI format."""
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
            "UniPC": "uni_pc_bh2",
            "DPM2": "dpm_2",
            "DPM2 a": "dpm_2_ancestral",
        }
        return sampler_map.get(sampler, sampler.lower().replace(" ", "_"))

    def _convert_scheduler(self, scheduler: str) -> str:
        """Convert scheduler name to InvokeAI format."""
        scheduler_map = {
            "automatic": "auto",
            "uniform": "normal",
            "karras": "karras",
            "exponential": "exponential",
            "polyexponential": "polyexponential",
        }
        return scheduler_map.get(scheduler, "auto")

    def _graph_scheduler(self, sampler: str | None, scheduler: str | None) -> str:
        """Map A1111 sampler + scheduler names onto an InvokeAI scheduler value.

        InvokeAI folds the noise schedule into the scheduler name
        (``dpmpp_2m`` vs ``dpmpp_2m_k`` for Karras).
        """
        base = _A1111_TO_INVOKE_SCHEDULER.get(sampler or "")
        if base is None:
            candidate = (sampler or "").lower()
            base = candidate if candidate in _INVOKE_SCHEDULERS else "euler"
        if (scheduler or "").lower() == "karras" and base in _KARRAS_CAPABLE:
            return f"{base}_k"
        return base

    def prepare_payload(self, prompt: str, upscale: bool = False, **kwargs) -> dict[str, Any]:
        """
        Prepare the generation parameters for InvokeAI.

        The returned dict is backend-neutral; ``generate_image`` turns it into
        a node graph once the model has been resolved on the server.
        
        Args:
            prompt: The image generation prompt
            upscale: Whether to enable upscaling (not applied by the basic graph)
            **kwargs: Additional parameters
            
        Returns:
            Dictionary containing the generation parameters
        """
        formatted_prompt = self.format_prompt(prompt)

        sampler = kwargs.get("sampler", self.config.get("SDSampler", "dpmpp_2m"))
        scheduler = kwargs.get("scheduler", self.config.get("SDScheduler", "auto"))
        payload = {
            "prompt": formatted_prompt,
            "negative_prompt": kwargs.get("negative_prompt", self.config.get("SDNegativePrompt", "")),
            "width": kwargs.get("width", self.config.get("SDWidth", 512)),
            "height": kwargs.get("height", self.config.get("SDHeight", 512)),
            "steps": kwargs.get("steps", self.config.get("SDSteps", 20)),
            "cfg_scale": kwargs.get("cfg_scale", self.config.get("SDConfig", 7)),
            "seed": kwargs.get("seed", -1),
            "scheduler": self._convert_scheduler(scheduler),
            "sampler": self._convert_sampler(sampler),
            "graph_scheduler": self._graph_scheduler(sampler, scheduler),
            "model": kwargs.get("model", self.config.get("SDmodel", "")),
            "clip_skip": kwargs.get("clip_skip", self.config.get("SDClipSkip", 0)),
        }

        if upscale:
            payload["high_resolution"] = {
                "scale": 2.0,
                "strength": 0.5
            }

        logging.debug(f"Prepared InvokeAI payload: {payload}")
        return payload

    def get_generation_endpoint(self) -> str:
        """Return the enqueue endpoint used for text-to-image generation."""
        return self.get_queue_endpoint()

    def process_response(self, response: dict[str, Any]) -> Image.Image:
        """
        Decode an inline base64 image from an InvokeAI-style response.

        Items that only reference an image by name or URL must be fetched
        asynchronously via ``generate_image`` / ``fetch_image``.
        
        Args:
            response: JSON response from InvokeAI API
            
        Returns:
            PIL Image object
            
        Raises:
            ValueError: If the response format is invalid or image cannot be decoded
        """
        try:
            if "items" in response and len(response["items"]) > 0:
                item = response["items"][0]
                if "image" not in item:
                    raise ValueError(
                        f"Response item has no inline image (keys: {list(item.keys())}); "
                        "fetch it asynchronously"
                    )
                image = decode_base64_image(item["image"])
            elif "image" in response:
                image = decode_base64_image(response["image"])
            elif "images" in response and len(response["images"]) > 0:
                image = decode_base64_image(response["images"][0])
            else:
                raise ValueError(f"Unexpected InvokeAI response format: {response.keys()}")
        except (KeyError, IndexError, TypeError) as e:
            error_msg = f"Failed to process InvokeAI response: {str(e)}"
            logging.error(error_msg)
            raise ValueError(error_msg) from e

        logging.debug(f"Successfully processed InvokeAI image: {image.size}")
        return image

    def get_options_endpoint(self) -> str:
        """Return the app config endpoint URL."""
        return f"{self.get_base_url()}/api/v1/app/config"

    def get_models_endpoint(self) -> str:
        """Return the main-models listing endpoint URL (model manager v2)."""
        return f"{self.get_base_url()}/api/v2/models/?model_type=main"

    def get_refresh_models_endpoint(self) -> str | None:
        """InvokeAI models are auto-refreshed, no explicit endpoint needed."""
        return None

    def parse_current_model(self, options: dict[str, Any]) -> str | None:
        """
        Extract the current model from app config.
        
        Args:
            options: App config dictionary from the API
            
        Returns:
            Current model name, or None if not found
        """
        if not isinstance(options, dict):
            return None
        model = options.get("model")
        if isinstance(model, dict):
            return model.get("model_name")
        models = options.get("models")
        if isinstance(models, dict) and isinstance(models.get("main"), dict):
            return models["main"].get("model_name")
        return None

    def create_model_switch_payload(self, model_name: str) -> dict[str, Any]:
        """
        InvokeAI selects the model per graph, so there is no global switch.

        Returns:
            An empty dict
        """
        return {}

    def parse_models_list(self, models_data: Any) -> list[str]:
        """
        Parse the models list response and return model names.
        
        Args:
            models_data: Raw models data from the API
            
        Returns:
            List of model names
        """
        try:
            if isinstance(models_data, list):
                return [model.get("model_name", model.get("name", "")) for model in models_data]
            elif isinstance(models_data, dict):
                if "models" in models_data:
                    models = models_data["models"]
                    return [m.get("model_name", m.get("name", "")) for m in models]
                elif "items" in models_data:
                    items = models_data["items"]
                    return [item.get("model_name", item.get("name", "")) for item in items]
            return []
        except Exception as e:
            logging.error(f"Failed to parse InvokeAI models list: {e}")
            return []

    def get_queue_endpoint(self) -> str:
        """Return the queue endpoint URL."""
        return f"{self.get_base_url()}/api/v1/queue/{self.queue_id}/enqueue_batch"

    def get_queue_item_endpoint(self, item_id: int | str) -> str:
        """Return the endpoint for a single session queue item."""
        return f"{self.get_base_url()}/api/v1/queue/{self.queue_id}/i/{item_id}"

    def get_queue_list_endpoint(self) -> str:
        """Return the endpoint listing session queue items."""
        return f"{self.get_base_url()}/api/v1/queue/{self.queue_id}/list"

    def get_sessions_endpoint(self) -> str:
        """Return the sessions endpoint URL for creating generation sessions."""
        return f"{self.get_base_url()}/api/v1/sessions"

    def get_session_status_endpoint(self, session_id: str) -> str:
        """Return the session status endpoint URL."""
        return f"{self.get_base_url()}/api/v1/sessions/{session_id}"

    def get_image_by_name_endpoint(self, image_name: str) -> str:
        """Return the endpoint for retrieving a full image by name."""
        return f"{self.get_base_url()}/api/v1/images/i/{quote(image_name, safe='')}/full"

    async def _get_json(self, session, url: str, ssl: Any, timeout: float = DEFAULT_REQUEST_TIMEOUT):
        async with session.get(url, **request_kwargs(ssl, timeout)) as response:
            await raise_for_backend_status(response, self.name)
            return await response.json(content_type=None)

    async def _resolve_model(self, session, model_name: str | None, ssl: Any) -> dict[str, Any]:
        """Look up the configured main model and return its identifier fields."""
        data = await self._get_json(session, self.get_models_endpoint(), ssl)
        models = data.get("models", []) if isinstance(data, dict) else data or []
        models = [m for m in models if isinstance(m, dict) and m.get("type", "main") == "main"]
        if not models:
            raise ImageBackendError("InvokeAI has no main models installed")

        chosen = None
        if model_name:
            wanted = normalize_model_name(model_name)
            chosen = next(
                (m for m in models if normalize_model_name(m.get("name")) == wanted
                 or m.get("key") == model_name),
                None,
            )
            if chosen is None:
                names = ", ".join(str(m.get("name")) for m in models[:10])
                raise ImageBackendError(
                    f"Model '{model_name}' not found on InvokeAI. Available: {names}"
                )
        else:
            chosen = models[0]

        return {
            "key": chosen["key"],
            "hash": chosen.get("hash", ""),
            "name": chosen.get("name", ""),
            "base": chosen.get("base", ""),
            "type": chosen.get("type", "main"),
        }

    def build_graph(self, payload: dict[str, Any], model: dict[str, Any]) -> dict[str, Any]:
        """Build a minimal text-to-image graph for SD1/SD2/SDXL main models.

        Args:
            payload: Parameters from ``prepare_payload``
            model: Model identifier (key/hash/name/base/type) from the server

        Returns:
            Graph dict suitable for ``Batch.graph``

        Raises:
            ImageBackendError: If the model base is not supported by this graph
        """
        base = model.get("base", "")
        width = max(64, int(payload.get("width", 512)) // 8 * 8)
        height = max(64, int(payload.get("height", 512)) // 8 * 8)
        seed = int(payload.get("seed", -1))
        if seed < 0 or seed > _SEED_MAX:
            seed = random.randint(0, _SEED_MAX)
        positive = payload.get("prompt", "")
        negative = payload.get("negative_prompt", "") or ""

        nodes: dict[str, dict[str, Any]] = {}
        edges: list[dict[str, Any]] = []

        def add_node(node_id: str, node_type: str, **fields):
            nodes[node_id] = {"id": node_id, "type": node_type, **fields}

        def connect(src: str, src_field: str, dst: str, dst_field: str):
            edges.append({
                "source": {"node_id": src, "field": src_field},
                "destination": {"node_id": dst, "field": dst_field},
            })

        if base == "sdxl":
            add_node("model_loader", "sdxl_model_loader", model=model)
            for node_id, text in (("positive", positive), ("negative", negative)):
                add_node(
                    node_id, "sdxl_compel_prompt",
                    prompt=text, style=text,
                    original_width=width, original_height=height,
                    crop_top=0, crop_left=0,
                    target_width=width, target_height=height,
                )
                connect("model_loader", "clip", node_id, "clip")
                connect("model_loader", "clip2", node_id, "clip2")
        elif base in ("sd-1", "sd-2"):
            add_node("model_loader", "main_model_loader", model=model)
            clip_source = "model_loader"
            clip_skip = int(payload.get("clip_skip") or 0)
            if clip_skip > 0:
                add_node("clip_skip", "clip_skip", skipped_layers=clip_skip)
                connect("model_loader", "clip", "clip_skip", "clip")
                clip_source = "clip_skip"
            add_node("positive", "compel", prompt=positive)
            add_node("negative", "compel", prompt=negative)
            connect(clip_source, "clip", "positive", "clip")
            connect(clip_source, "clip", "negative", "clip")
        else:
            raise ImageBackendError(
                f"InvokeAI model base '{base}' is not supported by Jennifer's basic graph"
            )

        add_node("noise", "noise", seed=seed, width=width, height=height, use_cpu=True)
        add_node(
            "denoise", "denoise_latents",
            cfg_scale=float(payload.get("cfg_scale", 7)),
            scheduler=payload.get("graph_scheduler", "euler"),
            steps=int(payload.get("steps", 20)),
            denoising_start=0.0,
            denoising_end=1.0,
        )
        add_node(_OUTPUT_NODE, "l2i", is_intermediate=False)

        connect("model_loader", "unet", "denoise", "unet")
        connect("positive", "conditioning", "denoise", "positive_conditioning")
        connect("negative", "conditioning", "denoise", "negative_conditioning")
        connect("noise", "noise", "denoise", "noise")
        connect("denoise", "latents", _OUTPUT_NODE, "latents")
        connect("model_loader", "vae", _OUTPUT_NODE, "vae")

        return {"id": f"jennifer_t2i_{uuid.uuid4().hex}", "nodes": nodes, "edges": edges}

    async def _find_queue_item_id(self, session, enqueue_result: dict[str, Any], ssl: Any, deadline: float):
        """Return the queue item id for an enqueued single-run batch."""
        item_ids = enqueue_result.get("item_ids")
        if item_ids:
            return item_ids[0]

        batch_id = (enqueue_result.get("batch") or {}).get("batch_id")
        if not batch_id:
            raise ImageBackendError(f"InvokeAI enqueue response missing batch id: {enqueue_result}")

        loop = asyncio.get_running_loop()
        while loop.time() < deadline:
            data = await self._get_json(
                session, f"{self.get_queue_list_endpoint()}?limit=100", ssl
            )
            for item in data.get("items", []) if isinstance(data, dict) else []:
                if item.get("batch_id") == batch_id:
                    return item["item_id"]
            await asyncio.sleep(1.0)
        raise TimeoutError(f"InvokeAI queue item for batch {batch_id} not found")

    async def _poll_queue_item(self, session, item_id, ssl: Any, deadline: float, poll_interval: float):
        """Poll a queue item until it completes, fails or the deadline passes."""
        loop = asyncio.get_running_loop()
        url = self.get_queue_item_endpoint(item_id)
        while loop.time() < deadline:
            try:
                item = await self._get_json(
                    session, url, ssl, timeout=max(1.0, min(10.0, deadline - loop.time()))
                )
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                logging.warning(f"Error polling InvokeAI queue item {item_id}: {e}")
            else:
                status = item.get("status")
                if status == "completed":
                    return item
                if status in _TERMINAL_FAILURE_STATES:
                    raise ImageBackendError(
                        f"InvokeAI queue item {item_id} {status}: "
                        f"{item.get('error_type') or ''} {item.get('error_message') or ''}".strip()
                    )
            await asyncio.sleep(max(0.0, min(poll_interval, deadline - loop.time())))
        raise TimeoutError(f"Timeout waiting for InvokeAI queue item {item_id}")

    @staticmethod
    def _extract_output_image_name(item: dict[str, Any], output_node: str) -> str:
        """Find the output image name in a completed queue item."""
        session_data = item.get("session") or {}
        results = session_data.get("results") or {}
        mapping = session_data.get("source_prepared_mapping") or {}

        for prepared_id in mapping.get(output_node, []):
            image = (results.get(prepared_id) or {}).get("image") or {}
            if image.get("image_name"):
                return image["image_name"]

        for output in results.values():
            output = output or {}
            image = output.get("image") or {}
            if output.get("type") == "image_output" and image.get("image_name"):
                return image["image_name"]

        raise ImageBackendError("No output image found in InvokeAI queue item")

    async def fetch_image(self, session, image_name: str, *, ssl: Any = None) -> Image.Image:
        """Download a gallery image by name and decode it off the event loop."""
        async with session.get(
            self.get_image_by_name_endpoint(image_name), **request_kwargs(ssl, 60.0)
        ) as response:
            await raise_for_backend_status(response, self.name)
            data = await response.read()
        return await asyncio.to_thread(decode_image_bytes, data)

    async def generate_image(
        self,
        session: aiohttp.ClientSession,
        payload: dict[str, Any],
        *,
        ssl: Any = None,
        timeout_seconds: float = DEFAULT_GENERATION_TIMEOUT,
        poll_interval: float = 1.0,
    ) -> Image.Image:
        """Enqueue a text-to-image graph, wait for it and download the image."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds

        model = await self._resolve_model(session, payload.get("model"), ssl)
        graph = self.build_graph(payload, model)
        body = {"batch": {"graph": graph, "runs": 1}, "prepend": False}

        async with session.post(
            self.get_queue_endpoint(), json=body, **request_kwargs(ssl, DEFAULT_REQUEST_TIMEOUT)
        ) as response:
            await raise_for_backend_status(response, self.name)
            enqueue_result = await response.json(content_type=None)

        item_id = await self._find_queue_item_id(session, enqueue_result, ssl, deadline)
        logging.info(f"InvokeAI graph enqueued as queue item {item_id}")
        item = await self._poll_queue_item(session, item_id, ssl, deadline, poll_interval)
        image_name = self._extract_output_image_name(item, _OUTPUT_NODE)
        return await self.fetch_image(session, image_name, ssl=ssl)
