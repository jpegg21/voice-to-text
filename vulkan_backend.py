from __future__ import annotations

import io
import json
import os
import re
import subprocess
import tempfile
import threading
import urllib.request
import uuid
import wave
import zipfile
from pathlib import Path
from typing import Callable, Iterable, Optional

import numpy as np
from huggingface_hub import hf_hub_download, scan_cache_dir, try_to_load_from_cache

BASE_DIR = Path(__file__).resolve().parent
VULKAN_BIN_DIR = BASE_DIR / "bin" / "vulkan"
VULKAN_CLI_EXE = VULKAN_BIN_DIR / "whisper-cli.exe"
VULKAN_RUNTIME_URL = (
    "https://github.com/jerryshell/whisper.cpp-windows-vulkan-bin/releases/download/v1.0.0/whisper.cpp-windows-vulkan.zip"
)
VULKAN_REQUIRED_FILES = {
    "whisper-cli.exe",
    "whisper.dll",
    "ggml.dll",
    "ggml-base.dll",
    "ggml-cpu.dll",
    "ggml-vulkan.dll",
}

VULKAN_MODEL_REPO = "ggerganov/whisper.cpp"
VULKAN_MODEL_CATALOG = [
    {
        "id": "large-v3-turbo",
        "filename": "ggml-large-v3-turbo.bin",
        "label": "Large v3 Turbo (Vulkan) — быстрая и точная",
        "size": "~1.62 ГБ",
        "priority": 100,
        "description": "Максимальная точность и скорость на видеокарте",
    },
    {
        "id": "large-v3-turbo-q5_0",
        "filename": "ggml-large-v3-turbo-q5_0.bin",
        "label": "Large v3 Turbo Q5 (Vulkan) — компактная",
        "size": "~574 МБ",
        "priority": 98,
        "description": "Квантованная версия Turbo: занимает в 3 раза меньше видеопамяти",
    },
    {
        "id": "large-v3",
        "filename": "ggml-large-v3.bin",
        "label": "Large v3 (Vulkan) — максимальное качество",
        "size": "~3.09 ГБ",
        "priority": 95,
        "description": "Флагманская модель для сложной речи и акцентов",
    },
    {
        "id": "large-v2",
        "filename": "ggml-large-v2.bin",
        "label": "Large v2 (Vulkan) — высокая стабильность",
        "size": "~3.09 ГБ",
        "priority": 90,
        "description": "Проверенная крупная модель для многоязычной речи",
    },
    {
        "id": "medium",
        "filename": "ggml-medium.bin",
        "label": "Medium (Vulkan) — высокая точность",
        "size": "~1.53 ГБ",
        "priority": 70,
        "description": "Высокая точность для терминов, лекций и шума",
    },
    {
        "id": "small",
        "filename": "ggml-small.bin",
        "label": "Small (Vulkan) — сбалансированная",
        "size": "~488 МБ",
        "priority": 50,
        "description": "Отличный баланс скорости и точности для русского и английского",
    },
    {
        "id": "base",
        "filename": "ggml-base.bin",
        "label": "Base (Vulkan) — быстрая",
        "size": "~148 МБ",
        "priority": 30,
        "description": "Быстрая обработка коротких голосовых и простых записей",
    },
    {
        "id": "tiny",
        "filename": "ggml-tiny.bin",
        "label": "Tiny (Vulkan) — максимально быстрая",
        "size": "~78 МБ",
        "priority": 15,
        "description": "Быстрое черновое распознавание для чистой речи",
    },
]

_GGML_MAGICS = {b"lmgg", b"ggml", b"tjgg", b"ggjt", b"fmgg", b"ggmf", b"GGUF"}
_DEVICE_CACHE_LOCK = threading.Lock()
_CACHED_VULKAN_DEVICES: Optional[list[dict]] = None

_SEG_LINE_RE = re.compile(
    r"^\[(\d{2}):(\d{2}):(\d{2})\.(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})\.(\d{3})\]\s*(.*)$"
)
_VULKAN_DEV_RE = re.compile(
    r"ggml_vulkan:\s*(\d+)\s*=\s*([^|\r\n]+?)(?:\s*\(([^)]+)\))?\s*\|\s*uma:\s*(\d+)"
)


def _creation_flags() -> int:
    if os.name == "nt":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


def _format_size_human(num_bytes: int) -> str:
    if num_bytes <= 0:
        return ""
    if num_bytes >= 1024 ** 3:
        return f"{num_bytes / (1024 ** 3):.2f} ГБ"
    return f"{max(1, round(num_bytes / (1024 ** 2)))} МБ"


def _infer_priority(name: str) -> int:
    low = name.lower()
    if "large-v3-turbo" in low or "large_v3_turbo" in low or re.search(r"(^|[-_/])turbo($|[-_/])", low):
        return 98 if "q5" in low or "q8" in low else 100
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


def is_vulkan_runtime_ready() -> bool:
    return all((VULKAN_BIN_DIR / name).is_file() for name in VULKAN_REQUIRED_FILES)


def ensure_vulkan_runtime() -> Path:
    """Download minimal whisper.cpp Vulkan runtime into bin/vulkan/ if missing."""
    global _CACHED_VULKAN_DEVICES
    if is_vulkan_runtime_ready():
        return VULKAN_CLI_EXE

    VULKAN_BIN_DIR.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(
        VULKAN_RUNTIME_URL,
        headers={"User-Agent": "voice-to-text"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        raw_zip = resp.read()

    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        for member in zf.infolist():
            fname = Path(member.filename).name
            if fname in VULKAN_REQUIRED_FILES:
                dest = VULKAN_BIN_DIR / fname
                with zf.open(member) as src, dest.open("wb") as dst:
                    dst.write(src.read())

    if not is_vulkan_runtime_ready():
        raise RuntimeError("Не удалось распаковать файлы Vulkan-движка whisper.cpp")

    with _DEVICE_CACHE_LOCK:
        _CACHED_VULKAN_DEVICES = None
    return VULKAN_CLI_EXE


def detect_vulkan_devices(force_refresh: bool = False) -> list[dict]:
    """Detect available Vulkan GPUs using whisper-cli or vulkaninfo fallback."""
    global _CACHED_VULKAN_DEVICES
    with _DEVICE_CACHE_LOCK:
        if _CACHED_VULKAN_DEVICES is not None and not force_refresh:
            return list(_CACHED_VULKAN_DEVICES)

    devices: list[dict] = []

    if is_vulkan_runtime_ready():
        try:
            res = subprocess.run(
                [str(VULKAN_CLI_EXE), "--help"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                creationflags=_creation_flags(),
            )
            text = (res.stderr or "") + "\n" + (res.stdout or "")
            for match in _VULKAN_DEV_RE.finditer(text):
                idx = int(match.group(1))
                name = match.group(2).strip()
                uma = int(match.group(4))
                devices.append(
                    {
                        "id": f"vulkan:{idx}",
                        "backend": "vulkan",
                        "device_index": idx,
                        "name": name,
                        "discrete": uma == 0,
                        "label": f"GPU Vulkan #{idx}: {name}",
                        "runtime_ready": True,
                    }
                )
        except Exception:
            pass

    if not devices and os.name == "nt":
        # Fallback check via vulkaninfo when bin/vulkan hasn't been downloaded yet
        vulkan_dll = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "vulkan-1.dll"
        if vulkan_dll.is_file():
            try:
                res = subprocess.run(
                    ["vulkaninfo", "--summary"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                    creationflags=_creation_flags(),
                )
                cur_idx: Optional[int] = None
                cur_name = ""
                cur_discrete = False
                for line in (res.stdout or "").splitlines():
                    m_gpu = re.match(r"^\s*GPU(\d+):", line)
                    if m_gpu:
                        if cur_idx is not None and cur_name:
                            devices.append(
                                {
                                    "id": f"vulkan:{cur_idx}",
                                    "backend": "vulkan",
                                    "device_index": cur_idx,
                                    "name": cur_name,
                                    "discrete": cur_discrete,
                                    "label": f"GPU Vulkan #{cur_idx}: {cur_name}",
                                    "runtime_ready": is_vulkan_runtime_ready(),
                                }
                            )
                        cur_idx = int(m_gpu.group(1))
                        cur_name = ""
                        cur_discrete = False
                    elif "deviceType" in line:
                        cur_discrete = "DISCRETE_GPU" in line
                    elif "deviceName" in line and "=" in line:
                        cur_name = line.split("=", 1)[1].strip()
                if cur_idx is not None and cur_name:
                    devices.append(
                        {
                            "id": f"vulkan:{cur_idx}",
                            "backend": "vulkan",
                            "device_index": cur_idx,
                            "name": cur_name,
                            "discrete": cur_discrete,
                            "label": f"GPU Vulkan #{cur_idx}: {cur_name}",
                            "runtime_ready": is_vulkan_runtime_ready(),
                        }
                    )
            except Exception:
                pass

    # Prefer discrete GPUs first
    devices.sort(key=lambda d: (0 if d.get("discrete") else 1, d.get("device_index", 0)))
    with _DEVICE_CACHE_LOCK:
        _CACHED_VULKAN_DEVICES = list(devices)
    return devices


def is_whisper_ggml_file(file_path: str | Path) -> bool:
    """Return True if file_path is a valid whisper.cpp GGML/GGUF model binary."""
    p = Path(file_path)
    if not p.is_file() or p.suffix.lower() not in (".bin", ".gguf"):
        return False
    if p.name.lower() == "model.bin":
        return False
    try:
        if p.stat().st_size < 1_000_000:
            return False
        with p.open("rb") as f:
            magic = f.read(4)
        return magic in _GGML_MAGICS
    except OSError:
        return False


def _default_ggml_search_dirs(extra_dirs: Optional[Iterable[str | Path]] = None) -> list[Path]:
    candidates: list[Path] = [
        BASE_DIR / "models",
        BASE_DIR,
        Path.home() / ".cache" / "whisper",
        Path.home() / ".cache" / "whisper.cpp",
        Path.home() / "models",
    ]
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidates.append(Path(local_app) / "whisper.cpp")
        candidates.append(Path(local_app) / "Subtitle Edit" / "Whisper")
    roaming_app = os.environ.get("APPDATA")
    if roaming_app:
        candidates.append(Path(roaming_app) / "Buzz")
    env_dir = os.environ.get("WHISPER_CPP_MODELS_DIR")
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


def _walk_ggml_files(root: Path, max_depth: int = 3) -> list[Path]:
    skip_names = {".venv", ".git", ".uploads", ".data", "__pycache__", "node_modules", "transcripts", "bin"}
    found: list[Path] = []

    def _scan(cur: Path, depth: int) -> None:
        try:
            entries = sorted(cur.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for item in entries:
            if item.is_file() and is_whisper_ggml_file(item):
                found.append(item)
            elif item.is_dir() and depth < max_depth and item.name not in skip_names:
                _scan(item, depth + 1)

    _scan(root, 0)
    return found


def discover_vulkan_models(extra_dirs: Optional[Iterable[str | Path]] = None) -> dict:
    """Auto-detect pre-installed GGML Whisper models for Vulkan GPU."""
    catalog_by_filename: dict[str, dict] = {}
    catalog_by_id: dict[str, dict] = {}
    for item in VULKAN_MODEL_CATALOG:
        entry = dict(item)
        entry["cached"] = False
        entry["source"] = "catalog"
        entry["local_path"] = ""
        catalog_by_filename[item["filename"]] = entry
        catalog_by_id[item["id"]] = entry

    seen_files: set[Path] = set()
    extra_installed: list[dict] = []

    # 1. Check HF cache for standard ggerganov/whisper.cpp catalog files
    for entry in catalog_by_id.values():
        try:
            cached = try_to_load_from_cache(VULKAN_MODEL_REPO, entry["filename"])
            if isinstance(cached, str) and is_whisper_ggml_file(cached):
                resolved = Path(cached).resolve()
                seen_files.add(resolved)
                entry["cached"] = True
                entry["source"] = "huggingface"
                entry["local_path"] = str(resolved)
                entry["size"] = _format_size_human(resolved.stat().st_size) or entry["size"]
        except Exception:
            pass

    # 2. Scan all HF cache snapshots for any GGML files
    try:
        cache_info = scan_cache_dir()
        for repo in cache_info.repos:
            if repo.repo_type != "model":
                continue
            for rev in sorted(repo.revisions, key=lambda r: r.last_modified, reverse=True):
                snap = rev.snapshot_path
                if not snap.is_dir():
                    continue
                for f in _walk_ggml_files(snap, max_depth=3):
                    resolved = f.resolve()
                    if resolved in seen_files:
                        continue
                    seen_files.add(resolved)
                    if f.name in catalog_by_filename:
                        e = catalog_by_filename[f.name]
                        e["cached"] = True
                        e["source"] = "huggingface"
                        e["local_path"] = str(resolved)
                        e["size"] = _format_size_human(resolved.stat().st_size) or e["size"]
                    else:
                        extra_installed.append(
                            {
                                "id": str(resolved),
                                "filename": f.name,
                                "label": f"{f.stem} (Vulkan) — найдена в кэше",
                                "size": _format_size_human(resolved.stat().st_size) or "локально",
                                "priority": _infer_priority(f.stem),
                                "description": f"Предустановленная GGML-модель ({repo.repo_id}/{f.name})",
                                "cached": True,
                                "source": "huggingface",
                                "local_path": str(resolved),
                            }
                        )
    except Exception:
        pass

    # 3. Scan local models/, BASE_DIR (top-level), and user-configured dirs
    scanned_dirs = _default_ggml_search_dirs(extra_dirs)
    for root in scanned_dirs:
        depth_limit = 1 if root == BASE_DIR else 3
        for f in _walk_ggml_files(root, max_depth=depth_limit):
            resolved = f.resolve()
            if resolved in seen_files:
                continue
            seen_files.add(resolved)
            if f.name in catalog_by_filename and not catalog_by_filename[f.name]["cached"]:
                e = catalog_by_filename[f.name]
                e["cached"] = True
                e["source"] = "local"
                e["local_path"] = str(resolved)
                e["size"] = _format_size_human(resolved.stat().st_size) or e["size"]
            else:
                extra_installed.append(
                    {
                        "id": str(resolved),
                        "filename": f.name,
                        "label": f"{f.stem} (Vulkan) — локальный файл",
                        "size": _format_size_human(resolved.stat().st_size) or "локально",
                        "priority": _infer_priority(f.stem),
                        "description": f"Локальная GGML-модель: {resolved}",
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


def is_vulkan_model_cached(model_id: str, extra_dirs: Optional[Iterable[str | Path]] = None) -> bool:
    p = Path(model_id)
    if p.is_file():
        return is_whisper_ggml_file(p)
    disc = discover_vulkan_models(extra_dirs=extra_dirs)
    for m in disc["models"]:
        if m["id"] == model_id and m["cached"]:
            return True
    return False


def get_vulkan_model_display_name(model_id: str) -> str:
    for item in VULKAN_MODEL_CATALOG:
        if item["id"] == model_id:
            return f"{item['id']} (Vulkan)"
    p = Path(model_id)
    if p.is_file():
        return f"{p.stem} (Vulkan)"
    return f"{model_id} (Vulkan)"


def resolve_vulkan_model_path(
    model_id: str,
    extra_dirs: Optional[Iterable[str | Path]] = None,
) -> Path:
    """Return local GGML model path, downloading from ggerganov/whisper.cpp if needed."""
    p = Path(model_id)
    if p.is_file():
        if not is_whisper_ggml_file(p):
            raise ValueError(f"Файл не является корректной GGML-моделью whisper.cpp: {p}")
        return p.resolve()

    disc = discover_vulkan_models(extra_dirs=extra_dirs)
    for m in disc["models"]:
        if m["id"] == model_id and m.get("local_path"):
            return Path(m["local_path"])

    for item in VULKAN_MODEL_CATALOG:
        if item["id"] == model_id:
            downloaded = hf_hub_download(VULKAN_MODEL_REPO, item["filename"])
            return Path(downloaded).resolve()

    raise ValueError(f"Неизвестная Vulkan-модель: {model_id}")


def _write_float32_to_wav(audio_f32: np.ndarray, wav_path: Path, sampling_rate: int = 16000) -> None:
    clipped = np.clip(audio_f32, -1.0, 1.0)
    pcm16 = (clipped * 32767.0).astype(np.int16)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sampling_rate)
        wf.writeframes(pcm16.tobytes())


def _parse_timestamp_parts(h: str, m: str, s: str, ms: str) -> float:
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def run_vulkan_chunk(
    audio_chunk: np.ndarray,
    model_path: Path,
    device_index: int = 0,
    language: str = "auto",
    cancel_event: Optional[threading.Event] = None,
) -> tuple[list[tuple[float, float, str]], str]:
    """
    Transcribe one 16 kHz mono float32 chunk using whisper-cli.exe on Vulkan GPU.

    Returns (segments_list, detected_language) where each segment is (start_sec, end_sec, text).
    """
    cli_exe = ensure_vulkan_runtime()
    tmp_dir = Path(tempfile.gettempdir()) / f"vtt_vk_{uuid.uuid4().hex[:10]}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    wav_path = tmp_dir / "chunk.wav"
    out_base = tmp_dir / "out"
    json_path = tmp_dir / "out.json"

    try:
        _write_float32_to_wav(audio_chunk, wav_path, sampling_rate=16000)

        cmd = [
            str(cli_exe),
            "-m",
            str(model_path),
            "-f",
            str(wav_path),
            "-l",
            language if language and language != "auto" else "auto",
            "-dev",
            str(device_index),
            "-oj",
            "-of",
            str(out_base),
        ]

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(VULKAN_BIN_DIR),
            creationflags=_creation_flags(),
        )

        stdout_bytes = bytearray()
        stderr_bytes = bytearray()

        def _read_pipe(pipe, target: bytearray) -> None:
            if not pipe:
                return
            for chunk in iter(lambda: pipe.read(4096), b""):
                target.extend(chunk)

        t_out = threading.Thread(target=_read_pipe, args=(proc.stdout, stdout_bytes), daemon=True)
        t_err = threading.Thread(target=_read_pipe, args=(proc.stderr, stderr_bytes), daemon=True)
        t_out.start()
        t_err.start()

        while proc.poll() is None:
            if cancel_event and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise InterruptedError("Отменено пользователем")
            try:
                proc.wait(timeout=0.15)
            except subprocess.TimeoutExpired:
                pass

        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)

        if cancel_event and cancel_event.is_set():
            raise InterruptedError("Отменено пользователем")

        stderr_text = stderr_bytes.decode("utf-8", errors="replace")
        stdout_text = stdout_bytes.decode("utf-8", errors="replace")

        if proc.returncode != 0:
            err_tail = "\n".join(stderr_text.splitlines()[-15:]).strip()
            raise RuntimeError(f"Ошибка Vulkan-движка (код {proc.returncode}): {err_tail}")

        detected_lang = ""
        if json_path.is_file():
            try:
                data = json.loads(json_path.read_text(encoding="utf-8"))
                detected_lang = str(data.get("result", {}).get("language") or "")
                json_segs: list[tuple[float, float, str]] = []
                for item in data.get("transcription", []):
                    offsets = item.get("offsets", {})
                    st = float(offsets.get("from", 0)) / 1000.0
                    en = float(offsets.get("to", 0)) / 1000.0
                    txt = re.sub(r"\s+", " ", str(item.get("text") or "")).strip()
                    if txt:
                        json_segs.append((st, en, txt))
                return json_segs, detected_lang
            except Exception:
                pass

        for ln in stderr_text.splitlines():
            m_lang = re.search(r"auto-detected language:\s*([a-zA-Z-]+)", ln)
            if m_lang:
                detected_lang = m_lang.group(1).lower()
                break

        fallback_segs: list[tuple[float, float, str]] = []
        for raw_line in stdout_text.splitlines():
            m = _SEG_LINE_RE.match(raw_line.strip())
            if m:
                st = _parse_timestamp_parts(m.group(1), m.group(2), m.group(3), m.group(4))
                en = _parse_timestamp_parts(m.group(5), m.group(6), m.group(7), m.group(8))
                txt = re.sub(r"\s+", " ", m.group(9)).strip()
                if txt:
                    fallback_segs.append((st, en, txt))

        return fallback_segs, detected_lang
    finally:
        for p in (wav_path, json_path):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            tmp_dir.rmdir()
        except OSError:
            pass
