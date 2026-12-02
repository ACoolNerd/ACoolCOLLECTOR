"""Card image embeddings.

SigLIP (google/siglip-base-patch16-224) is lazy-loaded on first use so server startup stays instant.
If the model can't be loaded (no cached weights, no network, CPU-constrained CI) or VISION_MODE=fallback,
a deterministic embedding is used instead: the image resized to 16x16 RGB = 768 values, mean-centred
and L2-normalized. It is not semantic, but identical/near-identical photos still land on the same vector,
which keeps the pgvector pipeline fully exercisable offline.
"""

from __future__ import annotations

import io
import logging
import threading
from typing import Any

import numpy as np
from PIL import Image

from app.config import get_settings
from app.models import EMBEDDING_DIM

log = logging.getLogger(__name__)

_lock = threading.Lock()
_model: Any = None
_processor: Any = None
_load_failed = False


def _l2(vec: np.ndarray) -> list[float]:
    vec = vec.astype(np.float32).reshape(-1)
    norm = float(np.linalg.norm(vec))
    if norm == 0:
        vec = np.ones_like(vec)
        norm = float(np.linalg.norm(vec))
    return (vec / norm).tolist()


def fallback_embedding(image: Image.Image) -> list[float]:
    arr = np.asarray(image.convert("RGB").resize((16, 16), Image.Resampling.BILINEAR), dtype=np.float32) / 255.0
    flat = arr.reshape(-1)  # 16*16*3 == 768
    assert flat.shape[0] == EMBEDDING_DIM
    return _l2(flat - flat.mean())


def _load_siglip() -> bool:
    global _model, _processor, _load_failed
    if _model is not None:
        return True
    if _load_failed:
        return False
    with _lock:
        if _model is not None:
            return True
        try:
            import torch  # noqa: F401
            from transformers import AutoModel, AutoProcessor

            model_id = get_settings().siglip_model_id
            _processor = AutoProcessor.from_pretrained(model_id)
            _model = AutoModel.from_pretrained(model_id).eval()
            log.info("Loaded vision model %s", model_id)
            return True
        except Exception as exc:  # noqa: BLE001
            _load_failed = True
            log.warning("SigLIP unavailable (%s); using deterministic fallback embeddings", exc)
            return False


def active_backend() -> str:
    mode = get_settings().vision_mode
    if mode == "fallback":
        return "fallback"
    if _model is not None:
        return "siglip"
    return "fallback" if _load_failed else f"{mode}(lazy)"


def get_image_embedding(image_bytes: bytes) -> list[float]:
    """Return an L2-normalized 768-dim embedding for an image (RGB-converted)."""
    image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    mode = get_settings().vision_mode
    if mode != "fallback" and _load_siglip():
        import torch

        with torch.inference_mode():
            inputs = _processor(images=image, return_tensors="pt")
            out = _model.get_image_features(**inputs)
            feats = out if isinstance(out, torch.Tensor) else getattr(out, "pooler_output", out[0])
        return _l2(feats[0].cpu().numpy())
    if mode == "siglip":
        raise RuntimeError("VISION_MODE=siglip but the SigLIP model could not be loaded")
    return fallback_embedding(image)
