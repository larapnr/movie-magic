"""Text embeddings for the Taste map.

Default model: all-MiniLM-L6-v2 (384 dimensions), the quantized ONNX export from
Hugging Face (Xenova/all-MiniLM-L6-v2, about 23 MB), run on the CPU with onnxruntime.
It is downloaded once on first use; no API key is needed.

If the model can't be loaded (no network, onnxruntime missing) a hashing embedder is used
instead, so the feature still answers. It only matches shared words, so it is a fallback,
not a substitute. Set EMBEDDING_MODEL=hashing to force it (the tests do).

embed_texts() caches every vector by (model, text) in memory and on disk.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time

import numpy as np

from ..config import settings
from .disk_cache import get_disk_cache

log = logging.getLogger(__name__)

MINILM_REPO = "Xenova/all-MiniLM-L6-v2"
RETRY_MODEL_AFTER = 600  # seconds before trying the real model again after a failed load


def _normalize(m: np.ndarray) -> np.ndarray:
    m = np.asarray(m, dtype=np.float32)
    return m / np.clip(np.linalg.norm(m, axis=-1, keepdims=True), 1e-9, None)


class HashingEmbedder:
    """Signed feature hashing of words and word pairs. Deterministic, no downloads."""

    name = "hashing"
    dim = 256
    _stop = {"a", "an", "the", "of", "and", "or", "in", "on", "to", "with", "for", "by", "at", "from", "his", "her",
             "their", "is", "are", "who", "that", "this", "as", "into", "its", "it", "be", "after", "when"}

    def _features(self, text: str) -> list[str]:
        words = []
        for w in re.findall(r"[a-z0-9]+", text.lower()):
            if w in self._stop or len(w) < 2:
                continue
            words.append(w[:-1] if len(w) > 3 and w.endswith("s") else w)
        return words + [f"{a}_{b}" for a, b in zip(words, words[1:])]

    def embed(self, texts: list[str]) -> np.ndarray:
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, text in enumerate(texts):
            for f in self._features(text):
                h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "little")
                out[i, h % self.dim] += 1.0 if (h >> 63) & 1 else -1.0
        return _normalize(out)


def download_model() -> tuple[str, str]:
    """Paths of the ONNX model and tokenizer, downloading them once (HF_HOME picks the folder).

    The build step runs this (python -m app.services.embeddings) so the files ship with the
    deploy and the first request doesn't wait for a download.
    """
    from huggingface_hub import hf_hub_download

    token = settings.hf_token.strip() or None
    model_path = hf_hub_download(MINILM_REPO, "onnx/model_quantized.onnx", token=token)
    tokenizer_path = hf_hub_download(MINILM_REPO, "tokenizer.json", token=token)
    return model_path, tokenizer_path


class MiniLMEmbedder:
    """all-MiniLM-L6-v2 sentence embeddings: mean pooling over tokens, then L2 normalisation."""

    name = "all-MiniLM-L6-v2"
    dim = 384

    def __init__(self):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        model_path, tokenizer_path = download_model()

        self._tokenizer = Tokenizer.from_file(tokenizer_path)
        self._tokenizer.enable_truncation(max_length=256)
        self._tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
        options = ort.SessionOptions()
        # One thread: small hosted CPUs (Render free is ~0.1 core) only get throttled by more.
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self._session = ort.InferenceSession(model_path, sess_options=options, providers=["CPUExecutionProvider"])
        self._inputs = {i.name for i in self._session.get_inputs()}
        self._lock = threading.Lock()

    def embed(self, texts: list[str]) -> np.ndarray:
        # Sort by length so short tags aren't padded to the length of long plots.
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for start in range(0, len(order), 32):
            idx = order[start:start + 32]
            encoded = self._tokenizer.encode_batch([texts[i] for i in idx])
            ids = np.array([e.ids for e in encoded], dtype=np.int64)
            mask = np.array([e.attention_mask for e in encoded], dtype=np.int64)
            feed = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self._inputs:
                feed["token_type_ids"] = np.zeros_like(ids)
            with self._lock:
                hidden = self._session.run(None, feed)[0]
            weights = mask[..., None].astype(np.float32)
            out[idx] = (hidden * weights).sum(axis=1) / np.clip(weights.sum(axis=1), 1e-9, None)
        return _normalize(out)


_lock = threading.Lock()
_embedder = None
_failed_at = 0.0


def get_embedder():
    """The configured embedder, falling back to hashing (and retrying the model later) if it can't load."""
    global _embedder, _failed_at
    with _lock:
        wants_model = settings.embedding_model.strip().lower() not in ("hashing", "lexical")
        retry = isinstance(_embedder, HashingEmbedder) and wants_model and time.time() - _failed_at > RETRY_MODEL_AFTER
        if _embedder is None or retry:
            if not wants_model:
                _embedder = HashingEmbedder()
            else:
                try:
                    _embedder = MiniLMEmbedder()
                except Exception as exc:  # noqa: BLE001 - any load failure means "use the fallback"
                    log.warning("Embedding model unavailable, using hashing fallback: %s", exc)
                    _embedder = HashingEmbedder()
                    _failed_at = time.time()
        return _embedder


def reset_embedder() -> None:
    global _embedder
    with _lock:
        _embedder = None


def _key(model: str, text: str) -> str:
    return hashlib.sha1(f"{model}\n{text}".encode()).hexdigest()


def embed_texts(texts: list[str]) -> tuple[np.ndarray, str]:
    """Unit vectors for texts (cached), plus the name of the model that made them."""
    embedder = get_embedder()
    if not texts:
        return np.zeros((0, embedder.dim), dtype=np.float32), embedder.name
    cache = get_disk_cache()
    keys = [_key(embedder.name, t) for t in texts]
    found = cache.get_vectors(keys)
    missing = list(dict.fromkeys(t for t, k in zip(texts, keys) if k not in found))
    if missing:
        fresh = {_key(embedder.name, t): v for t, v in zip(missing, embedder.embed(missing))}
        cache.put_vectors(fresh)
        found.update(fresh)
    return np.stack([found[k] for k in keys]), embedder.name


if __name__ == "__main__":
    for path in download_model():
        print("cached", path)
