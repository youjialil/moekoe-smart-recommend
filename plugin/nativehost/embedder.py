"""CLAP audio embedder for MoeKoe smart-recommend (M2).

Requires numpy + onnxruntime (onnxruntime-gpu for CUDA EP, with automatic CPU
fallback). Imported lazily by host.py only when embedding RPCs are used, so the
M0/M1 host stays usable with plain stdlib Python if the venv is missing.
"""

import hashlib
import importlib.util
import json
import os
import subprocess
import time

import numpy as np

from clap_features import SAMPLING_RATE, get_feature_extractor

MODEL_ID = "Xenova/clap-htsat-unfused"
MODEL_VERSION = "audio_model_fp32_v1"
MODEL_FILE = "audio_model.onnx"
EMBED_DIM = 512
MODEL_SHA256 = "a1c2b43c44f71e0fa841a4b86700886c199bf87699ea45632c4d831bc6c88957"
CLIP_SECONDS = 10
FFMPEG_TIMEOUT_S = 45


class EmbedError(Exception):
    pass


def model_path_for(model_dir):
    return os.path.join(model_dir, MODEL_FILE)


def check_runtime(model_dir, device="auto"):
    """Lightweight availability check (does not import numpy/onnxruntime)."""
    deps_ok = importlib.util.find_spec("numpy") is not None and importlib.util.find_spec("onnxruntime") is not None
    path = model_path_for(model_dir)
    model_present = os.path.isfile(path) and os.path.getsize(path) > 1_000_000
    has_ffmpeg = _which("ffmpeg") is not None
    return {
        "available": bool(deps_ok and model_present and has_ffmpeg),
        "deps_ok": bool(deps_ok),
        "model_present": bool(model_present),
        "model_path": path,
        "model_id": MODEL_ID,
        "model_version": MODEL_VERSION,
        "dim": EMBED_DIM,
        "device": device,
        "ffmpeg": bool(has_ffmpeg),
    }


def _which(binary):
    from shutil import which
    return which(binary)


def clip_start_seconds(duration_ms):
    """Mid-clip extraction point from Spike 3: ~40% into the track, 10 s window."""
    try:
        duration_s = float(duration_ms) / 1000.0 if duration_ms else 0.0
    except (TypeError, ValueError):
        duration_s = 0.0
    if duration_s <= 0:
        duration_s = 200.0
    start = max(0.0, min(duration_s - (CLIP_SECONDS + 0.5), duration_s * 0.4))
    return max(0.0, start)


def fetch_clip(url, duration_ms=None, timeout=FFMPEG_TIMEOUT_S):
    """Download 10 s 48 kHz mono clip via ffmpeg pipe (nothing persisted to disk)."""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        raise EmbedError("invalid audio url")
    start = clip_start_seconds(duration_ms)
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-ss", f"{start:.2f}", "-t", str(CLIP_SECONDS),
        "-i", url,
        "-ar", str(SAMPLING_RATE), "-ac", "1", "-f", "f32le", "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except FileNotFoundError:
        raise EmbedError("ffmpeg not found")
    except subprocess.TimeoutExpired:
        raise EmbedError("ffmpeg timeout")
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        raise EmbedError(f"ffmpeg rc={proc.returncode}: {err[-160:]}")
    samples = np.frombuffer(proc.stdout, dtype="<f4")
    if samples.size < SAMPLING_RATE:  # need at least 1 second of audio
        raise EmbedError(f"clip too short: {samples.size} samples")
    return samples.copy(), int(round(start * 1000))


class ClapEmbedder:
    def __init__(self, model_path, device="auto"):
        if not os.path.isfile(model_path):
            raise EmbedError(f"model not found: {model_path}")
        import onnxruntime as ort

        try:
            if hasattr(ort, "preload_dlls"):
                ort.preload_dlls()
        except Exception:
            pass

        so = ort.SessionOptions()
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self._ort = ort
        self.model_path = model_path
        requested = ["CPUExecutionProvider"] if device == "cpu" else ["CUDAExecutionProvider", "CPUExecutionProvider"]
        try:
            self.session = ort.InferenceSession(model_path, sess_options=so, providers=requested)
        except Exception as exc:
            if len(requested) > 1:
                self.session = ort.InferenceSession(model_path, sess_options=so, providers=["CPUExecutionProvider"])
            else:
                raise EmbedError(f"failed to load ONNX model: {exc}")
        active = self.session.get_providers()
        self.provider = "CUDA" if "CUDAExecutionProvider" in active else "CPU"
        self.active_providers = list(active)
        self.input_name = self.session.get_inputs()[0].name
        self._fe = get_feature_extractor()
        self.loaded_at = time.time()

    def info(self):
        return {
            "provider": self.provider,
            "active_providers": self.active_providers,
            "model_id": MODEL_ID,
            "model_version": MODEL_VERSION,
            "dim": EMBED_DIM,
            "model_path": self.model_path,
            "loaded": True,
        }

    def embed_waveforms(self, waveforms):
        if not waveforms:
            return np.zeros((0, EMBED_DIM), dtype=np.float32)
        feats = []
        for waveform in waveforms:
            features = self._fe.extract(waveform)  # (1001, 64) float32
            feats.append(features)
        inp = np.stack(feats, axis=0).reshape(len(feats), 1, 1001, 64).astype(np.float32)
        emb = self.session.run(None, {self.input_name: inp})[0]
        emb = np.asarray(emb, dtype=np.float32)
        norms = np.linalg.norm(emb, axis=1, keepdims=True)
        norms = np.maximum(norms, 1e-12)
        return (emb / norms).astype(np.float32)


def embedding_blob(vec):
    return np.asarray(vec, dtype="<f4").tobytes()


def embedding_from_blob(blob):
    return np.frombuffer(blob, dtype="<f4").astype(np.float32)


def metadata_hash(song):
    payload = json.dumps(
        {
            "title": song.get("title"),
            "artist": song.get("artist"),
            "album": song.get("album"),
            "duration_ms": song.get("duration_ms"),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]
