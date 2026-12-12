from __future__ import annotations

import gc
import io
import itertools
import json
import os
import re
import threading
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Callable, Iterable, Optional

import av
import numpy as np
from docx import Document
from docx.shared import Pt, RGBColor
from faster_whisper import WhisperModel
from faster_whisper.utils import _MODELS
from faster_whisper.vad import VadOptions, get_speech_timestamps
from huggingface_hub import scan_cache_dir, try_to_load_from_cache

from vulkan_backend import (
    detect_vulkan_devices,
    discover_vulkan_models,
    ensure_vulkan_runtime,
    get_vulkan_model_display_name,
    is_vulkan_model_cached,
    is_vulkan_runtime_ready,
    resolve_vulkan_model_path,
    run_vulkan_chunk,
)

SUPPORTED_AUDIO_EXTENSIONS = {
    ".mp3", ".wav", ".wave", ".ogg", ".oga", ".opus", ".m4a", ".m4b", ".m4p",
    ".aac", ".adts", ".flac", ".wma", ".amr", ".awb", ".aiff", ".aif", ".aifc",
    ".ac3", ".eac3", ".dts", ".mp2", ".mpa", ".caf", ".mka", ".weba", ".spx",
    ".wv", ".ape", ".3ga", ".au", ".snd", ".voc",
}
SUPPORTED_VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".avi", ".mov", ".webm", ".mpeg", ".mpg", ".m4v", ".ts", ".3gp", ".flv", ".wmv", ".vob", ".ogv"
}
SUPPORTED_MEDIA_EXTENSIONS = SUPPORTED_AUDIO_EXTENSIONS | SUPPORTED_VIDEO_EXTENSIONS
NON_MEDIA_EXTENSIONS = {
    ".txt", ".doc", ".docx", ".pdf", ".rtf", ".odt", ".md", ".csv", ".json", ".xml",
    ".html", ".htm", ".xls", ".xlsx", ".ppt", ".pptx", ".srt", ".vtt",
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".svg", ".ico", ".tiff",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".exe", ".dll", ".msi", ".bat", ".py", ".js",
}


def is_allowed_media_extension(ext: str) -> bool:
    """Allow all known audio/video extensions and unknown containers, blocking non-media docs."""
    low = (ext or "").lower()
    if low in SUPPORTED_MEDIA_EXTENSIONS:
        return True
    if not low or low in NON_MEDIA_EXTENSIONS:
        return False
    return True

MODEL_CATALOG = [
    {
        "id": "large-v3-turbo",
        "label": "Large v3 Turbo — быстрая и точная",
        "size": "~1.6 ГБ",
        "priority": 100,
        "description": "Максимальная точность распознавания при высокой скорости",
    },
    {
        "id": "large-v3",
        "label": "Large v3 — максимальное качество",
        "size": "~3.1 ГБ",
        "priority": 95,
        "description": "Флагманская модель для сложной речи и акцентов",
    },
    {
        "id": "large-v2",
        "label": "Large v2 — высокая стабильность",
        "size": "~3.0 ГБ",
        "priority": 90,
        "description": "Проверенная крупная модель для многоязычной речи",
    },
    {
        "id": "medium",
        "label": "Medium — высокая точность",
        "size": "~1.5 ГБ",
        "priority": 70,
        "description": "Высокая точность для терминов, лекций и шума",
    },
    {
        "id": "small",
        "label": "Small — сбалансированная",
        "size": "~465 МБ",
        "priority": 50,
        "description": "Отличный баланс скорости и точности для русского и английского",
    },
    {
        "id": "base",
        "label": "Base — быстрая",
        "size": "~145 МБ",
        "priority": 30,
        "description": "Быстрая обработка коротких голосовых и простых записей",
    },
    {
        "id": "tiny",
        "label": "Tiny — максимально быстрая",
        "size": "~75 МБ",
        "priority": 15,
        "description": "Быстрое черновое распознавание для чистой речи",
    },
]

LANGUAGE_OPTIONS = [
    {"code": "auto", "label": "Автоопределение"},
    {"code": "ru", "label": "Русский"},
    {"code": "en", "label": "English"},
    {"code": "uk", "label": "Українська"},
    {"code": "be", "label": "Беларуская"},
    {"code": "kk", "label": "Қазақша"},
    {"code": "de", "label": "Deutsch"},
    {"code": "fr", "label": "Français"},
    {"code": "es", "label": "Español"},
    {"code": "it", "label": "Italiano"},
    {"code": "pt", "label": "Português"},
    {"code": "pl", "label": "Polski"},
    {"code": "tr", "label": "Türkçe"},
    {"code": "zh", "label": "中文"},
    {"code": "ja", "label": "日本語"},
    {"code": "ko", "label": "한국어"},
]


@dataclass
class TranscriptSegment:
    id: int
    start: float
    end: float
    text: str


@dataclass
class MediaInfo:
    duration: float
    has_audio: bool
    has_video: bool
    media_type: str  # "audio" or "video"


def format_timestamp(seconds: float, always_hours: bool = False) -> str:
    """Format seconds as MM:SS or HH:MM:SS."""
    total_seconds = max(0, int(round(seconds)))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0 or always_hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_srt_timestamp(seconds: float) -> str:
    """Format seconds as HH:MM:SS,mmm for SubRip (.srt) files."""
    total_ms = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def sanitize_filename(name: str) -> str:
    """Remove Windows-illegal filename characters while preserving Unicode text."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return cleaned or "transcript"


def _format_size_human(num_bytes: int) -> str:
    if num_bytes <= 0:
        return ""
    if num_bytes >= 1024 ** 3:
        return f"{num_bytes / (1024 ** 3):.2f} ГБ"
    return f"{max(1, round(num_bytes / (1024 ** 2)))} МБ"


def is_whisper_ct2_dir(folder: str | Path) -> bool:
    """Return True if folder contains a valid CTranslate2 Whisper model."""
    d = Path(folder)
    if not d.is_dir():
        return False
    if not (d / "model.bin").is_file() or not (d / "config.json").is_file():
        return False
    has_vocab = (
        (d / "tokenizer.json").is_file()
        or (d / "vocabulary.txt").is_file()
        or (d / "vocabulary.json").is_file()
    )
    if not has_vocab:
        return False
    try:
        cfg = json.loads((d / "config.json").read_text(encoding="utf-8"))
        return isinstance(cfg, dict) and any(
            k in cfg for k in ("lang_ids", "suppress_ids", "alignment_heads")
        )
    except Exception:
        return False


def _dir_size_bytes(folder: Path) -> int:
    total = 0
    try:
        for item in folder.iterdir():
            if item.is_file():
                total += item.stat().st_size
    except OSError:
        pass
    return total


def _infer_model_priority(name: str) -> int:
    low = name.lower()
    if "large-v3-turbo" in low or "large_v3_turbo" in low or re.search(r"(^|[-_/])turbo($|[-_/])", low):
        return 100
    if "large-v3" in low or "large_v3" in low:
        return 95
    if "large-v2" in low or "large_v2" in low:
        return 90
    if "large-v1" in low or "large_v1" in low:
        return 85
    if "large" in low:
        return 88
    if "medium" in low:
        return 70
    if "small" in low:
        return 50
    if "base" in low:
        return 30
    if "tiny" in low:
        return 15
    return 75


def _infer_display_name(folder: Path) -> str:
    """Turn snapshot or local directory path into a clean readable model name."""
    parts = folder.parts
    for idx, part in enumerate(parts):
        if part.startswith("models--") and idx + 1 < len(parts) and parts[idx + 1] == "snapshots":
            raw = part[len("models--") :].replace("--", "/")
            return raw.split("/")[-1]
    return folder.name


def _default_local_model_search_dirs(extra_dirs: Optional[Iterable[str | Path]] = None) -> list[Path]:
    candidates: list[Path] = [
        Path(__file__).resolve().parent / "models",
        Path.home() / ".cache" / "faster-whisper",
        Path.home() / ".cache" / "whisper-ctranslate2",
        Path.home() / "models",
    ]
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidates.append(Path(local_app) / "faster-whisper")
    env_dir = os.environ.get("FASTER_WHISPER_MODELS_DIR")
    if env_dir:
        candidates.append(Path(env_dir))
    if extra_dirs:
        for d in extra_dirs:
            if d:
                candidates.append(Path(d))

    seen: set[Path] = set()
    result: list[Path] = []
    for cand in candidates:
        try:
            resolved = cand.expanduser().resolve()
        except Exception:
            continue
        if resolved in seen or not resolved.is_dir():
            continue
        seen.add(resolved)
        result.append(resolved)
    return result


def _walk_whisper_dirs(root: Path, max_depth: int = 3) -> list[Path]:
    """Find CTranslate2 Whisper directories under root up to max_depth."""
    skip_names = {".venv", ".git", ".uploads", ".data", "__pycache__", "node_modules", "transcripts"}
    found: list[Path] = []

    def _scan(cur: Path, depth: int) -> None:
        if is_whisper_ct2_dir(cur):
            found.append(cur)
            return
        if depth >= max_depth:
            return
        try:
            children = sorted(cur.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for child in children:
            if not child.is_dir() or child.name in skip_names:
                continue
            _scan(child, depth + 1)

    _scan(root, 0)
    return found


def is_model_cached(model_id: str) -> bool:
    """Return True if the model is locally installed (local folder or HF cache)."""
    p = Path(model_id)
    if p.is_dir():
        return is_whisper_ct2_dir(p)

    repo_id = _MODELS.get(model_id, model_id if "/" in model_id else "")
    if not repo_id:
        return False
    try:
        cached = try_to_load_from_cache(repo_id, "model.bin")
        if not (isinstance(cached, str) and os.path.isfile(cached)):
            return False
        return is_whisper_ct2_dir(Path(cached).parent)
    except Exception:
        return False


def detect_compute_devices(force_refresh: bool = False) -> dict:
    """Return available compute devices (Vulkan GPUs + CPU) and recommended default."""
    vulkan_devs = detect_vulkan_devices(force_refresh=force_refresh)
    cpu_dev = {
        "id": "cpu",
        "backend": "cpu",
        "device_index": 0,
        "name": "CPU",
        "discrete": False,
        "label": "CPU (процессор, faster-whisper)",
        "runtime_ready": True,
    }
    devices = list(vulkan_devs) + [cpu_dev]
    discrete_vk = [d for d in vulkan_devs if d.get("discrete")]
    if discrete_vk:
        recommended = discrete_vk[0]["id"]
    elif vulkan_devs:
        recommended = vulkan_devs[0]["id"]
    else:
        recommended = "cpu"
    return {
        "devices": devices,
        "recommended": recommended,
        "has_vulkan": len(vulkan_devs) > 0,
    }


def get_device_display_name(device_id: str) -> str:
    if not device_id or device_id == "cpu":
        return "CPU"
    for d in detect_compute_devices()["devices"]:
        if d["id"] == device_id:
            return d["label"]
    return device_id


def _find_openai_pt_models() -> list[str]:
    """Detect legacy OpenAI PyTorch .pt Whisper models (not directly usable by CTranslate2/whisper.cpp)."""
    whisper_dir = Path.home() / ".cache" / "whisper"
    if not whisper_dir.is_dir():
        return []
    try:
        return sorted(p.stem for p in whisper_dir.glob("*.pt") if p.is_file() and p.stat().st_size > 1_000_000)
    except OSError:
        return []


def discover_models(
    extra_dirs: Optional[Iterable[str | Path]] = None,
    backend: str = "cpu",
) -> dict:
    """
    Auto-detect pre-installed Whisper models for the chosen backend ('cpu' or 'vulkan').
    """
    if backend and backend.startswith("vulkan"):
        vk = discover_vulkan_models(extra_dirs=extra_dirs)
        cpu_disc = _discover_cpu_models(extra_dirs=extra_dirs)
        vk["other_backend_models"] = [m["id"] for m in cpu_disc["models"] if m.get("cached")]
        vk["other_backend_name"] = "CPU"
        vk["pt_models"] = _find_openai_pt_models()
        return vk

    cpu = _discover_cpu_models(extra_dirs=extra_dirs)
    vk_disc = discover_vulkan_models(extra_dirs=extra_dirs)
    cpu["other_backend_models"] = [
        m["id"] for m in vk_disc["models"] if m.get("cached")
    ]
    cpu["other_backend_name"] = "Vulkan GPU"
    cpu["pt_models"] = _find_openai_pt_models()
    return cpu


def _discover_cpu_models(extra_dirs: Optional[Iterable[str | Path]] = None) -> dict:

    repo_to_catalog: dict[str, str] = {}
    catalog_by_id: dict[str, dict] = {}
    for item in MODEL_CATALOG:
        entry = dict(item)
        entry["cached"] = False
        entry["source"] = "catalog"
        entry["local_path"] = ""
        catalog_by_id[item["id"]] = entry
        repo_id = _MODELS.get(item["id"])
        if repo_id:
            repo_to_catalog[repo_id] = item["id"]

    seen_snapshot_paths: set[Path] = set()
    extra_installed: list[dict] = []

    # 1. Scan HuggingFace cache for all pre-installed CTranslate2 Whisper models
    try:
        cache_info = scan_cache_dir()
        for repo in cache_info.repos:
            if repo.repo_type != "model":
                continue
            valid_snapshot: Optional[Path] = None
            for rev in sorted(repo.revisions, key=lambda r: r.last_modified, reverse=True):
                if is_whisper_ct2_dir(rev.snapshot_path):
                    valid_snapshot = rev.snapshot_path.resolve()
                    break
            if not valid_snapshot:
                continue

            seen_snapshot_paths.add(valid_snapshot)
            size_str = _format_size_human(repo.size_on_disk or _dir_size_bytes(valid_snapshot))

            cat_id = repo_to_catalog.get(repo.repo_id)
            if cat_id and cat_id in catalog_by_id:
                catalog_by_id[cat_id]["cached"] = True
                catalog_by_id[cat_id]["source"] = "huggingface"
                catalog_by_id[cat_id]["local_path"] = str(valid_snapshot)
                if size_str:
                    catalog_by_id[cat_id]["size"] = size_str
            else:
                short_name = repo.repo_id.split("/")[-1]
                extra_installed.append(
                    {
                        "id": repo.repo_id,
                        "label": f"{short_name} — найдена в кэше",
                        "size": size_str or "локально",
                        "priority": _infer_model_priority(repo.repo_id),
                        "description": f"Предустановленная модель из HuggingFace ({repo.repo_id})",
                        "cached": True,
                        "source": "huggingface",
                        "local_path": str(valid_snapshot),
                    }
                )
    except Exception:
        pass

    # Fallback check for catalog models when HF cache dir uses symlinks/custom path
    for cat_id, entry in catalog_by_id.items():
        if entry["cached"]:
            continue
        repo_id = _MODELS.get(cat_id)
        if not repo_id:
            continue
        try:
            cached_bin = try_to_load_from_cache(repo_id, "model.bin")
            if isinstance(cached_bin, str) and os.path.isfile(cached_bin):
                snap = Path(cached_bin).parent.resolve()
                if is_whisper_ct2_dir(snap):
                    seen_snapshot_paths.add(snap)
                    entry["cached"] = True
                    entry["source"] = "huggingface"
                    entry["local_path"] = str(snap)
                    entry["size"] = _format_size_human(_dir_size_bytes(snap)) or entry["size"]
        except Exception:
            pass

    # 2. Scan local models/ and user-configured folders
    scanned_dirs = _default_local_model_search_dirs(extra_dirs)
    for root in scanned_dirs:
        for model_dir in _walk_whisper_dirs(root):
            resolved = model_dir.resolve()
            if resolved in seen_snapshot_paths:
                continue
            seen_snapshot_paths.add(resolved)
            display = _infer_display_name(resolved)
            size_str = _format_size_human(_dir_size_bytes(resolved))
            extra_installed.append(
                {
                    "id": str(resolved),
                    "label": f"{display} — локальная папка",
                    "size": size_str or "локально",
                    "priority": _infer_model_priority(display),
                    "description": f"Предустановленная модель в папке: {resolved}",
                    "cached": True,
                    "source": "local",
                    "local_path": str(resolved),
                }
            )

    all_models = list(catalog_by_id.values()) + extra_installed
    installed = sorted(
        [m for m in all_models if m["cached"]],
        key=lambda m: (-m.get("priority", 0), m["label"].lower()),
    )
    available = [m for m in catalog_by_id.values() if not m["cached"]]

    recommended = installed[0]["id"] if installed else "small"
    return {
        "models": installed + available,
        "recommended": recommended,
        "installed_count": len(installed),
        "scanned_dirs": [str(d) for d in scanned_dirs],
    }


def get_models_status(
    extra_dirs: Optional[Iterable[str | Path]] = None,
    backend: str = "cpu",
) -> list[dict]:
    """Return all catalog and discovered pre-installed models for backend."""
    return discover_models(extra_dirs=extra_dirs, backend=backend)["models"]


def get_model_display_name(model_id: str, backend: str = "cpu") -> str:
    """Return a clean human-readable model label for UI and logs."""
    if backend and backend.startswith("vulkan"):
        return get_vulkan_model_display_name(model_id)
    for item in MODEL_CATALOG:
        if item["id"] == model_id:
            return item["id"]
    p = Path(model_id)
    if p.is_dir():
        return _infer_display_name(p)
    if "/" in model_id:
        return model_id.split("/")[-1]
    return model_id


def inspect_media(file_path: str | Path) -> MediaInfo:
    """Inspect audio/video container via PyAV to validate audio stream and read duration."""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"Файл не найден: {path}")

    try:
        with av.open(str(path)) as container:
            audio_streams = [s for s in container.streams if s.type == "audio"]
            video_streams = [s for s in container.streams if s.type == "video"]
            has_audio = len(audio_streams) > 0
            # Filter out attached cover art (e.g., MP3 album art reported as single-frame video)
            real_video = [
                s for s in video_streams
                if not (s.disposition and (s.disposition & av.stream.Disposition.attached_pic))
            ]
            has_video = len(real_video) > 0

            duration = 0.0
            if container.duration and container.duration > 0:
                duration = float(container.duration) / float(av.time_base)
            elif audio_streams and audio_streams[0].duration and audio_streams[0].time_base:
                duration = float(audio_streams[0].duration * audio_streams[0].time_base)
    except av.AVError as exc:
        raise ValueError(f"Не удалось открыть медиафайл ({exc})") from exc

    if not has_audio:
        raise ValueError("В этом файле нет звуковой дорожки для распознавания.")

    ext = path.suffix.lower()
    if has_video and ext not in SUPPORTED_AUDIO_EXTENSIONS:
        media_type = "video"
    elif ext in SUPPORTED_VIDEO_EXTENSIONS and has_video:
        media_type = "video"
    else:
        media_type = "audio"

    return MediaInfo(
        duration=max(0.0, duration),
        has_audio=has_audio,
        has_video=has_video,
        media_type=media_type,
    )


def _find_quiet_split_index(pcm_int16: np.ndarray, sampling_rate: int) -> int:
    """Pick the quietest 50 ms window near the end of the chunk to avoid cutting mid-word."""
    window = max(1, sampling_rate // 20)  # 50 ms = 800 samples
    lookback = min(len(pcm_int16), sampling_rate * 6)
    if lookback < window * 4 or len(pcm_int16) <= lookback:
        return len(pcm_int16)

    tail = pcm_int16[-lookback:]
    usable = (len(tail) // window) * window
    if usable == 0:
        return len(pcm_int16)

    frames = tail[:usable].reshape(-1, window).astype(np.float32)
    energies = np.mean(frames * frames, axis=1)
    quiet_idx = int(np.argmin(energies))
    split_in_tail = quiet_idx * window + window // 2
    return len(pcm_int16) - lookback + split_in_tail


def _int16_to_float32(pcm_int16: np.ndarray) -> np.ndarray:
    """Convert int16 PCM to float32 in [-1, 1] without allocating an extra float32 copy."""
    arr = pcm_int16.astype(np.float32)
    arr *= (1.0 / 32768.0)
    return arr


def iter_audio_chunks(
    file_path: str | Path,
    sampling_rate: int = 16000,
    chunk_seconds: int = 600,
) -> Iterable[tuple[float, np.ndarray]]:
    """
    Stream-decode any audio/video file into bounded ~10-minute 16 kHz mono float32 chunks.

    Keeps RAM usage low (~120 MB) even for multi-hour (2+ hours) audio and video files.
    Yields (offset_seconds, audio_chunk_float32).
    """
    resampler = av.audio.resampler.AudioResampler(
        format="s16",
        layout="mono",
        rate=sampling_rate,
    )
    chunk_samples = max(sampling_rate * 30, int(chunk_seconds * sampling_rate))
    pending = bytearray()
    emitted_samples = 0

    def _safe_frames(frame_iter):
        it = iter(frame_iter)
        while True:
            try:
                yield next(it)
            except StopIteration:
                break
            except av.error.InvalidDataError:
                continue

    def _append_resampled(resampled_frames):
        for rf in resampled_frames:
            arr = rf.to_ndarray()
            pending.extend(np.ascontiguousarray(arr, dtype=np.int16).tobytes())

    def _pop_next_chunk(min_samples: int) -> Optional[tuple[float, np.ndarray]]:
        nonlocal emitted_samples
        if len(pending) // 2 < min_samples:
            return None
        pcm = np.frombuffer(pending, dtype=np.int16)
        split_at = (
            _find_quiet_split_index(pcm[:chunk_samples], sampling_rate)
            if len(pcm) > chunk_samples
            else len(pcm)
        )
        chunk_f32 = _int16_to_float32(pcm[:split_at])
        del pcm  # Release buffer view on bytearray before resizing pending
        offset_sec = emitted_samples / float(sampling_rate)
        emitted_samples += split_at
        del pending[: split_at * 2]
        return offset_sec, chunk_f32

    try:
        with av.open(str(file_path), mode="r") as container:
            fifo = av.audio.fifo.AudioFifo()
            for frame in _safe_frames(container.decode(audio=0)):
                frame.pts = None
                fifo.write(frame)
                if fifo.samples >= 160_000:
                    _append_resampled(resampler.resample(fifo.read()))
                    while (item := _pop_next_chunk(chunk_samples + sampling_rate * 6)) is not None:
                        yield item

            if fifo.samples > 0:
                _append_resampled(resampler.resample(fifo.read()))
            _append_resampled(resampler.resample(None))

            while (item := _pop_next_chunk(chunk_samples + sampling_rate * 6)) is not None:
                yield item

            if (item := _pop_next_chunk(1)) is not None:
                yield item
    finally:
        del resampler
        gc.collect()


def decode_audio_to_float32(file_path: str | Path, sampling_rate: int = 16000) -> np.ndarray:
    """Decode an entire audio/video file to 16 kHz mono float32 PCM using PyAV."""
    chunks = [chunk for _, chunk in iter_audio_chunks(file_path, sampling_rate=sampling_rate, chunk_seconds=3600)]
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    if len(chunks) == 1:
        return chunks[0]
    return np.concatenate(chunks)


class ModelManager:
    """Thread-safe loader and cache for WhisperModel instances."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loaded_name: Optional[str] = None
        self._loaded_model: Optional[WhisperModel] = None

    def get_model(self, model_id: str) -> WhisperModel:
        p = Path(model_id)
        is_local_dir = p.is_dir()
        if is_local_dir:
            if not is_whisper_ct2_dir(p):
                raise ValueError(f"Папка не содержит корректную модель Whisper (нужны model.bin и config.json): {p}")
            load_target = str(p.resolve())
            local_only = True
        elif model_id in _MODELS:
            load_target = model_id
            local_only = is_model_cached(model_id)
        elif "/" in model_id and is_model_cached(model_id):
            load_target = model_id
            local_only = True
        else:
            raise ValueError(f"Неизвестная или ненайденная модель: {model_id}")

        with self._lock:
            if self._loaded_model is not None and self._loaded_name == load_target:
                return self._loaded_model

            # Keep memory clean by holding only the active model at a time
            self._loaded_model = None
            self._loaded_name = None

            cpu_threads = max(1, min(8, os.cpu_count() or 4))
            model = WhisperModel(
                load_target,
                device="cpu",
                compute_type="int8",
                cpu_threads=cpu_threads,
                local_files_only=local_only,
            )
            self._loaded_model = model
            self._loaded_name = load_target
            return model


_MODEL_MANAGER = ModelManager()
_INFERENCE_LOCK = threading.Lock()


def format_paragraphs(segments: Iterable[TranscriptSegment | dict]) -> str:
    """Group transcript segments into clean readable paragraphs."""
    items = [
        s if isinstance(s, TranscriptSegment) else TranscriptSegment(**s)
        for s in segments
    ]
    if not items:
        return ""

    paragraphs: list[str] = []
    current_parts: list[str] = []
    sentence_count = 0
    prev_end: Optional[float] = None

    for seg in items:
        text = re.sub(r"\s+", " ", seg.text).strip()
        if not text:
            continue

        pause = (seg.start - prev_end) if prev_end is not None else 0.0
        if current_parts and (pause >= 1.35 or (sentence_count >= 5 and len(" ".join(current_parts)) >= 320)):
            paragraphs.append(" ".join(current_parts))
            current_parts = []
            sentence_count = 0

        current_parts.append(text)
        if text[-1] in ".!?…":
            sentence_count += 1
        prev_end = seg.end

    if current_parts:
        paragraphs.append(" ".join(current_parts))

    return "\n\n".join(paragraphs)


def format_timestamped_text(segments: Iterable[TranscriptSegment | dict]) -> str:
    """Format segments with [MM:SS -> MM:SS] timestamps."""
    items = [
        s if isinstance(s, TranscriptSegment) else TranscriptSegment(**s)
        for s in segments
    ]
    if not items:
        return ""

    use_hours = any(seg.end >= 3600 for seg in items)
    lines = []
    for seg in items:
        text = re.sub(r"\s+", " ", seg.text).strip()
        if not text:
            continue
        start_str = format_timestamp(seg.start, always_hours=use_hours)
        end_str = format_timestamp(seg.end, always_hours=use_hours)
        lines.append(f"[{start_str} → {end_str}] {text}")
    return "\n".join(lines)


def format_srt(segments: Iterable[TranscriptSegment | dict]) -> str:
    """Format segments as standard SubRip (.srt) subtitles."""
    items = [
        s if isinstance(s, TranscriptSegment) else TranscriptSegment(**s)
        for s in segments
    ]
    blocks = []
    idx = 1
    for seg in items:
        text = re.sub(r"\s+", " ", seg.text).strip()
        if not text:
            continue
        start_str = format_srt_timestamp(seg.start)
        end_str = format_srt_timestamp(max(seg.end, seg.start + 0.1))
        blocks.append(f"{idx}\n{start_str} --> {end_str}\n{text}")
        idx += 1
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def build_txt_content(
    segments: Iterable[TranscriptSegment | dict],
    include_timestamps: bool = False,
) -> str:
    if include_timestamps:
        return format_timestamped_text(segments)
    return format_paragraphs(segments)


def save_txt_document(
    output_path: str | Path,
    segments: Iterable[TranscriptSegment | dict],
    include_timestamps: bool = False,
) -> Path:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = build_txt_content(segments, include_timestamps=include_timestamps)
    path.write_text(content, encoding="utf-8")
    return path


def save_srt_document(
    output_path: str | Path,
    segments: Iterable[TranscriptSegment | dict],
) -> Path:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = format_srt(segments)
    path.write_text(content, encoding="utf-8")
    return path


def save_docx_document(
    output_path: str | Path,
    segments: Iterable[TranscriptSegment | dict],
    source_filename: str = "",
    language: Optional[str] = None,
    duration: Optional[float] = None,
    include_timestamps: bool = False,
) -> Path:
    """Create a nicely formatted Word (.docx) document containing the transcript."""
    items = [
        s if isinstance(s, TranscriptSegment) else TranscriptSegment(**s)
        for s in segments
    ]
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    doc = Document()
    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Calibri"
    normal_style.font.size = Pt(11.5)

    title_text = source_filename or "Расшифровка аудио/видео"
    heading = doc.add_heading(title_text, level=1)
    for run in heading.runs:
        run.font.name = "Calibri"

    meta_parts = []
    if language:
        meta_parts.append(f"Язык: {language}")
    if duration is not None and duration > 0:
        meta_parts.append(f"Длительность: {format_timestamp(duration)}")
    if meta_parts:
        meta_para = doc.add_paragraph(" • ".join(meta_parts))
        for run in meta_para.runs:
            run.font.size = Pt(9.5)
            run.font.color.rgb = RGBColor(110, 118, 129)

    if include_timestamps:
        use_hours = any(seg.end >= 3600 for seg in items)
        for seg in items:
            text = re.sub(r"\s+", " ", seg.text).strip()
            if not text:
                continue
            p = doc.add_paragraph()
            p.paragraph_format.space_after = Pt(6)
            ts_run = p.add_run(
                f"[{format_timestamp(seg.start, use_hours)} → {format_timestamp(seg.end, use_hours)}] "
            )
            ts_run.bold = True
            ts_run.font.color.rgb = RGBColor(59, 130, 246)
            p.add_run(text)
    else:
        plain = format_paragraphs(items)
        if plain:
            for paragraph_text in plain.split("\n\n"):
                p = doc.add_paragraph(paragraph_text)
                p.paragraph_format.space_after = Pt(8)
        else:
            doc.add_paragraph("(Речь не обнаружена)")

    doc.save(str(path))
    return path


def _transcribe_vulkan(
    file_path: str | Path,
    media_info: MediaInfo,
    model_id: str,
    device_index: int,
    language: str,
    on_status: Optional[Callable[[str, dict], None]],
    on_segment: Optional[Callable[[TranscriptSegment, float], None]],
    cancel_event: Optional[threading.Event],
    chunk_seconds: int,
    extra_model_dirs: Optional[Iterable[str | Path]],
) -> dict:
    if not is_vulkan_runtime_ready():
        if on_status:
            on_status(
                "loading_model",
                {
                    "message": "Скачивание Vulkan-движка whisper.cpp (~18 МБ, только один раз)...",
                    "duration": media_info.duration,
                    "media_type": media_info.media_type,
                },
            )
        ensure_vulkan_runtime()

    if cancel_event and cancel_event.is_set():
        raise InterruptedError("Отменено пользователем")

    cached = is_vulkan_model_cached(model_id, extra_dirs=extra_model_dirs)
    display_model = get_model_display_name(model_id, backend="vulkan")
    if on_status:
        msg = (
            f"Подготовка Vulkan-модели «{display_model}»..."
            if cached
            else f"Скачивание Vulkan-модели «{display_model}» (только при первом запуске)..."
        )
        on_status(
            "loading_model",
            {
                "message": msg,
                "model": display_model,
                "cached": cached,
                "duration": media_info.duration,
                "media_type": media_info.media_type,
            },
        )

    lang_arg = "auto" if not language or language == "auto" else language
    detected_language = "" if lang_arg == "auto" else lang_arg
    total_duration = media_info.duration
    segments: list[TranscriptSegment] = []
    seg_counter = 0
    max_end_seen = 0.0
    vk_chunk_seconds = min(chunk_seconds, 180)

    with _INFERENCE_LOCK:
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("Отменено пользователем")

        model_path = resolve_vulkan_model_path(model_id, extra_dirs=extra_model_dirs)

        if on_status:
            on_status(
                "transcribing",
                {
                    "message": "Распознавание на видеокарте (Vulkan)...",
                    "duration": total_duration,
                    "media_type": media_info.media_type,
                },
            )

        chunk_lang = lang_arg
        vad_opts = VadOptions(min_silence_duration_ms=500)

        for offset_sec, audio_chunk in iter_audio_chunks(
            file_path,
            sampling_rate=16000,
            chunk_seconds=vk_chunk_seconds,
        ):
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("Отменено пользователем")

            chunk_dur = len(audio_chunk) / 16000.0
            max_end_seen = max(max_end_seen, offset_sec + chunk_dur)
            effective_total = max(total_duration, max_end_seen)
            if total_duration <= 0:
                total_duration = max_end_seen

            if len(audio_chunk) > 0:
                # Skip pure silence chunks via Silero VAD so GPU won't hallucinate on dead air
                has_speech = bool(get_speech_timestamps(audio_chunk, vad_opts))
                if has_speech:
                    raw_segs, chunk_detected = run_vulkan_chunk(
                        audio_chunk,
                        model_path=model_path,
                        device_index=device_index,
                        language=chunk_lang,
                        cancel_event=cancel_event,
                    )
                    if chunk_detected and not detected_language:
                        detected_language = chunk_detected
                        if chunk_lang == "auto":
                            chunk_lang = chunk_detected
                        if on_status:
                            on_status(
                                "transcribing",
                                {
                                    "message": "Распознавание на видеокарте (Vulkan)...",
                                    "duration": effective_total,
                                    "detected_language": detected_language,
                                },
                            )

                    for st, en, text in raw_segs:
                        seg_counter += 1
                        seg = TranscriptSegment(
                            id=seg_counter,
                            start=round(offset_sec + st, 2),
                            end=round(offset_sec + en, 2),
                            text=text,
                        )
                        segments.append(seg)
                        progress = (
                            min(99.0, round((seg.end / effective_total) * 100.0, 1))
                            if effective_total > 0
                            else 0.0
                        )
                        if on_segment:
                            on_segment(seg, progress)

            if on_status and effective_total > 0:
                chunk_progress = min(99.0, round((max_end_seen / effective_total) * 100.0, 1))
                on_status(
                    "transcribing",
                    {
                        "message": "Распознавание на видеокарте (Vulkan)...",
                        "duration": effective_total,
                        "processed_seconds": round(max_end_seen, 2),
                        "progress": chunk_progress,
                    },
                )

            del audio_chunk

    final_duration = round(max(total_duration, max_end_seen), 2)
    return {
        "segments": [asdict(s) for s in segments],
        "text": format_paragraphs(segments),
        "timestamped_text": format_timestamped_text(segments),
        "duration": final_duration,
        "media_type": media_info.media_type,
        "language": detected_language,
        "language_probability": 1.0 if detected_language else 0.0,
    }


def transcribe_file(
    file_path: str | Path,
    model_id: str = "small",
    language: str = "auto",
    on_status: Optional[Callable[[str, dict], None]] = None,
    on_segment: Optional[Callable[[TranscriptSegment, float], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    chunk_seconds: int = 600,
    device: str = "cpu",
    extra_model_dirs: Optional[Iterable[str | Path]] = None,
) -> dict:
    """
    Transcribe an audio or video file locally using either CPU (faster-whisper)
    or Vulkan GPU (whisper.cpp).

    Processes media in bounded streaming chunks so 2+ hour audio/video files
    run reliably with low memory footprint and no duration limit.
    """
    if on_status:
        on_status("inspecting", {"message": "Проверка аудиодорожки..."})

    media_info = inspect_media(file_path)

    if cancel_event and cancel_event.is_set():
        raise InterruptedError("Отменено пользователем")

    if device and device.startswith("vulkan"):
        try:
            dev_idx = int(device.split(":", 1)[1]) if ":" in device else 0
        except ValueError:
            dev_idx = 0
        return _transcribe_vulkan(
            file_path=file_path,
            media_info=media_info,
            model_id=model_id,
            device_index=dev_idx,
            language=language,
            on_status=on_status,
            on_segment=on_segment,
            cancel_event=cancel_event,
            chunk_seconds=chunk_seconds,
            extra_model_dirs=extra_model_dirs,
        )

    cached = is_model_cached(model_id)
    display_model = get_model_display_name(model_id)
    if on_status:
        msg = (
            f"Загрузка модели «{display_model}» в память..."
            if cached
            else f"Скачивание модели «{display_model}» (только при первом запуске)..."
        )
        on_status(
            "loading_model",
            {
                "message": msg,
                "model": display_model,
                "cached": cached,
                "duration": media_info.duration,
                "media_type": media_info.media_type,
            },
        )

    lang_arg = None if not language or language == "auto" else language
    detected_language = lang_arg or ""
    language_probability = 0.0
    total_duration = media_info.duration
    segments: list[TranscriptSegment] = []
    seg_counter = 0

    with _INFERENCE_LOCK:
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("Отменено пользователем")

        model = _MODEL_MANAGER.get_model(model_id)

        if on_status:
            on_status(
                "transcribing",
                {
                    "message": "Распознавание речи...",
                    "duration": total_duration,
                    "media_type": media_info.media_type,
                },
            )

        chunk_lang = lang_arg
        max_end_seen = 0.0

        for offset_sec, audio_chunk in iter_audio_chunks(
            file_path,
            sampling_rate=16000,
            chunk_seconds=chunk_seconds,
        ):
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("Отменено пользователем")

            chunk_dur = len(audio_chunk) / 16000.0
            max_end_seen = max(max_end_seen, offset_sec + chunk_dur)
            if total_duration <= 0:
                total_duration = max_end_seen

            if len(audio_chunk) == 0:
                continue

            segments_iter, info = model.transcribe(
                audio_chunk,
                language=chunk_lang,
                task="transcribe",
                beam_size=5,
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 500},
            )

            info_lang = getattr(info, "language", None) or ""
            info_prob = float(getattr(info, "language_probability", 0.0) or 0.0)
            chunk_had_speech = False

            for raw_seg in segments_iter:
                if cancel_event and cancel_event.is_set():
                    raise InterruptedError("Отменено пользователем")

                text = re.sub(r"\s+", " ", raw_seg.text).strip()
                if not text:
                    continue

                if not chunk_had_speech:
                    chunk_had_speech = True
                    if info_lang and (not detected_language or (chunk_lang is None and info_prob >= 0.65)):
                        detected_language = info_lang
                        language_probability = info_prob
                        if chunk_lang is None and info_prob >= 0.7:
                            chunk_lang = info_lang
                        if on_status:
                            on_status(
                                "transcribing",
                                {
                                    "message": "Распознавание речи...",
                                    "duration": max(total_duration, max_end_seen),
                                    "detected_language": detected_language,
                                    "language_probability": round(language_probability, 3),
                                },
                            )

                seg_counter += 1
                global_start = round(offset_sec + float(raw_seg.start), 2)
                global_end = round(offset_sec + float(raw_seg.end), 2)

                seg = TranscriptSegment(
                    id=seg_counter,
                    start=global_start,
                    end=global_end,
                    text=text,
                )
                segments.append(seg)

                progress = 0.0
                effective_total = max(total_duration, max_end_seen)
                if effective_total > 0:
                    progress = min(99.0, round((seg.end / effective_total) * 100.0, 1))

                if on_segment:
                    on_segment(seg, progress)

            effective_total = max(total_duration, max_end_seen)
            if on_status and effective_total > 0:
                chunk_progress = min(99.0, round((max_end_seen / effective_total) * 100.0, 1))
                on_status(
                    "transcribing",
                    {
                        "message": "Распознавание речи...",
                        "duration": effective_total,
                        "processed_seconds": round(max_end_seen, 2),
                        "progress": chunk_progress,
                    },
                )

            del audio_chunk

    final_duration = round(max(total_duration, max_end_seen), 2)
    plain_text = format_paragraphs(segments)
    timestamped_text = format_timestamped_text(segments)

    return {
        "segments": [asdict(s) for s in segments],
        "text": plain_text,
        "timestamped_text": timestamped_text,
        "duration": final_duration,
        "media_type": media_info.media_type,
        "language": detected_language,
        "language_probability": round(language_probability, 3),
    }
