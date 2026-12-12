from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from transcriber import (
    LANGUAGE_OPTIONS,
    SUPPORTED_MEDIA_EXTENSIONS,
    build_txt_content,
    detect_compute_devices,
    discover_models,
    format_paragraphs,
    format_timestamped_text,
    get_device_display_name,
    get_model_display_name,
    inspect_media,
    is_allowed_media_extension,
    sanitize_filename,
    save_docx_document,
    save_srt_document,
    save_txt_document,
    transcribe_file,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
UPLOAD_DIR = BASE_DIR / ".uploads"
DATA_DIR = BASE_DIR / ".data"
TRANSCRIPTS_DIR = BASE_DIR / "transcripts"
HISTORY_FILE = DATA_DIR / "jobs.json"
SETTINGS_FILE = DATA_DIR / "settings.json"

for _d in (STATIC_DIR, UPLOAD_DIR, DATA_DIR, TRANSCRIPTS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

_SETTINGS_LOCK = threading.Lock()


def _validate_dir(raw_path: str) -> Path:
    cleaned = raw_path.strip().strip('"').strip("'")
    if not cleaned:
        return TRANSCRIPTS_DIR
    target = Path(cleaned).expanduser()
    if not target.is_absolute():
        target = BASE_DIR / target
    target = target.resolve()
    if target.exists() and not target.is_dir():
        raise ValueError(f"Указанный путь является файлом, а не папкой: {target}")
    target.mkdir(parents=True, exist_ok=True)
    return target


def _read_settings_locked() -> dict[str, Any]:
    if SETTINGS_FILE.is_file():
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _write_settings_locked(data: dict[str, Any]) -> None:
    SETTINGS_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def get_output_dir() -> Path:
    with _SETTINGS_LOCK:
        raw = str(_read_settings_locked().get("output_dir") or "").strip()
    if raw:
        try:
            return _validate_dir(raw)
        except Exception:
            pass
    return TRANSCRIPTS_DIR


def set_output_dir(raw_path: str) -> Path:
    target = _validate_dir(raw_path)
    with _SETTINGS_LOCK:
        data = _read_settings_locked()
        data["output_dir"] = str(target)
        _write_settings_locked(data)
    return target


def get_model_dirs() -> list[str]:
    with _SETTINGS_LOCK:
        raw_list = _read_settings_locked().get("model_dirs", [])
    if not isinstance(raw_list, list):
        return []
    return [str(x) for x in raw_list if isinstance(x, str) and x.strip()]


def add_model_dir(raw_path: str) -> list[str]:
    cleaned = raw_path.strip().strip('"').strip("'")
    if not cleaned:
        raise ValueError("Укажите путь к папке с моделями.")
    target = Path(cleaned).expanduser()
    if not target.is_absolute():
        target = BASE_DIR / target
    target = target.resolve()
    if not target.is_dir():
        raise ValueError(f"Папка не найдена: {target}")
    with _SETTINGS_LOCK:
        data = _read_settings_locked()
        dirs = [str(x) for x in data.get("model_dirs", []) if isinstance(x, str)]
        if str(target) not in dirs:
            dirs.append(str(target))
        data["model_dirs"] = dirs
        _write_settings_locked(data)
    return dirs


def remove_model_dir(raw_path: str) -> list[str]:
    target = str(Path(raw_path.strip()).resolve()) if raw_path.strip() else ""
    with _SETTINGS_LOCK:
        data = _read_settings_locked()
        dirs = [
            str(x) for x in data.get("model_dirs", [])
            if isinstance(x, str) and str(x) != raw_path and str(x) != target
        ]
        data["model_dirs"] = dirs
        _write_settings_locked(data)
    return dirs


def get_preferred_device(dev_info: Optional[dict] = None) -> str:
    info = dev_info or detect_compute_devices()
    valid_ids = {d["id"] for d in info["devices"]}
    with _SETTINGS_LOCK:
        saved = str(_read_settings_locked().get("device") or "").strip()
    if saved and saved in valid_ids:
        return saved
    return info["recommended"]


def set_preferred_device(device_id: str) -> str:
    info = detect_compute_devices()
    valid_ids = {d["id"] for d in info["devices"]}
    cleaned = device_id.strip()
    if cleaned not in valid_ids:
        raise ValueError(f"Устройство недоступно: {device_id}")
    with _SETTINGS_LOCK:
        data = _read_settings_locked()
        data["device"] = cleaned
        _write_settings_locked(data)
    return cleaned


def _format_saved_path(path: Path) -> str:
    try:
        return str(path.relative_to(BASE_DIR))
    except ValueError:
        return str(path)


def unique_output_pair(stem: str, output_dir: Optional[Path] = None) -> tuple[Path, Path]:
    """Return non-colliding .txt and .docx paths inside output_dir."""
    target_dir = output_dir or get_output_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_stem = sanitize_filename(stem)
    candidate_txt = target_dir / f"{safe_stem}.txt"
    candidate_docx = target_dir / f"{safe_stem}.docx"
    counter = 2
    while candidate_txt.exists() or candidate_docx.exists():
        candidate_txt = target_dir / f"{safe_stem} ({counter}).txt"
        candidate_docx = target_dir / f"{safe_stem} ({counter}).docx"
        counter += 1
    return candidate_txt, candidate_docx


def _run_tk_folder_dialog(initial_dir: str) -> str:
    """Open native OS folder picker in a dedicated short-lived Tk process."""
    script = (
        "import sys, tkinter as tk, tkinter.filedialog as fd\n"
        "root = tk.Tk()\n"
        "root.withdraw()\n"
        "root.attributes('-topmost', True)\n"
        "root.update()\n"
        "path = fd.askdirectory(initialdir=sys.argv[1], title='Выберите папку для сохранения транскрипций', mustexist=False)\n"
        "root.destroy()\n"
        "sys.stdout.buffer.write((path or '').encode('utf-8'))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, initial_dir],
        capture_output=True,
        timeout=300,
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout.decode("utf-8", errors="replace").strip()


def _run_tk_save_as_dialog(initial_dir: str, initial_file: str, default_ext: str) -> str:
    """Open native OS Save As dialog in a dedicated short-lived Tk process."""
    script = (
        "import sys, tkinter as tk, tkinter.filedialog as fd\n"
        "root = tk.Tk()\n"
        "root.withdraw()\n"
        "root.attributes('-topmost', True)\n"
        "root.update()\n"
        "path = fd.asksaveasfilename(\n"
        "    initialdir=sys.argv[1],\n"
        "    initialfile=sys.argv[2],\n"
        "    defaultextension=sys.argv[3],\n"
        "    title='Сохранить транскрипцию как...',\n"
        "    filetypes=[\n"
        "        ('Документ Word (*.docx)', '*.docx'),\n"
        "        ('Текстовый файл (*.txt)', '*.txt'),\n"
        "        ('Субтитры (*.srt)', '*.srt'),\n"
        "        ('Все файлы (*.*)', '*.*'),\n"
        "    ],\n"
        ")\n"
        "root.destroy()\n"
        "sys.stdout.buffer.write((path or '').encode('utf-8'))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, initial_dir, initial_file, default_ext],
        capture_output=True,
        timeout=300,
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout.decode("utf-8", errors="replace").strip()


def build_content_disposition(filename: str) -> str:
    """Build RFC 5987 Content-Disposition safe for Cyrillic/Unicode filenames."""
    ascii_name = filename.encode("ascii", "ignore").decode("ascii").strip()
    if not ascii_name or ascii_name.startswith("."):
        ext = Path(filename).suffix or ".txt"
        ascii_name = f"transcript{ext}"
    quoted = urllib.parse.quote(filename, safe="")
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quoted}'


class JobManager:
    """Thread-safe transcription queue, SSE broadcaster, and disk history store."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._subscribers: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = {}
        self._task_queue: queue.Queue[str] = queue.Queue()
        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._load_history()

    def start(self) -> None:
        if self._worker_thread is None or not self._worker_thread.is_alive():
            self._stop_event.clear()
            self._worker_thread = threading.Thread(
                target=self._worker_loop,
                name="transcription-worker",
                daemon=True,
            )
            self._worker_thread.start()

    def shutdown(self) -> None:
        self._stop_event.set()
        for ev in list(self._cancel_events.values()):
            ev.set()
        self._task_queue.put("")

    def _load_history(self) -> None:
        if not HISTORY_FILE.is_file():
            return
        try:
            raw = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict) and item.get("id"):
                        if item.get("status") in ("queued", "inspecting", "loading_model", "transcribing", "cancelling"):
                            item["status"] = "cancelled"
                            item["message"] = "Прервано при закрытии приложения"
                        self._jobs[item["id"]] = item
        except Exception:
            pass

    def _save_history_locked(self) -> None:
        ordered = sorted(
            self._jobs.values(),
            key=lambda j: j.get("created_at", 0.0),
            reverse=True,
        )[:100]
        try:
            HISTORY_FILE.write_text(
                json.dumps(ordered, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def _broadcast(self, job_id: str, event_name: str, data: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers.get(job_id, []))
        payload = {"event": event_name, "data": data}
        for loop, q in subs:
            if not loop.is_closed():
                loop.call_soon_threadsafe(q.put_nowait, payload)

    def subscribe(self, job_id: str, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        with self._lock:
            self._subscribers.setdefault(job_id, []).append((loop, q))
        return q

    def unsubscribe(self, job_id: str, q: asyncio.Queue) -> None:
        with self._lock:
            subs = self._subscribers.get(job_id, [])
            self._subscribers[job_id] = [(lp, item) for lp, item in subs if item is not q]

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            items = sorted(
                self._jobs.values(),
                key=lambda j: j.get("created_at", 0.0),
                reverse=True,
            )
            return [self._public_summary(j) for j in items]

    @staticmethod
    def _public_summary(job: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": job["id"],
            "filename": job["filename"],
            "device": job.get("device", "cpu"),
            "device_label": job.get("device_label") or get_device_display_name(job.get("device", "cpu")),
            "model": job["model"],
            "model_label": job.get("model_label") or get_model_display_name(
                job["model"], backend=job.get("device", "cpu")
            ),
            "language": job["language"],
            "detected_language": job.get("detected_language", ""),
            "status": job["status"],
            "message": job.get("message", ""),
            "progress": job.get("progress", 0.0),
            "duration": job.get("duration", 0.0),
            "processed_seconds": job.get("processed_seconds", 0.0),
            "elapsed_seconds": job.get("elapsed_seconds", 0.0),
            "eta_seconds": job.get("eta_seconds"),
            "speed_x": job.get("speed_x"),
            "started_at": job.get("started_at", 0.0),
            "transcribe_started_at": job.get("transcribe_started_at", 0.0),
            "finished_at": job.get("finished_at", 0.0),
            "media_type": job.get("media_type", "audio"),
            "has_media": bool(job.get("upload_path") and Path(job["upload_path"]).is_file()),
            "auto_save": job.get("auto_save", True),
            "output_dir": job.get("output_dir", ""),
            "saved_dir": job.get("saved_dir", ""),
            "saved_files": job.get("saved_files", {}),
            "segment_count": len(job.get("segments", [])),
            "created_at": job.get("created_at", 0.0),
            "error": job.get("error", ""),
        }

    def get_job(self, job_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None
            copy = dict(job)
            copy["segments"] = list(job.get("segments", []))
            copy["has_media"] = bool(job.get("upload_path") and Path(job["upload_path"]).is_file())
            copy.pop("upload_path", None)
            return copy

    def get_media_path(self, job_id: str) -> Optional[Path]:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None
            raw = job.get("upload_path")
        if not raw:
            return None
        path = Path(raw)
        return path if path.is_file() else None

    def create_job(
        self,
        filename: str,
        upload_path: Path,
        model_id: str,
        language: str,
        auto_save: bool,
        media_type: str,
        duration: float,
        is_external: bool = False,
        output_dir: Optional[str] = None,
        device: str = "cpu",
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex[:12]
        resolved_out = str(_validate_dir(output_dir)) if output_dir else str(get_output_dir())
        backend = "vulkan" if device.startswith("vulkan") else "cpu"
        job = {
            "id": job_id,
            "filename": filename,
            "upload_path": str(upload_path),
            "is_external": is_external,
            "device": device,
            "device_label": get_device_display_name(device),
            "model": model_id,
            "model_label": get_model_display_name(model_id, backend=backend),
            "language": language,
            "detected_language": "",
            "status": "queued",
            "message": "В очереди на распознавание...",
            "progress": 0.0,
            "duration": round(duration, 2),
            "processed_seconds": 0.0,
            "elapsed_seconds": 0.0,
            "eta_seconds": None,
            "speed_x": None,
            "started_at": 0.0,
            "transcribe_started_at": 0.0,
            "finished_at": 0.0,
            "media_type": media_type,
            "auto_save": auto_save,
            "output_dir": resolved_out,
            "saved_dir": "",
            "saved_files": {},
            "segments": [],
            "text": "",
            "timestamped_text": "",
            "created_at": time.time(),
            "error": "",
        }
        with self._lock:
            self._jobs[job_id] = job
            self._cancel_events[job_id] = threading.Event()
            self._save_history_locked()

        self._task_queue.put(job_id)
        return self.get_job(job_id)  # type: ignore[return-value]

    def cancel_job(self, job_id: str) -> Optional[dict[str, Any]]:
        broadcast_event: Optional[str] = None
        broadcast_payload: Optional[dict[str, Any]] = None

        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None
            ev = self._cancel_events.get(job_id)
            if ev:
                ev.set()

            cur_status = job.get("status", "")
            if cur_status == "queued":
                job["status"] = "cancelled"
                job["message"] = "Остановлено пользователем"
                job["eta_seconds"] = None
                job["finished_at"] = time.time()
                self._save_history_locked()
                snapshot = dict(job)
                snapshot.pop("upload_path", None)
                broadcast_event = "cancelled"
                broadcast_payload = snapshot
            elif cur_status in ("inspecting", "loading_model", "transcribing", "cancelling"):
                job["status"] = "cancelling"
                job["message"] = "Остановка распознавания..."
                job["eta_seconds"] = None
                broadcast_event = "status"
                broadcast_payload = {
                    "status": "cancelling",
                    "message": job["message"],
                    "duration": job.get("duration", 0.0),
                    "detected_language": job.get("detected_language", ""),
                    "progress": job.get("progress", 0.0),
                    "processed_seconds": job.get("processed_seconds", 0.0),
                    "elapsed_seconds": job.get("elapsed_seconds", 0.0),
                    "eta_seconds": None,
                    "speed_x": job.get("speed_x"),
                    "started_at": job.get("started_at", 0.0),
                    "transcribe_started_at": job.get("transcribe_started_at", 0.0),
                }

        if broadcast_event and broadcast_payload is not None:
            self._broadcast(job_id, broadcast_event, broadcast_payload)
        return self.get_job(job_id)

    def delete_job(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return False
            ev = self._cancel_events.get(job_id)
            if ev:
                ev.set()
            upload_path = job.get("upload_path")
            is_external = bool(job.get("is_external", False))
            self._jobs.pop(job_id, None)
            self._cancel_events.pop(job_id, None)
            self._save_history_locked()

        if upload_path and not is_external:
            p = Path(upload_path)
            try:
                if p.is_file():
                    p.unlink()
                if p.parent.parent == UPLOAD_DIR and p.parent.exists():
                    p.parent.rmdir()
            except OSError:
                pass
        return True

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                job_id = self._task_queue.get(timeout=0.5)
            except queue.Empty:
                continue

            if not job_id or self._stop_event.is_set():
                break

            with self._lock:
                job = self._jobs.get(job_id)
                cancel_ev = self._cancel_events.get(job_id)
                if not job or job.get("status") == "cancelled" or (cancel_ev and cancel_ev.is_set()):
                    continue
                job["started_at"] = time.time()
                job["transcribe_started_at"] = 0.0
                job["finished_at"] = 0.0
                job["eta_seconds"] = None
                job["speed_x"] = None
                job["processed_seconds"] = 0.0
                upload_path = Path(job["upload_path"])
                model_id = job["model"]
                device_id = job.get("device", "cpu")
                language = job["language"]
                auto_save = job.get("auto_save", True)
                job_output_dir = job.get("output_dir") or ""
                filename = job["filename"]

            def _update_eta_locked(cur: dict[str, Any], audio_done: float, total_dur: float) -> None:
                now = time.time()
                t_start = cur.get("transcribe_started_at") or cur.get("started_at") or now
                elapsed = max(0.0, now - t_start)
                cur["elapsed_seconds"] = round(elapsed, 1)
                if audio_done > cur.get("processed_seconds", 0.0):
                    cur["processed_seconds"] = round(audio_done, 2)
                done = cur.get("processed_seconds", 0.0)
                dur = total_dur or cur.get("duration") or 0.0
                if dur > 0 and elapsed >= 1.5 and done >= 2.0:
                    speed = done / elapsed
                    if speed > 0.05:
                        rem = max(0.0, dur - done)
                        cur["eta_seconds"] = round(rem / speed, 1)
                        cur["speed_x"] = round(speed, 1)

            def on_status(stage: str, payload: dict[str, Any]) -> None:
                if cancel_ev and cancel_ev.is_set():
                    return
                with self._lock:
                    cur = self._jobs.get(job_id)
                    if not cur or cur.get("status") in ("cancelling", "cancelled"):
                        return
                    cur["status"] = stage
                    cur["message"] = payload.get("message", cur["message"])
                    if stage == "transcribing" and not cur.get("transcribe_started_at"):
                        cur["transcribe_started_at"] = time.time()
                    if payload.get("duration"):
                        cur["duration"] = round(float(payload["duration"]), 2)
                    if payload.get("detected_language"):
                        cur["detected_language"] = payload["detected_language"]
                    if payload.get("media_type"):
                        cur["media_type"] = payload["media_type"]
                    if payload.get("progress") is not None:
                        cur["progress"] = max(cur.get("progress", 0.0), float(payload["progress"]))
                    if payload.get("processed_seconds") is not None:
                        _update_eta_locked(
                            cur,
                            float(payload["processed_seconds"]),
                            float(payload.get("duration") or cur.get("duration") or 0.0),
                        )
                    else:
                        t_base = cur.get("started_at") or time.time()
                        cur["elapsed_seconds"] = round(max(0.0, time.time() - t_base), 1)
                    status_payload = {
                        "status": stage,
                        "message": cur["message"],
                        "duration": cur["duration"],
                        "detected_language": cur.get("detected_language", ""),
                        "progress": cur.get("progress", 0.0),
                        "processed_seconds": cur.get("processed_seconds", 0.0),
                        "elapsed_seconds": cur.get("elapsed_seconds", 0.0),
                        "eta_seconds": cur.get("eta_seconds"),
                        "speed_x": cur.get("speed_x"),
                        "started_at": cur.get("started_at", 0.0),
                        "transcribe_started_at": cur.get("transcribe_started_at", 0.0),
                    }
                self._broadcast(job_id, "status", status_payload)

            def on_segment(seg: Any, progress: float) -> None:
                if cancel_ev and cancel_ev.is_set():
                    raise InterruptedError("Остановлено пользователем")
                seg_dict = {
                    "id": seg.id,
                    "start": seg.start,
                    "end": seg.end,
                    "text": seg.text,
                }
                with self._lock:
                    cur = self._jobs.get(job_id)
                    if not cur:
                        return
                    cur["segments"].append(seg_dict)
                    cur["progress"] = progress
                    cur["text"] = format_paragraphs(cur["segments"])
                    cur["timestamped_text"] = format_timestamped_text(cur["segments"])
                    _update_eta_locked(cur, float(seg.end), float(cur.get("duration") or 0.0))
                    seg_payload = {
                        "segment": seg_dict,
                        "progress": progress,
                        "processed_seconds": cur.get("processed_seconds", 0.0),
                        "elapsed_seconds": cur.get("elapsed_seconds", 0.0),
                        "eta_seconds": cur.get("eta_seconds"),
                        "speed_x": cur.get("speed_x"),
                        "transcribe_started_at": cur.get("transcribe_started_at", 0.0),
                    }
                self._broadcast(job_id, "segment", seg_payload)

            try:
                result = transcribe_file(
                    upload_path,
                    model_id=model_id,
                    language=language,
                    on_status=on_status,
                    on_segment=on_segment,
                    cancel_event=cancel_ev,
                    device=device_id,
                    extra_model_dirs=get_model_dirs(),
                )

                if cancel_ev and cancel_ev.is_set():
                    raise InterruptedError("Остановлено пользователем")

                saved_files: dict[str, str] = {}
                saved_dir = ""
                if auto_save:
                    target_dir = _validate_dir(job_output_dir) if job_output_dir else get_output_dir()
                    txt_path, docx_path = unique_output_pair(Path(filename).stem, target_dir)
                    save_txt_document(txt_path, result["segments"], include_timestamps=False)
                    save_docx_document(
                        docx_path,
                        result["segments"],
                        source_filename=filename,
                        language=result["language"],
                        duration=result["duration"],
                        include_timestamps=False,
                    )
                    saved_dir = str(txt_path.parent)
                    saved_files = {
                        "txt": _format_saved_path(txt_path),
                        "docx": _format_saved_path(docx_path),
                    }

                with self._lock:
                    cur = self._jobs.get(job_id)
                    if cur:
                        cur["status"] = "completed"
                        cur["progress"] = 100.0
                        now_ts = time.time()
                        cur["finished_at"] = now_ts
                        cur["eta_seconds"] = 0.0
                        cur["elapsed_seconds"] = round(
                            max(0.0, now_ts - (cur.get("started_at") or cur.get("created_at") or now_ts)),
                            1,
                        )
                        cur["message"] = (
                            "Готово"
                            if result["segments"]
                            else "Готово (речь в файле не обнаружена)"
                        )
                        cur["segments"] = result["segments"]
                        cur["text"] = result["text"]
                        cur["timestamped_text"] = result["timestamped_text"]
                        cur["duration"] = result["duration"]
                        cur["detected_language"] = result["language"]
                        cur["media_type"] = result["media_type"]
                        cur["saved_dir"] = saved_dir
                        cur["saved_files"] = saved_files
                        self._save_history_locked()
                        snapshot = dict(cur)
                        snapshot.pop("upload_path", None)
                    else:
                        snapshot = {}

                if snapshot:
                    self._broadcast(job_id, "completed", snapshot)

            except InterruptedError:
                with self._lock:
                    cur = self._jobs.get(job_id)
                    if cur:
                        now_ts = time.time()
                        cur["status"] = "cancelled"
                        cur["message"] = "Остановлено пользователем"
                        cur["eta_seconds"] = None
                        cur["finished_at"] = now_ts
                        cur["elapsed_seconds"] = round(
                            max(0.0, now_ts - (cur.get("started_at") or cur.get("created_at") or now_ts)),
                            1,
                        )
                        self._save_history_locked()
                        snapshot = dict(cur)
                        snapshot.pop("upload_path", None)
                    else:
                        snapshot = {}
                if snapshot:
                    self._broadcast(job_id, "cancelled", snapshot)

            except Exception as exc:
                with self._lock:
                    cur = self._jobs.get(job_id)
                    if cur:
                        cur["status"] = "error"
                        cur["message"] = f"Ошибка: {exc}"
                        cur["error"] = str(exc)
                        self._save_history_locked()
                        snapshot = dict(cur)
                        snapshot.pop("upload_path", None)
                    else:
                        snapshot = {}
                if snapshot:
                    self._broadcast(job_id, "error", snapshot)


job_manager = JobManager()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    job_manager.start()
    try:
        yield
    finally:
        job_manager.shutdown()


app = FastAPI(title="Голос в текст", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/config")
async def get_config() -> JSONResponse:
    extra_dirs = get_model_dirs()
    dev_info = await asyncio.to_thread(detect_compute_devices)
    active_device = get_preferred_device(dev_info)
    backend = "vulkan" if active_device.startswith("vulkan") else "cpu"
    disc = await asyncio.to_thread(discover_models, extra_dirs, backend)
    return JSONResponse(
        {
            "devices": dev_info["devices"],
            "recommended_device": dev_info["recommended"],
            "active_device": active_device,
            "has_vulkan": dev_info["has_vulkan"],
            "backend": backend,
            "models": disc["models"],
            "recommended_model": disc["recommended"],
            "installed_models_count": disc["installed_count"],
            "other_backend_models": disc.get("other_backend_models", []),
            "other_backend_name": disc.get("other_backend_name", ""),
            "pt_models": disc.get("pt_models", []),
            "model_dirs": extra_dirs,
            "scanned_model_dirs": disc["scanned_dirs"],
            "languages": LANGUAGE_OPTIONS,
            "supported_extensions": sorted(SUPPORTED_MEDIA_EXTENSIONS),
            "transcripts_dir": str(TRANSCRIPTS_DIR),
            "output_dir": str(get_output_dir()),
            "default_output_dir": str(TRANSCRIPTS_DIR),
        }
    )


@app.get("/api/models")
async def scan_models(backend: str = Query("auto")) -> JSONResponse:
    extra_dirs = get_model_dirs()
    if backend == "auto":
        active_device = get_preferred_device()
        target_backend = "vulkan" if active_device.startswith("vulkan") else "cpu"
    else:
        target_backend = "vulkan" if backend.startswith("vulkan") else "cpu"
    disc = await asyncio.to_thread(discover_models, extra_dirs, target_backend)
    return JSONResponse(
        {
            "backend": target_backend,
            "models": disc["models"],
            "recommended_model": disc["recommended"],
            "recommended": disc["recommended"],
            "installed_models_count": disc["installed_count"],
            "installed_count": disc["installed_count"],
            "other_backend_models": disc.get("other_backend_models", []),
            "other_backend_name": disc.get("other_backend_name", ""),
            "pt_models": disc.get("pt_models", []),
            "model_dirs": extra_dirs,
            "scanned_model_dirs": disc["scanned_dirs"],
        }
    )


class ModelDirRequest(BaseModel):
    path: str = ""
    browse: bool = False
    backend: str = "auto"


@app.post("/api/model-dirs")
async def add_custom_model_dir(payload: ModelDirRequest) -> JSONResponse:
    target_backend = (
        ("vulkan" if get_preferred_device().startswith("vulkan") else "cpu")
        if payload.backend == "auto"
        else ("vulkan" if payload.backend.startswith("vulkan") else "cpu")
    )
    raw = payload.path
    if payload.browse:
        initial = str(BASE_DIR)
        raw = await asyncio.to_thread(_run_tk_folder_dialog, initial)
        if not raw:
            extra_dirs = get_model_dirs()
            disc = await asyncio.to_thread(discover_models, extra_dirs, target_backend)
            return JSONResponse({"cancelled": True, "backend": target_backend, "model_dirs": extra_dirs, **disc})
    try:
        dirs = await asyncio.to_thread(add_model_dir, raw)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    disc = await asyncio.to_thread(discover_models, dirs, target_backend)
    return JSONResponse({"cancelled": False, "backend": target_backend, "model_dirs": dirs, **disc})


@app.delete("/api/model-dirs")
async def delete_custom_model_dir(
    path: str = Query(...),
    backend: str = Query("auto"),
) -> JSONResponse:
    target_backend = (
        ("vulkan" if get_preferred_device().startswith("vulkan") else "cpu")
        if backend == "auto"
        else ("vulkan" if backend.startswith("vulkan") else "cpu")
    )
    dirs = await asyncio.to_thread(remove_model_dir, path)
    disc = await asyncio.to_thread(discover_models, dirs, target_backend)
    return JSONResponse({"backend": target_backend, "model_dirs": dirs, **disc})


class SettingsUpdateRequest(BaseModel):
    output_dir: Optional[str] = None
    device: Optional[str] = None


@app.post("/api/settings")
async def update_settings(payload: SettingsUpdateRequest) -> JSONResponse:
    try:
        out_dir = (
            await asyncio.to_thread(set_output_dir, payload.output_dir)
            if payload.output_dir is not None
            else get_output_dir()
        )
        active_dev = (
            await asyncio.to_thread(set_preferred_device, payload.device)
            if payload.device is not None
            else get_preferred_device()
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Некорректная настройка: {exc}") from exc
    return JSONResponse(
        {
            "output_dir": str(out_dir),
            "default_output_dir": str(TRANSCRIPTS_DIR),
            "device": active_dev,
        }
    )


class BrowseFolderRequest(BaseModel):
    apply: bool = True


@app.post("/api/browse-folder")
async def browse_output_folder(payload: BrowseFolderRequest | None = None) -> JSONResponse:
    apply_choice = True if payload is None else payload.apply
    current_dir = str(get_output_dir())
    selected = await asyncio.to_thread(_run_tk_folder_dialog, current_dir)
    if not selected:
        return JSONResponse({"cancelled": True, "path": "", "output_dir": current_dir})
    try:
        target = await asyncio.to_thread(
            set_output_dir if apply_choice else _validate_dir,
            selected,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Не удалось выбрать папку: {exc}") from exc
    return JSONResponse({"cancelled": False, "path": str(target), "output_dir": str(target)})


@app.get("/api/jobs")
async def list_jobs() -> JSONResponse:
    return JSONResponse({"jobs": job_manager.list_jobs()})


@app.post("/api/transcribe")
async def upload_and_transcribe(
    file: UploadFile = File(...),
    model: str = Form("small"),
    language: str = Form("auto"),
    auto_save: bool = Form(True),
    output_dir: str = Form(""),
    device: str = Form(""),
) -> JSONResponse:
    orig_name = Path(file.filename or "audio.wav").name
    ext = Path(orig_name).suffix.lower()
    if not is_allowed_media_extension(ext):
        raise HTTPException(
            status_code=400,
            detail=f"Формат «{ext or 'без расширения'}» не поддерживается. Нужен аудио- или видеофайл.",
        )

    temp_dir = UPLOAD_DIR / uuid.uuid4().hex[:10]
    temp_dir.mkdir(parents=True, exist_ok=True)
    safe_name = sanitize_filename(Path(orig_name).stem) + ext
    dest_path = temp_dir / safe_name

    try:
        with dest_path.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
    finally:
        await file.close()

    try:
        media_info = await asyncio.to_thread(inspect_media, dest_path)
    except Exception as exc:
        try:
            dest_path.unlink(missing_ok=True)
            temp_dir.rmdir()
        except OSError:
            pass
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        validated_out_dir = str(_validate_dir(output_dir)) if output_dir.strip() else None
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Некорректная папка сохранения: {exc}") from exc

    chosen_device = device.strip() or get_preferred_device()
    job = job_manager.create_job(
        filename=orig_name,
        upload_path=dest_path,
        model_id=model,
        language=language,
        auto_save=auto_save,
        media_type=media_info.media_type,
        duration=media_info.duration,
        output_dir=validated_out_dir,
        device=chosen_device,
    )
    return JSONResponse({"job": job})


@app.post("/api/transcribe-raw")
async def upload_raw_and_transcribe(
    request: Request,
    filename: str = Query("audio.wav"),
    model: str = Query("small"),
    language: str = Query("auto"),
    auto_save: bool = Query(True),
    output_dir: str = Query(""),
    device: str = Query(""),
) -> JSONResponse:
    """Single-pass streaming upload without %TEMP% spooling or size limits (ideal for 2+ hour files)."""
    orig_name = Path(filename).name
    ext = Path(orig_name).suffix.lower()
    if not is_allowed_media_extension(ext):
        raise HTTPException(
            status_code=400,
            detail=f"Формат «{ext or 'без расширения'}» не поддерживается. Нужен аудио- или видеофайл.",
        )

    temp_dir = UPLOAD_DIR / uuid.uuid4().hex[:10]
    temp_dir.mkdir(parents=True, exist_ok=True)
    safe_name = sanitize_filename(Path(orig_name).stem) + ext
    dest_path = temp_dir / safe_name

    try:
        with dest_path.open("wb") as out:
            async for chunk in request.stream():
                if chunk:
                    out.write(chunk)
    except Exception as exc:
        try:
            dest_path.unlink(missing_ok=True)
            temp_dir.rmdir()
        except OSError:
            pass
        raise HTTPException(status_code=400, detail=f"Ошибка загрузки файла: {exc}") from exc

    try:
        media_info = await asyncio.to_thread(inspect_media, dest_path)
    except Exception as exc:
        try:
            dest_path.unlink(missing_ok=True)
            temp_dir.rmdir()
        except OSError:
            pass
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        validated_out_dir = str(_validate_dir(output_dir)) if output_dir.strip() else None
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Некорректная папка сохранения: {exc}") from exc

    chosen_device = device.strip() or get_preferred_device()
    job = job_manager.create_job(
        filename=orig_name,
        upload_path=dest_path,
        model_id=model,
        language=language,
        auto_save=auto_save,
        media_type=media_info.media_type,
        duration=media_info.duration,
        output_dir=validated_out_dir,
        device=chosen_device,
    )
    return JSONResponse({"job": job})


class LocalPathRequest(BaseModel):
    path: str
    model: str = "small"
    language: str = "auto"
    auto_save: bool = True
    output_dir: str = ""
    device: str = ""


@app.post("/api/transcribe-path")
async def transcribe_local_path(payload: LocalPathRequest) -> JSONResponse:
    """Transcribe a file directly from local disk without copying (zero extra disk usage)."""
    cleaned = payload.path.strip().strip('"').strip("'")
    if not cleaned:
        raise HTTPException(status_code=400, detail="Укажите путь к аудио- или видеофайлу.")

    src = Path(cleaned)
    if not src.is_file():
        raise HTTPException(status_code=404, detail=f"Файл не найден: {src}")

    if not is_allowed_media_extension(src.suffix):
        raise HTTPException(
            status_code=400,
            detail=f"Формат «{src.suffix or 'без расширения'}» не поддерживается.",
        )

    try:
        validated_out_dir = str(_validate_dir(payload.output_dir)) if payload.output_dir.strip() else None
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Некорректная папка сохранения: {exc}") from exc

    try:
        media_info = await asyncio.to_thread(inspect_media, src)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    chosen_device = payload.device.strip() or get_preferred_device()
    job = job_manager.create_job(
        filename=src.name,
        upload_path=src,
        model_id=payload.model,
        language=payload.language,
        auto_save=payload.auto_save,
        media_type=media_info.media_type,
        duration=media_info.duration,
        is_external=True,
        output_dir=validated_out_dir,
        device=chosen_device,
    )
    return JSONResponse({"job": job})


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str) -> JSONResponse:
    job = job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    return JSONResponse({"job": job})


@app.get("/api/jobs/{job_id}/events")
async def stream_job_events(job_id: str) -> StreamingResponse:
    job = job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Задача не найдена")

    loop = asyncio.get_running_loop()
    sub_queue = job_manager.subscribe(job_id, loop)

    async def event_generator():
        try:
            # Push immediate snapshot so clients never miss prior segments
            current = job_manager.get_job(job_id)
            if current:
                yield f"event: snapshot\ndata: {json.dumps(current, ensure_ascii=False)}\n\n"
                if current["status"] in ("completed", "error", "cancelled"):
                    return

            while True:
                try:
                    msg = await asyncio.wait_for(sub_queue.get(), timeout=15.0)
                    ev_name = msg["event"]
                    data_json = json.dumps(msg["data"], ensure_ascii=False)
                    yield f"event: {ev_name}\ndata: {data_json}\n\n"
                    if ev_name in ("completed", "error", "cancelled"):
                        return
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            job_manager.unsubscribe(job_id, sub_queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str) -> JSONResponse:
    job = job_manager.cancel_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    return JSONResponse({"ok": True, "job": job})


@app.delete("/api/jobs/{job_id}")
async def delete_job(job_id: str) -> JSONResponse:
    if not job_manager.delete_job(job_id):
        raise HTTPException(status_code=404, detail="Задача не найдена")
    return JSONResponse({"ok": True})


@app.get("/api/jobs/{job_id}/media")
async def get_job_media(job_id: str) -> FileResponse:
    media_path = job_manager.get_media_path(job_id)
    if not media_path:
        raise HTTPException(status_code=404, detail="Медиафайл недоступен")
    guessed_type, _ = mimetypes.guess_type(str(media_path))
    return FileResponse(media_path, media_type=guessed_type or "application/octet-stream")


@app.get("/api/jobs/{job_id}/export")
async def export_job(
    job_id: str,
    fmt: str = Query("txt", pattern="^(txt|docx|srt)$"),
    timestamps: bool = Query(False),
) -> Response:
    job = job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Задача не найдена")

    segments = job.get("segments", [])
    stem = sanitize_filename(Path(job["filename"]).stem)

    if fmt == "txt":
        content = build_txt_content(segments, include_timestamps=timestamps)
        return Response(
            content=content.encode("utf-8"),
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": build_content_disposition(f"{stem}.txt")},
        )

    if fmt == "srt":
        from transcriber import format_srt
        content = format_srt(segments)
        return Response(
            content=content.encode("utf-8"),
            media_type="application/x-subrip; charset=utf-8",
            headers={"Content-Disposition": build_content_disposition(f"{stem}.srt")},
        )

    # docx
    temp_docx = DATA_DIR / f"_export_{job_id}.docx"
    save_docx_document(
        temp_docx,
        segments,
        source_filename=job["filename"],
        language=job.get("detected_language") or job.get("language"),
        duration=job.get("duration"),
        include_timestamps=timestamps,
    )
    data = temp_docx.read_bytes()
    try:
        temp_docx.unlink(missing_ok=True)
    except OSError:
        pass

    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": build_content_disposition(f"{stem}.docx")},
    )


class SaveJobRequest(BaseModel):
    browse: bool = True
    fmt: str = "docx"
    timestamps: bool = False
    target_dir: str = ""
    custom_text: Optional[str] = None


def _write_single_export_file(
    dest_path: Path,
    job: dict[str, Any],
    fmt: str,
    timestamps: bool,
    custom_text: Optional[str],
) -> None:
    from docx import Document
    from docx.shared import Pt, RGBColor
    from transcriber import format_srt, format_timestamp

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    segments = job.get("segments", [])

    if fmt == "srt":
        dest_path.write_text(format_srt(segments), encoding="utf-8")
        return

    if fmt == "txt":
        content = (
            custom_text
            if custom_text is not None
            else build_txt_content(segments, include_timestamps=timestamps)
        )
        dest_path.write_text(content, encoding="utf-8")
        return

    # docx
    if custom_text is None:
        save_docx_document(
            dest_path,
            segments,
            source_filename=job["filename"],
            language=job.get("detected_language") or job.get("language"),
            duration=job.get("duration"),
            include_timestamps=timestamps,
        )
        return

    doc = Document()
    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Calibri"
    normal_style.font.size = Pt(11.5)
    heading = doc.add_heading(job["filename"] or "Расшифровка", level=1)
    for run in heading.runs:
        run.font.name = "Calibri"

    meta_parts = []
    lang = job.get("detected_language") or job.get("language")
    dur = job.get("duration")
    if lang:
        meta_parts.append(f"Язык: {lang}")
    if dur:
        meta_parts.append(f"Длительность: {format_timestamp(dur)}")
    if meta_parts:
        mp = doc.add_paragraph(" • ".join(meta_parts))
        for run in mp.runs:
            run.font.size = Pt(9.5)
            run.font.color.rgb = RGBColor(110, 118, 129)

    for block in custom_text.split("\n\n"):
        if block.strip():
            p = doc.add_paragraph(block.strip())
            p.paragraph_format.space_after = Pt(8)
    doc.save(str(dest_path))


@app.post("/api/jobs/{job_id}/save")
async def save_job_to_disk(job_id: str, payload: SaveJobRequest) -> JSONResponse:
    job = job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Задача не найдена")

    stem = sanitize_filename(Path(job["filename"]).stem)
    req_fmt = payload.fmt.lower()
    if req_fmt not in ("txt", "docx", "srt"):
        raise HTTPException(status_code=400, detail="Поддерживаются форматы txt, docx, srt")

    if payload.browse:
        initial_dir = str(get_output_dir())
        initial_file = f"{stem}.{req_fmt}"
        chosen = await asyncio.to_thread(
            _run_tk_save_as_dialog,
            initial_dir,
            initial_file,
            f".{req_fmt}",
        )
        if not chosen:
            return JSONResponse({"cancelled": True, "path": ""})
        dest_path = Path(chosen)
        ext_fmt = dest_path.suffix.lower().lstrip(".")
        fmt_to_write = ext_fmt if ext_fmt in ("txt", "docx", "srt") else req_fmt
        if dest_path.suffix.lower() != f".{fmt_to_write}":
            dest_path = dest_path.with_suffix(f".{fmt_to_write}")
        await asyncio.to_thread(
            _write_single_export_file,
            dest_path,
            job,
            fmt_to_write,
            payload.timestamps,
            payload.custom_text,
        )
        return JSONResponse(
            {
                "cancelled": False,
                "path": str(dest_path),
                "dir": str(dest_path.parent),
            }
        )

    # Save directly to target_dir (or configured output_dir) without dialog
    try:
        target_dir = _validate_dir(payload.target_dir) if payload.target_dir.strip() else get_output_dir()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Некорректная папка: {exc}") from exc

    txt_path, docx_path = unique_output_pair(stem, target_dir)
    await asyncio.to_thread(
        _write_single_export_file,
        txt_path,
        job,
        "txt",
        payload.timestamps,
        payload.custom_text,
    )
    await asyncio.to_thread(
        _write_single_export_file,
        docx_path,
        job,
        "docx",
        payload.timestamps,
        payload.custom_text,
    )
    saved_files = {
        "txt": _format_saved_path(txt_path),
        "docx": _format_saved_path(docx_path),
    }
    return JSONResponse(
        {
            "cancelled": False,
            "dir": str(target_dir),
            "saved_files": saved_files,
        }
    )


class OpenFolderRequest(BaseModel):
    path: str = ""


@app.post("/api/open-transcripts")
async def open_transcripts_folder(payload: OpenFolderRequest | None = None) -> JSONResponse:
    raw = (payload.path if payload else "").strip()
    if raw:
        try:
            target = _validate_dir(raw)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        target = get_output_dir()
        target.mkdir(parents=True, exist_ok=True)

    if sys.platform.startswith("win"):
        os.startfile(str(target))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])
    return JSONResponse({"ok": True, "path": str(target)})


def find_free_port(preferred: int = 8765) -> int:
    for port in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def main() -> None:
    import argparse
    import webbrowser

    parser = argparse.ArgumentParser(description="Веб-приложение для транскрибации аудио и видео")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    port = args.port or find_free_port(8765)
    url = f"http://{args.host}:{port}"
    print(f"Сервер запущен: {url}")
    print(f"Документы сохраняются в: {get_output_dir()}")

    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    uvicorn.run(app, host=args.host, port=port, log_level="warning", timeout_keep_alive=60)


if __name__ == "__main__":
    main()
