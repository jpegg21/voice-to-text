from __future__ import annotations

import argparse
import sys
from pathlib import Path

from transcriber import (
    format_timestamp,
    is_allowed_media_extension,
    save_docx_document,
    save_srt_document,
    save_txt_document,
    transcribe_file,
)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="Транскрибация аудио и видеофайлов в .txt / .docx / .srt"
    )
    parser.add_argument(
        "files",
        nargs="+",
        help="Путь к одному или нескольким аудио/видеофайлам",
    )
    parser.add_argument(
        "--model",
        default="small",
        help="Модель Whisper (tiny, base, small, medium, large-v3, large-v3-turbo, repo/id или путь)",
    )
    parser.add_argument(
        "--device",
        default="cpu",
        help="Устройство: cpu или vulkan:0 / vulkan:1 (видеокарта через Vulkan)",
    )
    parser.add_argument(
        "--language",
        default="auto",
        help="Код языка речи (ru, en, uk, ... или auto)",
    )
    parser.add_argument(
        "--formats",
        nargs="+",
        default=["txt", "docx"],
        choices=["txt", "docx", "srt"],
        help="Форматы выходных документов (по умолчанию: txt docx)",
    )
    parser.add_argument(
        "--timestamps",
        action="store_true",
        help="Включать таймкоды в .txt и .docx",
    )
    parser.add_argument(
        "--output-dir",
        default="",
        help="Папка для сохранения (по умолчанию: рядом с исходным файлом)",
    )
    args = parser.parse_args()

    out_dir = Path(args.output_dir) if args.output_dir else None
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)

    had_errors = False

    for raw_path in args.files:
        src = Path(raw_path)
        if not src.is_file():
            print(f"[Ошибка] Файл не найден: {src}", file=sys.stderr)
            had_errors = True
            continue

        if not is_allowed_media_extension(src.suffix):
            print(
                f"[Пропуск] Неподдерживаемый тип файла: {src.name}",
                file=sys.stderr,
            )
            had_errors = True
            continue

        print(f"\n=== Обработка: {src.name} ===")

        def on_status(stage: str, payload: dict) -> None:
            msg = payload.get("message", stage)
            print(f"[{stage}] {msg}")

        def on_segment(seg, progress: float) -> None:
            print(f"  [{format_timestamp(seg.start)} -> {format_timestamp(seg.end)}] ({progress:.0f}%) {seg.text}")

        try:
            result = transcribe_file(
                src,
                model_id=args.model,
                language=args.language,
                on_status=on_status,
                on_segment=on_segment,
                device=args.device,
            )
        except Exception as exc:
            print(f"[Ошибка] {src.name}: {exc}", file=sys.stderr)
            had_errors = True
            continue

        target_base_dir = out_dir if out_dir else src.parent
        saved: list[Path] = []

        if "txt" in args.formats:
            p = save_txt_document(
                target_base_dir / f"{src.stem}.txt",
                result["segments"],
                include_timestamps=args.timestamps,
            )
            saved.append(p)

        if "docx" in args.formats:
            p = save_docx_document(
                target_base_dir / f"{src.stem}.docx",
                result["segments"],
                source_filename=src.name,
                language=result["language"],
                duration=result["duration"],
                include_timestamps=args.timestamps,
            )
            saved.append(p)

        if "srt" in args.formats:
            p = save_srt_document(
                target_base_dir / f"{src.stem}.srt",
                result["segments"],
            )
            saved.append(p)

        print("\n--- Готовый текст ---")
        print(result["text"] or "(Речь не обнаружена)")
        print("--- Сохранено в файлы ---")
        for p in saved:
            print(f"  {p}")

    return 1 if had_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
