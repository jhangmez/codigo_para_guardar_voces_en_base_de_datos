"""Une datasets exportados por compañeros (directorios o .zip) en un dataset listo para Whisper Tiny."""

from __future__ import annotations

import argparse
from collections import Counter
import contextlib
import csv
import io
import json
from pathlib import Path, PurePosixPath
import random
import shutil
import sqlite3
import sys
import zipfile

import audio_utils
from storage import CSV_COLUMNS


class MergeError(Exception):
    """Error al validar o unir datasets."""


def _validate_zip_member_path(member_name: str) -> PurePosixPath:
    """Valida rutas dentro de un ZIP para prevenir Zip Slip y rutas absolutas."""
    if not member_name or "\\" in member_name or member_name.startswith("/"):
        raise MergeError(f"Ruta insegura dentro del ZIP: {member_name!r}")
    posix = PurePosixPath(member_name)
    if posix.is_absolute() or ".." in posix.parts:
        raise MergeError(f"Ruta insegura dentro del ZIP (traversal): {member_name!r}")
    return posix


def _read_csv_rows(csv_text: str, source_label: str) -> list[dict]:
    reader = csv.DictReader(io.StringIO(csv_text, newline=""))
    if not reader.fieldnames or "file_name" not in reader.fieldnames or "transcription" not in reader.fieldnames:
        raise MergeError(f"{source_label}: metadata.csv no contiene las columnas mínimas 'file_name' y 'transcription'.")
    return [dict(row) for row in reader]


def _collect_from_directory(speaker_dir: Path) -> list[tuple[dict, bytes, str]]:
    csv_path = speaker_dir / "metadata.csv"
    if not csv_path.is_file():
        raise MergeError(f"No se encontró metadata.csv en {speaker_dir}")

    rows = _read_csv_rows(csv_path.read_text(encoding="utf-8-sig"), str(csv_path))
    collected: list[tuple[dict, bytes, str]] = []
    base = speaker_dir.resolve()
    for row in rows:
        rel_audio = (row.get("file_name") or "").strip().replace("\\", "/")
        if not rel_audio or rel_audio.startswith("/") or ".." in PurePosixPath(rel_audio).parts:
            raise MergeError(f"{csv_path}: ruta de audio inválida {rel_audio!r}")
        wav_path = (base / rel_audio).resolve()
        if not wav_path.is_relative_to(base) or not wav_path.is_file():
            raise MergeError(f"{csv_path}: falta el archivo de audio {rel_audio!r}")
        collected.append((row, wav_path.read_bytes(), f"{speaker_dir.name}/{rel_audio}"))
    return collected


def _collect_from_zip(zip_path: Path) -> list[tuple[dict, bytes, str]]:
    collected: list[tuple[dict, bytes, str]] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        safe_members: dict[str, str] = {}
        metadata_candidates: list[str] = []

        for info in zf.infolist():
            if info.is_dir():
                continue
            posix = _validate_zip_member_path(info.filename)
            norm = posix.as_posix()
            safe_members[norm] = info.filename
            if posix.name == "metadata.csv":
                metadata_candidates.append(norm)

        if not metadata_candidates:
            raise MergeError(f"{zip_path}: no se encontró ningún metadata.csv dentro del ZIP.")

        for meta_norm in sorted(metadata_candidates):
            meta_posix = PurePosixPath(meta_norm)
            root_prefix = meta_posix.parent.as_posix()
            csv_text = zf.read(safe_members[meta_norm]).decode("utf-8-sig")
            rows = _read_csv_rows(csv_text, f"{zip_path.name}:{meta_norm}")
            for row in rows:
                rel_audio = (row.get("file_name") or "").strip().replace("\\", "/")
                rel_posix = _validate_zip_member_path(rel_audio)
                member_norm = (
                    rel_posix.as_posix()
                    if root_prefix in ("", ".")
                    else f"{root_prefix}/{rel_posix.as_posix()}"
                )
                if member_norm not in safe_members:
                    raise MergeError(f"{zip_path.name}: falta el audio {member_norm!r} referenciado en {meta_norm}.")
                wav_bytes = zf.read(safe_members[member_norm])
                collected.append((row, wav_bytes, f"{zip_path.name}:{member_norm}"))
    return collected


def _discover_sources(sources: list[Path], input_dir: Path | None) -> list[Path]:
    discovered: list[Path] = []
    seen_resolved: set[Path] = set()

    def add_src(p: Path) -> None:
        rp = p.resolve()
        if rp not in seen_resolved:
            seen_resolved.add(rp)
            discovered.append(p)

    for src in sources:
        if not src.exists():
            raise MergeError(f"La fuente no existe: {src}")
        add_src(src)

    if input_dir is not None:
        if not input_dir.is_dir():
            raise MergeError(f"--input-dir no es un directorio válido: {input_dir}")
        for child in sorted(input_dir.iterdir()):
            if child.is_dir() and (child / "metadata.csv").is_file():
                add_src(child)
            elif child.is_file() and child.suffix.lower() == ".zip":
                add_src(child)

    if not discovered:
        raise MergeError("No se especificaron fuentes ni se encontraron datasets en --input-dir.")
    return discovered


def _write_split(
    split_dir: Path,
    items: list[tuple[dict, bytes]],
    fmt: str,
) -> None:
    audio_dir = split_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)

    rows: list[dict] = []
    for row, wav_bytes in items:
        out_name = Path(row["file_name"]).name
        (audio_dir / out_name).write_bytes(wav_bytes)
        rows.append(row)

    if fmt == "csv":
        buf = io.StringIO(newline="")
        writer = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
        (split_dir / "metadata.csv").write_text(buf.getvalue(), encoding="utf-8")
    elif fmt == "jsonl":
        lines = [json.dumps(row, ensure_ascii=False) for row in rows]
        content = ("\n".join(lines) + "\n") if lines else ""
        (split_dir / "metadata.jsonl").write_text(content, encoding="utf-8")
    else:
        raise MergeError(f"Formato no soportado: {fmt}")


def _write_unified_sqlite(sqlite_path: Path, items: list[tuple[dict, bytes, str]]) -> None:
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    if sqlite_path.exists():
        sqlite_path.unlink()

    with contextlib.closing(sqlite3.connect(sqlite_path)) as conn:
        conn.execute(
            """
            CREATE TABLE recordings (
                split TEXT NOT NULL,
                speaker_id TEXT NOT NULL,
                phrase_id TEXT NOT NULL,
                file_name TEXT NOT NULL,
                transcription TEXT NOT NULL,
                category TEXT NOT NULL,
                language TEXT NOT NULL,
                task TEXT NOT NULL,
                duration_s REAL NOT NULL,
                raw_duration_s REAL NOT NULL,
                num_samples INTEGER NOT NULL,
                raw_num_samples INTEGER NOT NULL,
                sample_rate INTEGER NOT NULL,
                bit_depth INTEGER NOT NULL,
                channels INTEGER NOT NULL,
                peak_int16 INTEGER NOT NULL,
                peak_dbfs REAL NOT NULL,
                rms_int16 INTEGER NOT NULL,
                rms_dbfs REAL NOT NULL,
                exceeds_4s INTEGER NOT NULL,
                clipped INTEGER NOT NULL,
                padded_to_4s INTEGER NOT NULL,
                raw_mic_mode INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (speaker_id, phrase_id, file_name)
            )
            """
        )
        for row, _, split_name in items:
            conn.execute(
                """
                INSERT INTO recordings (
                    split, speaker_id, phrase_id, file_name, transcription, category,
                    language, task, duration_s, raw_duration_s, num_samples,
                    raw_num_samples, sample_rate, bit_depth, channels, peak_int16,
                    peak_dbfs, rms_int16, rms_dbfs, exceeds_4s, clipped,
                    padded_to_4s, raw_mic_mode, created_at
                ) VALUES (
                    :split, :speaker_id, :phrase_id, :file_name, :transcription, :category,
                    :language, :task, :duration_s, :raw_duration_s, :num_samples,
                    :raw_num_samples, :sample_rate, :bit_depth, :channels, :peak_int16,
                    :peak_dbfs, :rms_int16, :rms_dbfs, :exceeds_4s, :clipped,
                    :padded_to_4s, :raw_mic_mode, :created_at
                )
                """,
                {"split": split_name, **row},
            )
        conn.commit()


def run_merge(
    sources: list[Path],
    output_dir: Path,
    input_dir: Path | None = None,
    overwrite: bool = False,
    exclude_exceeds_4s: bool = False,
    exclude_clipped: bool = False,
    pad_to_4s: bool = False,
    fmt: str = "csv",
    val_ratio: float = 0.0,
    seed: int = 42,
    sqlite_path: Path | None = None,
) -> dict:
    """Valida, filtra y unifica múltiples datasets en un directorio compatible con Hugging Face."""
    if not (0.0 <= val_ratio <= 0.5):
        raise MergeError("--val-ratio debe estar entre 0.0 y 0.5.")

    discovered = _discover_sources(sources, input_dir)

    raw_items: list[tuple[dict, bytes, str]] = []
    for src in discovered:
        if src.is_dir():
            raw_items.extend(_collect_from_directory(src))
        elif src.is_file() and src.suffix.lower() == ".zip":
            raw_items.extend(_collect_from_zip(src))
        else:
            raise MergeError(f"Fuente no soportada (debe ser directorio o .zip): {src}")

    if not raw_items:
        raise MergeError("No se encontraron grabaciones en las fuentes indicadas.")

    seen_filenames: set[str] = set()
    kept_items: list[tuple[dict, bytes]] = []
    excluded_exceeds_4s = 0
    excluded_clipped = 0

    for row, wav_bytes, origin in raw_items:
        try:
            canonical_wav, metrics = audio_utils.process_wav_bytes(wav_bytes, pad_to_4s=pad_to_4s)
        except audio_utils.AudioValidationError as exc:
            raise MergeError(f"Audio inválido en {origin}: {exc}") from exc

        if exclude_exceeds_4s and metrics["exceeds_4s"]:
            excluded_exceeds_4s += 1
            continue
        if exclude_clipped and metrics["clipped"]:
            excluded_clipped += 1
            continue

        base_wav_name = Path((row.get("file_name") or "").replace("\\", "/")).name
        if not base_wav_name:
            raise MergeError(f"Nombre de archivo vacío en {origin}")
        if base_wav_name in seen_filenames:
            raise MergeError(
                f"Nombre de archivo duplicado '{base_wav_name}' en {origin}. "
                "Asegúrate de que cada compañero use un speaker_id distinto."
            )
        seen_filenames.add(base_wav_name)

        merged_row = {
            "file_name": f"audio/{base_wav_name}",
            "transcription": (row.get("transcription") or "").strip(),
            "phrase_id": (row.get("phrase_id") or "").strip(),
            "speaker_id": (row.get("speaker_id") or "").strip(),
            "category": (row.get("category") or "").strip(),
            "language": (row.get("language") or "es").strip() or "es",
            "task": (row.get("task") or "transcribe").strip() or "transcribe",
            "duration_s": metrics["duration_s"],
            "raw_duration_s": metrics["raw_duration_s"],
            "num_samples": metrics["num_samples"],
            "raw_num_samples": metrics["raw_num_samples"],
            "sample_rate": metrics["sample_rate"],
            "bit_depth": metrics["bit_depth"],
            "channels": metrics["channels"],
            "peak_int16": metrics["peak_int16"],
            "peak_dbfs": metrics["peak_dbfs"],
            "rms_int16": int(round(metrics["rms_int16"])),
            "rms_dbfs": metrics["rms_dbfs"],
            "exceeds_4s": metrics["exceeds_4s"],
            "clipped": metrics["clipped"],
            "padded_to_4s": metrics["padded_to_4s"],
            "raw_mic_mode": int(str(row.get("raw_mic_mode", "1")).strip() or "1"),
            "created_at": (row.get("created_at") or "").strip(),
        }
        kept_items.append((merged_row, canonical_wav))

    if not kept_items:
        raise MergeError("No quedaron grabaciones después de aplicar los filtros de exclusión.")

    if output_dir.exists() and any(output_dir.iterdir()):
        if not overwrite:
            raise MergeError(
                f"El directorio de salida ya existe y no está vacío: {output_dir}. Usa --overwrite para reemplazarlo."
            )
        shutil.rmtree(output_dir)

    output_dir.mkdir(parents=True, exist_ok=True)

    sqlite_records: list[tuple[dict, bytes, str]] = []
    if val_ratio > 0.0 and len(kept_items) >= 2:
        shuffled = list(kept_items)
        random.Random(seed).shuffle(shuffled)
        val_count = max(1, min(len(shuffled) - 1, round(len(shuffled) * val_ratio)))
        val_items = shuffled[:val_count]
        train_items = shuffled[val_count:]
        _write_split(output_dir / "train", train_items, fmt)
        _write_split(output_dir / "validation", val_items, fmt)
        sqlite_records.extend((r, b, "train") for r, b in train_items)
        sqlite_records.extend((r, b, "validation") for r, b in val_items)
    else:
        _write_split(output_dir, kept_items, fmt)
        sqlite_records.extend((r, b, "train") for r, b in kept_items)

    if sqlite_path is not None:
        _write_unified_sqlite(sqlite_path, sqlite_records)

    speakers_counter = Counter(r["speaker_id"] or "(sin speaker)" for r, _ in kept_items)
    category_counter = Counter(r["category"] or "(sin categoría)" for r, _ in kept_items)
    total_duration_s = round(sum(float(r["duration_s"]) for r, _ in kept_items), 3)
    exceeds_4s_count = sum(int(r["exceeds_4s"]) for r, _ in kept_items)
    clipped_count = sum(int(r["clipped"]) for r, _ in kept_items)

    return {
        "total_kept": len(kept_items),
        "excluded_exceeds_4s": excluded_exceeds_4s,
        "excluded_clipped": excluded_clipped,
        "total_duration_s": total_duration_s,
        "exceeds_4s_count": exceeds_4s_count,
        "clipped_count": clipped_count,
        "by_speaker": dict(sorted(speakers_counter.items())),
        "by_category": dict(sorted(category_counter.items())),
        "val_ratio": val_ratio,
        "format": fmt,
        "output_dir": str(output_dir),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Unifica datasets de voz (directorios o .zip) en un formato listo para Whisper Tiny."
    )
    parser.add_argument("sources", nargs="*", type=Path, help="Carpetas de hablantes o archivos .zip exportados.")
    parser.add_argument("--input-dir", type=Path, default=None, help="Directorio donde buscar carpetas y .zip.")
    parser.add_argument("-o", "--output", type=Path, required=True, help="Directorio de salida unificado.")
    parser.add_argument("--overwrite", action="store_true", help="Sobrescribir --output si ya existe y no está vacío.")
    parser.add_argument("--exclude-exceeds-4s", action="store_true", help="Excluir clips mayores a 4.0 s (64,000 muestras).")
    parser.add_argument("--exclude-clipped", action="store_true", help="Excluir clips con saturación (clipped == 1).")
    parser.add_argument("--pad-to-4s", action="store_true", help="Rellenar con silencio (pad) los clips menores a 4.0 s.")
    parser.add_argument("--format", choices=("csv", "jsonl"), default="csv", help="Formato de metadatos (por defecto csv).")
    parser.add_argument("--val-ratio", type=float, default=0.0, help="Proporción de validación (0.0 a 0.5).")
    parser.add_argument("--seed", type=int, default=42, help="Semilla aleatoria para división train/validation.")
    parser.add_argument(
        "--sqlite",
        type=Path,
        default=None,
        help="Ruta opcional para guardar una base SQLite unificada (recomendado fuera de --output).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        summary = run_merge(
            sources=args.sources,
            output_dir=args.output,
            input_dir=args.input_dir,
            overwrite=args.overwrite,
            exclude_exceeds_4s=args.exclude_exceeds_4s,
            exclude_clipped=args.exclude_clipped,
            pad_to_4s=args.pad_to_4s,
            fmt=args.format,
            val_ratio=args.val_ratio,
            seed=args.seed,
            sqlite_path=args.sqlite,
        )
    except MergeError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    print("=" * 64)
    print("  Resumen de unificación de dataset · Whisper Tiny")
    print("=" * 64)
    print(f"  Clips incluidos      : {summary['total_kept']}")
    print(f"  Excluidos (> 4.0 s)  : {summary['excluded_exceeds_4s']}")
    print(f"  Excluidos (clipped)  : {summary['excluded_clipped']}")
    print(f"  Duración total       : {summary['total_duration_s']} s")
    print(f"  Alertas (> 4.0 s)    : {summary['exceeds_4s_count']}")
    print(f"  Alertas (clipped)    : {summary['clipped_count']}")
    print(f"  Por hablante         : {summary['by_speaker']}")
    print(f"  Por categoría        : {summary['by_category']}")
    print(f"  Salida               : {Path(summary['output_dir']).resolve()}")
    print("\nCarga en Hugging Face datasets:")
    print(f'  ds = load_dataset("audiofolder", data_dir="{args.output}")')
    print("=" * 64)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
