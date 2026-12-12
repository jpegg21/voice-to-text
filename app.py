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
    format_paragraphs,
    format_timestamped_text,
    get_models_status,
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

for _d in (STATIC_DIR, UPLOAD_DIR, DATA_DIR, TRANSCRIPTS_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def unique_output_pair(stem: str) -> tuple[Path, Path]:
    """Return non-colliding .txt and .docx paths inside TRANSCRIPTS_DIR."""
    safe_stem = sanitize_filename(stem)
    candidate_txt = TRANSCRIPTS_DIR / f"{safe_stem}.txt"
    candidate_docx = TRANSCRIPTS_DIR / f"{safe_stem}.docx"
    counter = 2
    while candidate_txt.exists() or candidate_docx.exists():
        candidate_txt = TRANSCRIPTS_DIR / f"{safe_stem} ({counter}).txt"
        candidate_docx = TRANSCRIPTS_DIR / f"{safe_stem} ({counter}).docx"
        counter += 1
    return candidate_txt, candidate_docx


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
                        if item.get("status") in ("queued", "inspecting", "loading_model", "transcribing"):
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
            "model": job["model"],
            "language": job["language"],
            "detected_language": job.get("detected_language", ""),
            "status": job["status"],
            "message": job.get("message", ""),
            "progress": job.get("progress", 0.0),
            "duration": job.get("duration", 0.0),
            "media_type": job.get("media_type", "audio"),
            "has_media": bool(job.get("upload_path") and Path(job["upload_path"]).is_file()),
            "auto_save": job.get("auto_save", True),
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
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex[:12]
        job = {
            "id": job_id,
            "filename": filename,
            "upload_path": str(upload_path),
            "is_external": is_external,
            "model": model_id,
            "language": language,
            "detected_language": "",
            "status": "queued",
            "message": "В очереди на распознавание...",
            "progress": 0.0,
            "duration": round(duration, 2),
            "media_type": media_type,
            "auto_save": auto_save,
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

    def cancel_job(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return False
            ev = self._cancel_events.get(job_id)
            if ev:
                ev.set()
            if job["status"] == "queued":
                job["status"] = "cancelled"
                job["message"] = "Отменено пользователем"
                self._save_history_locked()
                snapshot = dict(job)
                snapshot.pop("upload_path", None)
            else:
                snapshot = None
        if snapshot is not None:
            self._broadcast(job_id, "cancelled", snapshot)
        return True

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
                upload_path = Path(job["upload_path"])
                model_id = job["model"]
                language = job["language"]
                auto_save = job.get("auto_save", True)
                filename = job["filename"]

            def on_status(stage: str, payload: dict[str, Any]) -> None:
                with self._lock:
                    cur = self._jobs.get(job_id)
                    if not cur:
                        return
                    cur["status"] = stage
                    cur["message"] = payload.get("message", cur["message"])
                    if payload.get("duration"):
                        cur["duration"] = round(float(payload["duration"]), 2)
                    if payload.get("detected_language"):
                        cur["detected_language"] = payload["detected_language"]
                    if payload.get("media_type"):
                        cur["media_type"] = payload["media_type"]
                self._broadcast(
                    job_id,
                    "status",
                    {
                        "status": stage,
                        "message": payload.get("message", ""),
                        "duration": payload.get("duration", 0.0),
                        "detected_language": payload.get("detected_language", ""),
                    },
                )

            def on_segment(seg: Any, progress: float) -> None:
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
                self._broadcast(
                    job_id,
                    "segment",
                    {
                        "segment": seg_dict,
                        "progress": progress,
                    },
                )

            try:
                result = transcribe_file(
                    upload_path,
                    model_id=model_id,
                    language=language,
                    on_status=on_status,
                    on_segment=on_segment,
                    cancel_event=cancel_ev,
                )

                saved_files: dict[str, str] = {}
                if auto_save:
                    txt_path, docx_path = unique_output_pair(Path(filename).stem)
                    save_txt_document(txt_path, result["segments"], include_timestamps=False)
                    save_docx_document(
                        docx_path,
                        result["segments"],
                        source_filename=filename,
                        language=result["language"],
                        duration=result["duration"],
                        include_timestamps=False,
                    )
                    saved_files = {
                        "txt": str(txt_path.relative_to(BASE_DIR)),
                        "docx": str(docx_path.relative_to(BASE_DIR)),
                    }

                with self._lock:
                    cur = self._jobs.get(job_id)
                    if cur:
                        cur["status"] = "completed"
                        cur["progress"] = 100.0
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
                        cur["status"] = "cancelled"
                        cur["message"] = "Распознавание отменено"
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
    return JSONResponse(
        {
            "models": get_models_status(),
            "languages": LANGUAGE_OPTIONS,
            "supported_extensions": sorted(SUPPORTED_MEDIA_EXTENSIONS),
            "transcripts_dir": str(TRANSCRIPTS_DIR),
        }
    )


@app.get("/api/jobs")
async def list_jobs() -> JSONResponse:
    return JSONResponse({"jobs": job_manager.list_jobs()})


@app.post("/api/transcribe")
async def upload_and_transcribe(
    file: UploadFile = File(...),
    model: str = Form("small"),
    language: str = Form("auto"),
    auto_save: bool = Form(True),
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

    job = job_manager.create_job(
        filename=orig_name,
        upload_path=dest_path,
        model_id=model,
        language=language,
        auto_save=auto_save,
        media_type=media_info.media_type,
        duration=media_info.duration,
    )
    return JSONResponse({"job": job})


@app.post("/api/transcribe-raw")
async def upload_raw_and_transcribe(
    request: Request,
    filename: str = Query("audio.wav"),
    model: str = Query("small"),
    language: str = Query("auto"),
    auto_save: bool = Query(True),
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

    job = job_manager.create_job(
        filename=orig_name,
        upload_path=dest_path,
        model_id=model,
        language=language,
        auto_save=auto_save,
        media_type=media_info.media_type,
        duration=media_info.duration,
    )
    return JSONResponse({"job": job})


class LocalPathRequest(BaseModel):
    path: str
    model: str = "small"
    language: str = "auto"
    auto_save: bool = True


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
        media_info = await asyncio.to_thread(inspect_media, src)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    job = job_manager.create_job(
        filename=src.name,
        upload_path=src,
        model_id=payload.model,
        language=payload.language,
        auto_save=payload.auto_save,
        media_type=media_info.media_type,
        duration=media_info.duration,
        is_external=True,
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
    if not job_manager.cancel_job(job_id):
        raise HTTPException(status_code=404, detail="Задача не найдена")
    return JSONResponse({"ok": True})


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


@app.post("/api/open-transcripts")
async def open_transcripts_folder() -> JSONResponse:
    TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    if sys.platform.startswith("win"):
        os.startfile(str(TRANSCRIPTS_DIR))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(TRANSCRIPTS_DIR)])
    else:
        subprocess.Popen(["xdg-open", str(TRANSCRIPTS_DIR)])
    return JSONResponse({"ok": True, "path": str(TRANSCRIPTS_DIR)})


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
    print(f"Документы сохраняются в: {TRANSCRIPTS_DIR}")

    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    uvicorn.run(app, host=args.host, port=port, log_level="warning", timeout_keep_alive=60)


if __name__ == "__main__":
    main()
