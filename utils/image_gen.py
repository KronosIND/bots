import asyncio
import io
import logging
import re

import aiohttp
import discord
from PIL import Image

from core.service_health import ServiceRegistry
from core.tracing import SpanStatus, get_tracer
from integrations.image_generation import (
	ImageBackendError,
	PromptFormatter,
	create_adapter_from_config,
)
from integrations.image_generation.base_adapter import (
	DEFAULT_GENERATION_TIMEOUT,
	decode_base64_image,
	request_kwargs,
)
from utils.rate_limiter import RateLimiterManager
from utils.sanitization import contains_prohibited_minor_content
from utils.ssl_config import SSLConfigManager
from utils.utility_functions import (
	generate_response,
)

tracer = get_tracer()
_rate_manager = RateLimiterManager()

REFUSAL_MESSAGE = "I can't help with that."
DEFAULT_UPLOAD_LIMIT_BYTES = 10 * 1024 * 1024
_UPLOAD_SAFETY_MARGIN_BYTES = 64 * 1024
_OPTIONS_TIMEOUT = 30.0
_MODEL_SWITCH_TIMEOUT = 120.0
_ERROR_PROMPT_PREFIXES = (
	"⚠️ openclaw gateway error",
	"❌ connection to openclaw failed",
	"i can't talk right now",
	"i'm currently experiencing high load",
)


class ProhibitedContentError(ValueError):
	"""Raised when an image prompt is refused by the child-safety filter."""


async def _safe_edit(draw_msg, **kwargs):
	"""Edit the status message, logging instead of raising on Discord errors."""
	try:
		await draw_msg.edit(**kwargs)
	except discord.HTTPException as e:
		logging.warning(f"Could not edit image status message: {e}")


def _image_rate_limit(config):
	"""Return the per-user image generation rate limit (requests per minute)."""
	limit = getattr(getattr(config, 'sd', None), 'rate_limit_per_minute', None)
	if limit is None:
		limit = config.get('SDRateLimit', 3)
	return limit


async def handle_image_generation(config, message, user_message_histories, bot, draw_msg):
	user_id = message.author.id
	try:
		channel = message.channel

		sd_health = ServiceRegistry.get("sd_backend")
		if not sd_health.is_available:
			wait = sd_health.wait_seconds()
			await _safe_edit(
				draw_msg,
				content=f"Image generation is temporarily unavailable. Please try again in ~{wait:.0f}s."
			)
			logging.warning("SD backend unavailable, skipping image generation")
			return

		bot_name = config["Name"]
		user_prompt, upscale = extract_user_prompt(message.content, bot_name)
		if contains_prohibited_minor_content(message.content) or contains_prohibited_minor_content(user_prompt):
			logging.warning(f"Refused prohibited image request from user {user_id}")
			await _safe_edit(draw_msg, content=REFUSAL_MESSAGE)
			return

		is_power_user = hasattr(config, 'is_power_user') and config.is_power_user(user_id)
		if not is_power_user:
			rate_limit = _image_rate_limit(config)
			bucket = _rate_manager.get_user_limiter(user_id, rate_limit)
			if not bucket.consume(1):
				wait = _rate_manager.wait_seconds_for_user(user_id, rate_limit)
				await _safe_edit(
					draw_msg,
					content=f"You're generating images too quickly. Please try again in ~{wait:.0f}s."
				)
				logging.info(f"Image rate-limited for user {user_id}")
				return

		async with channel.typing():
			logging.info(f"Running image generation for message: {message.content}")
			prompt, upscale, additional_instructions = parse_prompt(message.content, bot_name, config)
			logging.debug("Parsed prompt in handle_image_generation: %s", prompt)

			sd_model_checkpoint = await check_current_model(config, message, draw_msg)
			if not sd_model_checkpoint:
				await _safe_edit(draw_msg, content="I couldn't reach the image backend. Please try again later.")
				logging.error("Model check failed. Skipping image generation.")
				return

			openai_response = await generate_openai_response(
				config, user_id, user_message_histories, message, prompt, upscale, additional_instructions
			)
			final_prompt = normalize_generated_prompt(openai_response)
			caption = None
			if is_error_prompt(final_prompt):
				logging.warning("Prompt expansion failed; falling back to the raw user prompt")
				final_prompt = user_prompt
				try:
					await channel.send("Your image request has been sent without additional processing.")
				except discord.HTTPException as e:
					logging.warning(f"Could not send fallback notice: {e}")
			else:
				caption = _first_chunk(openai_response)

			if not final_prompt:
				await _safe_edit(draw_msg, content="Please tell me what you'd like me to draw.")
				return

			if contains_prohibited_minor_content(final_prompt):
				logging.warning(f"Refused prohibited expanded image prompt for user {user_id}")
				await _safe_edit(draw_msg, content=REFUSAL_MESSAGE)
				return

			image = await generate_image(config, final_prompt, upscale)
			await send_image_response(message, image, caption, draw_msg)
	except ProhibitedContentError:
		logging.warning(f"Refused prohibited image prompt for user {user_id}")
		await _safe_edit(draw_msg, content=REFUSAL_MESSAGE)
	except Exception as e:
		logging.exception(f"An error occurred during image generation: {e}")
		await _safe_edit(draw_msg, content="I'm sorry, I was not able to do that for you. Please try again")


def extract_user_prompt(text, bot_name):
	"""Strip the command prefix, ``--upscale`` flag and bot name from a request.

	Returns:
		Tuple of (user_prompt, upscale)
	"""
	prompt = re.sub(r'^\s*!(?:draw|send)\b\s*', '', text or "", flags=re.IGNORECASE)
	upscale = "--upscale" in prompt
	prompt = prompt.replace("--upscale", "").strip()
	if bot_name:
		prompt = re.sub(rf'\b{re.escape(bot_name)}\b', '', prompt, flags=re.IGNORECASE).strip()
	return prompt, upscale


def parse_prompt(prompt, bot_name, config):
	upscale = False
	try:
		logging.debug("Original Prompt: %s", prompt)
		prompt, upscale = extract_user_prompt(prompt, bot_name)
		logging.debug("Prompt after removing bot's name: %s", prompt)

		sd_instruction = config.get("SDOpenAI", "")
		if sd_instruction:
			prompt = sd_instruction + prompt

		logging.info("Prompt parsed successfully.")
		return prompt, upscale, []
	except Exception as e:
		logging.error("An error occurred during prompt parsing: " + str(e))
		return "", upscale, []


async def generate_openai_response(config, user_id, user_message_histories, message, prompt, upscale, additional_instructions):
	"""Ask the LLM to expand the user's request into an SD prompt.

	Returns:
		The response chunks, or None if expansion failed.
	"""
	try:
		display_name = message.author.display_name if message else str(user_id)
		response = await generate_response(
			config, user_id, display_name, user_message_histories, message,
			additional_instructions=additional_instructions, prompt=prompt
		)
		logging.debug("Prompt expansion response: %s", response)
		return response
	except Exception as e:
		logging.error("An error occurred during OpenAI response generation in generate_openai_response: " + str(e))
		return None


def _first_chunk(response):
	if not response:
		return None
	if isinstance(response, str):
		return response
	if isinstance(response, list):
		return str(response[0]) if response[0] is not None else None
	return str(response)


def normalize_generated_prompt(response):
	"""Normalize LLM prompt output into a single prompt string."""
	if response is None:
		return None

	if isinstance(response, str):
		return response.strip()

	if isinstance(response, list):
		parts = [str(part).strip() for part in response if part is not None and str(part).strip()]
		return " ".join(parts).strip()

	return str(response).strip()


def is_error_prompt(prompt_text):
	"""Return True when a generated prompt is missing or clearly an upstream error message."""
	if not prompt_text:
		return True

	return prompt_text.lower().startswith(_ERROR_PROMPT_PREFIXES)


async def generate_image(config, prompt, upscale):
	try:
		normalized_prompt = normalize_generated_prompt(prompt)
		if is_error_prompt(normalized_prompt):
			raise ValueError(f"Invalid SD prompt generated: {normalized_prompt}")

		image = await stable_diffusion_generate_image(config, normalized_prompt, upscale=upscale)
		if image is None:
			raise ValueError("Failed to generate image in generate_image.")
		logging.info("Image generated successfully in generate_image.")
		return image
	except Exception as e:
		logging.error("An error occurred during image generation in generate_image: " + str(e))
		raise


def _upload_limit_bytes(message):
	guild = getattr(message, "guild", None)
	limit = getattr(guild, "filesize_limit", None) or DEFAULT_UPLOAD_LIMIT_BYTES
	return max(1024 * 1024, limit - _UPLOAD_SAFETY_MARGIN_BYTES)


def encode_image_for_upload(image, max_bytes):
	"""Encode an image so it fits under ``max_bytes``.

	Tries PNG first, then progressively smaller JPEGs.

	Returns:
		Tuple of (bytes, filename)

	Raises:
		ValueError: If the image cannot be made small enough.
	"""
	buf = io.BytesIO()
	image.save(buf, format='PNG')
	if buf.tell() <= max_bytes:
		return buf.getvalue(), 'output.png'

	rgb = image.convert('RGB')
	for scale in (1.0, 0.75, 0.5, 0.35, 0.25):
		candidate = rgb
		if scale != 1.0:
			size = (max(1, int(rgb.width * scale)), max(1, int(rgb.height * scale)))
			candidate = rgb.resize(size, Image.Resampling.LANCZOS)
		buf = io.BytesIO()
		candidate.save(buf, format='JPEG', quality=90, optimize=True)
		if buf.tell() <= max_bytes:
			logging.info(f"Image re-encoded as JPEG at scale {scale} to fit upload limit")
			return buf.getvalue(), 'output.jpg'

	raise ValueError("Generated image is too large to upload to Discord")


async def send_image_response(message, image, openai_response, draw_msg, prompt=""):
	try:
		if image is None:
			raise ValueError("Image object is NoneType in send_image_response.")

		data, filename = await asyncio.to_thread(encode_image_for_upload, image, _upload_limit_bytes(message))
		file = discord.File(io.BytesIO(data), filename=filename)

		caption = _first_chunk(openai_response)
		await draw_msg.edit(content=caption[:2000] if caption else None, attachments=[file])
		logging.info("Image response sent successfully in send_image_response.")
	except Exception as e:
		logging.error("An error occurred during sending image response in send_image_response: " + str(e))
		raise


async def _load_cached_image(prompt, cache_params):
	from core.image_cache import image_cache

	cached_path = await asyncio.to_thread(image_cache.get_cached_image, prompt, cache_params)
	if not cached_path:
		return None

	def _load():
		with Image.open(cached_path) as im:
			im.load()
			return im.copy()

	try:
		return await asyncio.to_thread(_load)
	except (OSError, ValueError) as e:
		logging.warning(f"Ignoring unreadable cached image {cached_path}: {e}")
		return None


async def _save_cached_image(image, prompt, cache_params):
	from core.image_cache import image_cache

	try:
		await asyncio.to_thread(image_cache.save_to_cache, image, prompt, cache_params)
	except Exception as e:
		logging.warning(f"Failed to cache generated image: {e}")


async def _generate_with_backend(adapter, json_payload):
	"""Run the backend request, recording health and tracing for it."""
	sd_health = ServiceRegistry.get("sd_backend")
	span_id = tracer.start_span("sd_backend_request", "image_gen", attributes={"backend": adapter.name})
	status, error = SpanStatus.SUCCESS, None
	try:
		ssl_context = SSLConfigManager.get_ssl_context(adapter.get_base_url())
		logging.info(f"JSON Payload complete, Making API Call to {adapter.name} backend.")
		async with aiohttp.ClientSession() as session:
			image = await adapter.generate_image(
				session, json_payload, ssl=ssl_context, timeout_seconds=DEFAULT_GENERATION_TIMEOUT
			)
		if image is None:
			raise ImageBackendError(f"{adapter.name} returned no image")
		sd_health.mark_success()
		return image
	except Exception as e:
		status, error = SpanStatus.ERROR, str(e)
		sd_health.mark_failure(str(e))
		raise
	finally:
		tracer.end_span(span_id, status, error)


async def stable_diffusion_generate_image(config, prompt, upscale, seed=None):
	"""
	Generate image using the configured backend with tracing.

	Supports Automatic1111, ComfyUI, and InvokeAI backends. Results are cached
	only when ``seed`` is a fixed non-negative value, since otherwise the
	backend output is not reproducible.

	Raises:
		ProhibitedContentError: If the prompt is refused by the safety filter.
	"""
	if contains_prohibited_minor_content(prompt if isinstance(prompt, str) else str(prompt)):
		raise ProhibitedContentError("Prompt refused by safety filter")

	span_id = tracer.start_span("sd_generate_image", "image_gen",
	                            attributes={"backend": config.get("SDBackend", "unknown"),
	                                       "upscale": upscale})
	status, error = SpanStatus.SUCCESS, None
	try:
		adapter = create_adapter_from_config(config)
		tracer.add_attribute("actual_backend", adapter.name)

		formatter = PromptFormatter(adapter)
		format_kwargs = {"seed": seed} if seed is not None else {}
		json_payload = formatter.format_prompt(prompt, upscale=upscale, **format_kwargs)
		if not json_payload:
			raise ValueError("Failed to prepare JSON payload")

		cache_params = None
		if seed is not None and seed >= 0:
			cache_params = adapter.get_cache_params(json_payload)

		image = None
		if cache_params is not None:
			image = await _load_cached_image(prompt, cache_params)
			if image is not None:
				tracer.add_event("cache_hit")

		if image is None:
			image = await _generate_with_backend(adapter, json_payload)
			if cache_params is not None:
				await _save_cached_image(image, prompt, cache_params)

		tracer.add_event("image_generated", {"width": image.width, "height": image.height})
		return image

	except Exception as e:
		status, error = SpanStatus.ERROR, str(e)
		logging.error("An error occurred during image generation in stable_diffusion_generate_image: " + str(e))
		raise
	finally:
		tracer.end_span(span_id, status, error)


async def make_api_call_with_adapter(adapter, config, json_payload):
	"""
	Make API call using the adapter's endpoint configuration.
	
	Args:
		adapter: The image generation adapter
		config: Configuration dictionary
		json_payload: The payload to send
		
	Returns:
		API response dictionary or None on error
	"""
	try:
		async with aiohttp.ClientSession() as session:
			url = adapter.get_generation_endpoint()
			ssl_context = SSLConfigManager.get_ssl_context(url)

			async with session.post(
				url=url, json=json_payload, **request_kwargs(ssl_context, DEFAULT_GENERATION_TIMEOUT)
			) as response:
				response.raise_for_status()
				return await response.json()
	except (aiohttp.ClientError, asyncio.TimeoutError) as e:
		logging.error(f"HTTP error occurred: {e}")
		return None
	except Exception as e:
		logging.error(f"An error occurred: {e}")
		return None


async def fetch_options(config, adapter=None):
	"""
	Fetch options from the configured backend.
	
	Args:
		config: Configuration dictionary
		adapter: Optional pre-built adapter
		
	Returns:
		Options dictionary from the backend
	"""
	url = None
	try:
		adapter = adapter or create_adapter_from_config(config)
		url = adapter.get_options_endpoint()
		ssl_context = SSLConfigManager.get_ssl_context(url)

		async with aiohttp.ClientSession() as session:
			async with session.get(url, **request_kwargs(ssl_context, _OPTIONS_TIMEOUT)) as response:
				response.raise_for_status()
				options = await response.json()
				logging.info(f"Options fetched successfully from {adapter.name} backend.")
				return options
	except (aiohttp.ClientError, asyncio.TimeoutError) as e:
		logging.error(f"HTTP error occurred: {e}, url={url}")
		raise
	except Exception as e:
		logging.error(f"An error occurred while fetching options: {e}")
		raise


async def check_current_model(config, message, draw_msg):
	"""
	Check the current model and switch if necessary.
	
	Args:
		config: Configuration dictionary
		message: Discord message object
		draw_msg: Message to edit for status updates
		
	Returns:
		Tuple of (current_model, configured_model), or None if the backend
		could not be queried or the model switch failed
	"""
	configured_model_checkpoint = config.get("SDmodel")
	try:
		adapter = create_adapter_from_config(config)

		json_payload = adapter.create_model_switch_payload(configured_model_checkpoint or "")
		if not json_payload:
			logging.info(f"{adapter.name} backend has no global model state - skipping model check")
			return configured_model_checkpoint, configured_model_checkpoint

		options = await fetch_options(config, adapter)
		sd_model_checkpoint = adapter.parse_current_model(options)

		if sd_model_checkpoint is None:
			logging.warning("Could not parse current model from options")
			return configured_model_checkpoint, configured_model_checkpoint

		if not configured_model_checkpoint or adapter.models_match(sd_model_checkpoint, configured_model_checkpoint):
			logging.info("Loaded model matches configured model.")
			return sd_model_checkpoint, configured_model_checkpoint or sd_model_checkpoint

		logging.warning(
			f"Loaded model '{sd_model_checkpoint}' does not match configured model "
			f"'{configured_model_checkpoint}'."
		)
		if message and draw_msg is not None:
			if isinstance(message.channel, discord.DMChannel):
				note = "Please wait, switching models..."
			else:
				note = "It may take me a bit of time to do that. Please be patient"
			await _safe_edit(draw_msg, content=f"{draw_msg.content or ''}\n{note}"[:2000])

		async with aiohttp.ClientSession() as session:
			ssl_context = SSLConfigManager.get_ssl_context(adapter.get_base_url())
			async with session.post(
				url=adapter.get_options_endpoint(),
				json=json_payload,
				**request_kwargs(ssl_context, _MODEL_SWITCH_TIMEOUT)
			) as response:
				response.raise_for_status()
				logging.info(f"Model loaded successfully on {adapter.name} backend.")

		return configured_model_checkpoint, configured_model_checkpoint

	except Exception as e:
		logging.error(f"An error occurred in check_current_model: {e}")
		ServiceRegistry.get("sd_backend").mark_failure(str(e))
		return None


async def check_models(config):
	"""
	Check available models from the configured backend.
	
	Args:
		config: Configuration dictionary
		
	Returns:
		List of available model names
	"""
	adapter = create_adapter_from_config(config)

	async def fetch_models():
		async with aiohttp.ClientSession() as session:
			refresh_url = adapter.get_refresh_models_endpoint()
			if refresh_url:
				try:
					ssl_context = SSLConfigManager.get_ssl_context(refresh_url)
					async with session.post(refresh_url, **request_kwargs(ssl_context, _OPTIONS_TIMEOUT)) as response:
						response.raise_for_status()
						logging.info("Refreshed checkpoints")
				except Exception as e:
					logging.warning(f"Could not refresh checkpoints: {e}")

			url = adapter.get_models_endpoint()
			ssl_context = SSLConfigManager.get_ssl_context(url)
			async with session.get(url, **request_kwargs(ssl_context, _OPTIONS_TIMEOUT)) as response:
				response.raise_for_status()
				available_models_data = await response.json()
				logging.info("Models fetched successfully.")
				return available_models_data

	try:
		available_models_data = await fetch_models()
		available_models = adapter.parse_models_list(available_models_data)
		return available_models
	except Exception as e:
		error_message = f"An error occurred while checking available models: {str(e)}"
		logging.error(error_message)
		raise RuntimeError(error_message) from e


async def print_available_models(config,message):
	available_models = await check_models(config)
	if available_models:
		models_available = "\n".join(available_models)
		await message.channel.send(f"Here are the available models:\n{models_available}"[:2000])
	else:
		await message.channel.send("Sorry there are no models available.")


# Legacy function - kept for backward compatibility
# Use PromptFormatter.format_prompt() instead for new code
def prepare_json_payload(config, prompt, upscale):
	"""
	Prepare JSON payload for image generation (legacy function).
	
	This function is kept for backward compatibility.
	New code should use PromptFormatter.format_prompt() instead.
	
	Args:
		config: Configuration dictionary
		prompt: The image generation prompt
		upscale: Whether to enable upscaling
		
	Returns:
		Dictionary containing the API payload
	"""
	try:
		adapter = create_adapter_from_config(config)
		formatter = PromptFormatter(adapter)

		return formatter.format_prompt(prompt, upscale=upscale)
	except Exception as e:
		error_message = f"An error occurred while preparing JSON payload: {str(e)}"
		logging.error(error_message)
		raise RuntimeError(error_message) from e


# Legacy function - kept for backward compatibility
# Use make_api_call_with_adapter() instead for new code
async def make_api_call(config, json_payload):
	"""
	Make API call to generate image (legacy function).
	
	This function is kept for backward compatibility.
	New code should use make_api_call_with_adapter() instead.
	
	Args:
		config: Configuration dictionary
		json_payload: The payload to send
		
	Returns:
		API response dictionary or None on error
	"""
	try:
		adapter = create_adapter_from_config(config)
		return await make_api_call_with_adapter(adapter, config, json_payload)
	except Exception as e:
		logging.error(f"An error occurred in make_api_call: {e}")
		return None


def process_response(response, adapter=None):
	"""
	Process API response and extract image.
	
	Args:
		response: API response dictionary
		adapter: Optional adapter instance. If not provided, attempts
			to auto-detect the response format.
		
	Returns:
		PIL Image object or None on error
	"""
	try:
		if adapter is not None:
			return adapter.process_response(response)

		if "images" in response and isinstance(response["images"], list) and response["images"]:
			image = decode_base64_image(response["images"][0])
			logging.debug("Image processed successfully (base64 format).")
			return image
		elif "prompt_id" in response:
			logging.warning("ComfyUI response detected but separate image fetching required. Use ComfyUIAdapter.generate_image().")
			return None
		elif "image" in response:
			image = decode_base64_image(response["image"])
			logging.debug("Image processed successfully (direct base64 format).")
			return image
		else:
			logging.error(f"Unknown response format: {response.keys()}")
			return None
	except Exception as e:
		logging.error("An error occurred while processing API response in process_response: " + str(e))
		return None


# Check if image is generated
def image_generated(image):
	try:
		return image.size[0] > 0 and image.size[1] > 0
	except Exception as e:
		logging.error("An error occurred during image generation in image_generated: " + str(e))
		return False

async def send_message_in_thread(thread, content):
	try:
		await thread.send(content)
	except Exception as e:
		logging.error("An error occurred while sending message in thread: " + str(e))
