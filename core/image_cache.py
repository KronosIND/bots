"""
Content-Addressable Storage (CAS) for generated images.
Hashes prompts and parameters to serve cached images instantly.

All methods are synchronous and perform blocking disk IO; call them from
async code via ``asyncio.to_thread``.
"""

import hashlib
import json
import logging
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Optional, Dict, Any

logger = logging.getLogger(__name__)

class ImageCache:
    """Manages disk-based caching of generated images."""

    def __init__(self, cache_dir: str = "data/image_cache", max_files: int = 1000,
                 cleanup_every: int = 25):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.max_files = max_files
        self.cleanup_every = max(1, cleanup_every)
        self._saves_since_cleanup = 0
        self._cleanup_lock = threading.Lock()

    def _generate_hash(self, prompt: str, params: Dict[str, Any]) -> str:
        """Generate a SHA-256 hash based on prompt and generation parameters."""
        # Normalize prompt
        normalized_prompt = prompt.strip().lower()

        # Create a deterministic dictionary of inputs
        cache_key_data = {
            "prompt": normalized_prompt,
            "params": params
        }

        # Serialize with sorted keys for consistency
        key_str = json.dumps(cache_key_data, sort_keys=True, default=str)
        return hashlib.sha256(key_str.encode("utf-8")).hexdigest()

    def get_cached_image(self, prompt: str, params: Dict[str, Any]) -> Optional[Path]:
        """Return the path to a cached image if it exists.

        A hit refreshes the file's mtime so eviction is least-recently-used.
        """
        img_hash = self._generate_hash(prompt, params)
        cached_path = self.cache_dir / f"{img_hash}.png"

        try:
            os.utime(cached_path, None)
        except FileNotFoundError:
            return None
        except OSError as e:
            logger.debug(f"Could not refresh mtime for {cached_path.name}: {e}")
            if not cached_path.exists():
                return None

        logger.info(f"Image cache hit for prompt: '{prompt[:30]}...'")
        return cached_path

    def load_cached_image(self, prompt: str, params: Dict[str, Any]) -> Optional[Any]:
        """Return a fully loaded copy of a cached image, or None on a miss.

        The image data is read into memory and the file handle closed, so the
        returned PIL image does not keep the cache file open.
        """
        from PIL import Image

        cached_path = self.get_cached_image(prompt, params)
        if cached_path is None:
            return None
        try:
            with Image.open(cached_path) as img:
                img.load()
                return img.copy()
        except (OSError, ValueError) as e:
            logger.warning(f"Discarding unreadable cached image {cached_path.name}: {e}")
            try:
                cached_path.unlink()
            except OSError:
                pass
            return None

    def save_to_cache(self, source: Any, prompt: str, params: Dict[str, Any]) -> Path:
        """Save a newly generated image to the cache. Supports PIL Image or Path."""
        img_hash = self._generate_hash(prompt, params)
        cached_path = self.cache_dir / f"{img_hash}.png"
        tmp_path = cached_path.with_name(f"{cached_path.stem}.{threading.get_ident()}.tmp")

        try:
            if hasattr(source, "save"):
                source.save(tmp_path, format="PNG")
            else:
                shutil.copy2(source, tmp_path)
            os.replace(tmp_path, cached_path)
            logger.debug(f"Saved image to cache: {cached_path.name}")
        except Exception as e:
            logger.error(f"Failed to cache image: {e}")
            try:
                tmp_path.unlink()
            except OSError:
                pass

        self._saves_since_cleanup += 1
        if self._saves_since_cleanup >= self.cleanup_every:
            self._saves_since_cleanup = 0
            self._maybe_cleanup()

        return cached_path

    def _maybe_cleanup(self, max_files: Optional[int] = None):
        """Evict least-recently-used images beyond ``max_files``."""
        limit = self.max_files if max_files is None else max_files
        if not self._cleanup_lock.acquire(blocking=False):
            return
        try:
            entries = []
            for f in self.cache_dir.glob("*.png"):
                try:
                    entries.append((f.stat().st_mtime, f))
                except OSError:
                    continue

            stale_tmp_cutoff = time.time() - 3600
            for f in self.cache_dir.glob("*.tmp"):
                try:
                    if f.stat().st_mtime < stale_tmp_cutoff:
                        f.unlink()
                except OSError:
                    continue

            if len(entries) <= limit:
                return

            entries.sort(key=lambda e: e[0])
            deleted = 0
            for _, f in entries[:len(entries) - limit]:
                try:
                    f.unlink()
                    deleted += 1
                except FileNotFoundError:
                    continue
                except OSError as e:
                    logger.debug(f"Could not evict cached image {f.name}: {e}")
            if deleted:
                logger.info(f"Cleaned up {deleted} old images from cache.")
        except Exception as e:
            logger.error(f"Cache cleanup failed: {e}")
        finally:
            self._cleanup_lock.release()

# Global instance
image_cache = ImageCache()
