"""Persistencia en SQLite, metadata.csv (Hugging Face audiofolder), WAVs y exportación ZIP."""

from __future__ import annotations

import contextlib
import csv
from datetime import datetime, timezone
import io
import os
from pathlib import Path
import re
import sqlite3
import threading
import zipfile

CSV_COLUMNS = [
    "file_name",
    "transcription",
    "phrase_id",
    "speaker_id",
    "category",
    "language",
    "task",
    "duration_s",
    "raw_duration_s",
    "num_samples",
    "raw_num_samples",
    "sample_rate",
    "bit_depth",
    "channels",
    "peak_int16",
    "peak_dbfs",
    "rms_int16",
    "rms_dbfs",
    "exceeds_4s",
    "clipped",
    "padded_to_4s",
    "raw_mic_mode",
    "created_at",
]

_SPEAKER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_PHRASE_ID_RE = re.compile(r"^p\d{4,}$")
_LANGUAGE_RE = re.compile(r"^[a-z]{2,5}(-[a-zA-Z]{2,4})?$")
_AUDIO_FILENAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}_p\d{4,}\.wav$")


class ConflictError(Exception):
    """Conflicto de estado (p. ej. intentar saltar una frase ya grabada)."""


def sanitize_speaker_id(raw: str) -> str:
    """Normaliza y valida el identificador del hablante (solo a-z, 0-9, _ y -)."""
    if not isinstance(raw, str):
        raise ValueError("speaker_id inválido.")
    cleaned = raw.strip().lower().replace(" ", "_")
    if not cleaned or not _SPEAKER_RE.match(cleaned):
        raise ValueError(
            "speaker_id inválido: usa de 1 a 48 caracteres (letras minúsculas, números, '_' o '-', empezando por letra o número)."
        )
    return cleaned


def validate_phrase_id(raw: str) -> str:
    """Valida el formato de phrase_id (p0001, p0002, ...)."""
    if not isinstance(raw, str) or not _PHRASE_ID_RE.match(raw.strip()):
        raise ValueError("phrase_id inválido (se esperaba formato p0001).")
    return raw.strip()


def validate_language(raw: str) -> str:
    """Valida código de idioma para Whisper (ej. es, en, pt-BR)."""
    if not isinstance(raw, str) or not _LANGUAGE_RE.match(raw.strip()):
        raise ValueError("Código de idioma inválido (ej. 'es', 'en').")
    return raw.strip()


def validate_task(raw: str) -> str:
    """Valida la tarea de Whisper ('transcribe' o 'translate')."""
    if not isinstance(raw, str):
        raise ValueError("Tarea inválida.")
    task = raw.strip().lower()
    if task not in ("transcribe", "translate"):
        raise ValueError("La tarea debe ser 'transcribe' o 'translate'.")
    return task


def load_phrases(phrases_path: Path) -> list[dict]:
    """Lee phrases.txt y devuelve lista ordenada de frases con phrase_id secuencial."""
    if not phrases_path.exists():
        return []

    phrases: list[dict] = []
    content = phrases_path.read_text(encoding="utf-8-sig")
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "|" in line:
            left, right = line.split("|", 1)
            category = left.strip()
            text = right.strip()
        else:
            category = ""
            text = line
        if not text:
            continue
        idx = len(phrases)
        phrases.append(
            {
                "phrase_id": f"p{idx + 1:04d}",
                "index": idx,
                "text": text,
                "category": category,
            }
        )
    return phrases


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    """Escribe bytes de forma atómica usando archivo temporal en el mismo directorio."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.with_name(f".{dest.name}.tmp")
    tmp_path.write_bytes(data)
    os.replace(tmp_path, dest)


def _rows_to_csv_bytes(rows: list[dict]) -> bytes:
    """Serializa filas al CSV UTF-8 compatible con Hugging Face audiofolder."""
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8")


class DatasetStore:
    """Almacén thread-safe en SQLite + archivos WAV + metadata.csv por hablante."""

    def __init__(self, phrases_path: Path, output_dir: Path) -> None:
        self.phrases_path = Path(phrases_path)
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.output_dir / "dataset.db"
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, contextlib.closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS recordings (
                    speaker_id TEXT NOT NULL,
                    phrase_id TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    transcription TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT '',
                    language TEXT NOT NULL DEFAULT 'es',
                    task TEXT NOT NULL DEFAULT 'transcribe',
                    duration_s REAL NOT NULL,
                    raw_duration_s REAL NOT NULL,
                    num_samples INTEGER NOT NULL,
                    raw_num_samples INTEGER NOT NULL,
                    sample_rate INTEGER NOT NULL,
                    bit_depth INTEGER NOT NULL,
                    channels INTEGER NOT NULL,
                    peak_int16 INTEGER NOT NULL,
                    peak_dbfs REAL NOT NULL,
                    rms_int16 REAL NOT NULL,
                    rms_dbfs REAL NOT NULL,
                    exceeds_4s INTEGER NOT NULL,
                    clipped INTEGER NOT NULL,
                    padded_to_4s INTEGER NOT NULL,
                    raw_mic_mode INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (speaker_id, phrase_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS skipped_phrases (
                    speaker_id TEXT NOT NULL,
                    phrase_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (speaker_id, phrase_id)
                )
                """
            )
            conn.commit()

    def _list_speakers_unlocked(self, conn: sqlite3.Connection) -> list[str]:
        rows = conn.execute(
            """
            SELECT speaker_id FROM recordings
            UNION
            SELECT speaker_id FROM skipped_phrases
            ORDER BY speaker_id ASC
            """
        ).fetchall()
        return [r["speaker_id"] for r in rows]

    def list_speakers(self) -> list[str]:
        """Devuelve la lista ordenada de speaker_id registrados en la base local."""
        with self._lock, contextlib.closing(self._connect()) as conn:
            return self._list_speakers_unlocked(conn)

    def _build_stats(self, phrases: list[dict], rec_map: dict[str, dict], skip_set: set[str]) -> tuple[dict, int | None]:
        recorded_count = 0
        skipped_count = 0
        pending_count = 0
        total_duration_s = 0.0
        total_raw_duration_s = 0.0
        exceeds_4s_count = 0
        clipped_count = 0
        next_pending_index: int | None = None

        for p in phrases:
            pid = p["phrase_id"]
            rec = rec_map.get(pid)
            if rec is not None:
                recorded_count += 1
                total_duration_s += float(rec["duration_s"])
                total_raw_duration_s += float(rec["raw_duration_s"])
                exceeds_4s_count += int(rec["exceeds_4s"])
                clipped_count += int(rec["clipped"])
            elif pid in skip_set:
                skipped_count += 1
            else:
                pending_count += 1
                if next_pending_index is None:
                    next_pending_index = p["index"]

        stats = {
            "total": len(phrases),
            "recorded": recorded_count,
            "skipped": skipped_count,
            "pending": pending_count,
            "total_duration_s": round(total_duration_s, 3),
            "total_raw_duration_s": round(total_raw_duration_s, 3),
            "exceeds_4s_count": exceeds_4s_count,
            "clipped_count": clipped_count,
        }
        return stats, next_pending_index

    def _get_speaker_state_unlocked(self, conn: sqlite3.Connection, speaker_id: str | None) -> dict:
        phrases = load_phrases(self.phrases_path)
        speakers = self._list_speakers_unlocked(conn)

        rec_map: dict[str, dict] = {}
        skip_set: set[str] = set()
        normalized_speaker = ""

        if speaker_id:
            normalized_speaker = sanitize_speaker_id(speaker_id)
            rec_rows = conn.execute(
                "SELECT * FROM recordings WHERE speaker_id = ? ORDER BY phrase_id ASC",
                (normalized_speaker,),
            ).fetchall()
            rec_map = {r["phrase_id"]: dict(r) for r in rec_rows}

            skip_rows = conn.execute(
                "SELECT phrase_id FROM skipped_phrases WHERE speaker_id = ?",
                (normalized_speaker,),
            ).fetchall()
            skip_set = {r["phrase_id"] for r in skip_rows}

        enriched_phrases: list[dict] = []
        for p in phrases:
            pid = p["phrase_id"]
            rec = rec_map.get(pid)
            if rec is not None:
                status = "recorded"
            elif pid in skip_set:
                status = "skipped"
            else:
                status = "pending"
            enriched_phrases.append(
                {
                    "phrase_id": pid,
                    "index": p["index"],
                    "text": p["text"],
                    "category": p["category"],
                    "status": status,
                    "recording": rec,
                }
            )

        stats, next_pending_index = self._build_stats(phrases, rec_map, skip_set)
        return {
            "speaker_id": normalized_speaker,
            "speakers": speakers,
            "phrases": enriched_phrases,
            "stats": stats,
            "next_pending_index": next_pending_index,
        }

    def get_state(self, speaker_id: str | None) -> dict:
        """Devuelve el estado completo de frases, grabaciones y estadísticas para un hablante."""
        with self._lock, contextlib.closing(self._connect()) as conn:
            return self._get_speaker_state_unlocked(conn, speaker_id)

    def _write_speaker_metadata_csv(self, conn: sqlite3.Connection, speaker_id: str) -> None:
        rows = conn.execute(
            "SELECT * FROM recordings WHERE speaker_id = ? ORDER BY phrase_id ASC",
            (speaker_id,),
        ).fetchall()
        speaker_dir = self.output_dir / speaker_id
        if not rows and not speaker_dir.exists():
            return
        csv_bytes = _rows_to_csv_bytes([dict(r) for r in rows])
        _atomic_write_bytes(speaker_dir / "metadata.csv", csv_bytes)

    def save_recording(
        self,
        speaker_id: str,
        phrase_id: str,
        transcription: str,
        category: str,
        language: str,
        task: str,
        wav_bytes: bytes,
        metrics: dict,
        raw_mic_mode: bool = True,
    ) -> tuple[dict, dict]:
        """Guarda atómicamente el WAV, actualiza SQLite y regenera metadata.csv del hablante."""
        speaker = sanitize_speaker_id(speaker_id)
        pid = validate_phrase_id(phrase_id)
        lang = validate_language(language)
        valid_task = validate_task(task)
        clean_text = " ".join(str(transcription).replace("\r", " ").replace("\n", " ").split())
        if not clean_text:
            raise ValueError("La transcripción no puede estar vacía.")
        clean_category = str(category or "").replace("\r", " ").replace("\n", " ").strip()

        file_name = f"audio/{speaker}_{pid}.wav"
        wav_dest = self.output_dir / speaker / "audio" / f"{speaker}_{pid}.wav"
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

        with self._lock:
            phrases = load_phrases(self.phrases_path)
            if not any(p["phrase_id"] == pid for p in phrases):
                raise ValueError(f"La frase '{pid}' no existe en {self.phrases_path.name}.")

            _atomic_write_bytes(wav_dest, wav_bytes)

            row = {
                "file_name": file_name,
                "transcription": clean_text,
                "phrase_id": pid,
                "speaker_id": speaker,
                "category": clean_category,
                "language": lang,
                "task": valid_task,
                "duration_s": float(metrics["duration_s"]),
                "raw_duration_s": float(metrics["raw_duration_s"]),
                "num_samples": int(metrics["num_samples"]),
                "raw_num_samples": int(metrics["raw_num_samples"]),
                "sample_rate": int(metrics["sample_rate"]),
                "bit_depth": int(metrics["bit_depth"]),
                "channels": int(metrics["channels"]),
                "peak_int16": int(metrics["peak_int16"]),
                "peak_dbfs": float(metrics["peak_dbfs"]),
                "rms_int16": int(round(metrics["rms_int16"])),
                "rms_dbfs": float(metrics["rms_dbfs"]),
                "exceeds_4s": int(metrics["exceeds_4s"]),
                "clipped": int(metrics["clipped"]),
                "padded_to_4s": int(metrics["padded_to_4s"]),
                "raw_mic_mode": int(bool(raw_mic_mode)),
                "created_at": created_at,
            }

            with contextlib.closing(self._connect()) as conn:
                conn.execute(
                    """
                    INSERT INTO recordings (
                        speaker_id, phrase_id, file_name, transcription, category, language, task,
                        duration_s, raw_duration_s, num_samples, raw_num_samples,
                        sample_rate, bit_depth, channels, peak_int16, peak_dbfs,
                        rms_int16, rms_dbfs, exceeds_4s, clipped, padded_to_4s,
                        raw_mic_mode, created_at
                    ) VALUES (
                        :speaker_id, :phrase_id, :file_name, :transcription, :category, :language, :task,
                        :duration_s, :raw_duration_s, :num_samples, :raw_num_samples,
                        :sample_rate, :bit_depth, :channels, :peak_int16, :peak_dbfs,
                        :rms_int16, :rms_dbfs, :exceeds_4s, :clipped, :padded_to_4s,
                        :raw_mic_mode, :created_at
                    )
                    ON CONFLICT(speaker_id, phrase_id) DO UPDATE SET
                        file_name = excluded.file_name,
                        transcription = excluded.transcription,
                        category = excluded.category,
                        language = excluded.language,
                        task = excluded.task,
                        duration_s = excluded.duration_s,
                        raw_duration_s = excluded.raw_duration_s,
                        num_samples = excluded.num_samples,
                        raw_num_samples = excluded.raw_num_samples,
                        sample_rate = excluded.sample_rate,
                        bit_depth = excluded.bit_depth,
                        channels = excluded.channels,
                        peak_int16 = excluded.peak_int16,
                        peak_dbfs = excluded.peak_dbfs,
                        rms_int16 = excluded.rms_int16,
                        rms_dbfs = excluded.rms_dbfs,
                        exceeds_4s = excluded.exceeds_4s,
                        clipped = excluded.clipped,
                        padded_to_4s = excluded.padded_to_4s,
                        raw_mic_mode = excluded.raw_mic_mode,
                        created_at = excluded.created_at
                    """,
                    row,
                )
                conn.execute(
                    "DELETE FROM skipped_phrases WHERE speaker_id = ? AND phrase_id = ?",
                    (speaker, pid),
                )
                conn.commit()
                self._write_speaker_metadata_csv(conn, speaker)
                state = self._get_speaker_state_unlocked(conn, speaker)

            return row, state["stats"]

    def delete_recording(self, speaker_id: str, phrase_id: str) -> tuple[bool, dict]:
        """Elimina una grabación existente (SQLite + WAV + regenera metadata.csv)."""
        speaker = sanitize_speaker_id(speaker_id)
        pid = validate_phrase_id(phrase_id)
        wav_path = self.output_dir / speaker / "audio" / f"{speaker}_{pid}.wav"

        with self._lock, contextlib.closing(self._connect()) as conn:
            cur = conn.execute(
                "DELETE FROM recordings WHERE speaker_id = ? AND phrase_id = ?",
                (speaker, pid),
            )
            deleted = cur.rowcount > 0
            conn.commit()
            if wav_path.exists():
                wav_path.unlink()
            self._write_speaker_metadata_csv(conn, speaker)
            state = self._get_speaker_state_unlocked(conn, speaker)
            return deleted, state["stats"]

    def set_skipped(self, speaker_id: str, phrase_id: str, skip: bool = True) -> dict:
        """Marca o desmarca una frase como saltada; falla con ConflictError si ya fue grabada."""
        speaker = sanitize_speaker_id(speaker_id)
        pid = validate_phrase_id(phrase_id)

        with self._lock:
            phrases = load_phrases(self.phrases_path)
            if not any(p["phrase_id"] == pid for p in phrases):
                raise ValueError(f"La frase '{pid}' no existe en {self.phrases_path.name}.")

            with contextlib.closing(self._connect()) as conn:
                if skip:
                    existing = conn.execute(
                        "SELECT 1 FROM recordings WHERE speaker_id = ? AND phrase_id = ?",
                        (speaker, pid),
                    ).fetchone()
                    if existing is not None:
                        raise ConflictError(
                            "No se puede saltar una frase que ya tiene grabación. Elimínala primero si deseas descartarla."
                        )
                    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    conn.execute(
                        """
                        INSERT INTO skipped_phrases (speaker_id, phrase_id, created_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(speaker_id, phrase_id) DO UPDATE SET created_at = excluded.created_at
                        """,
                        (speaker, pid, created_at),
                    )
                else:
                    conn.execute(
                        "DELETE FROM skipped_phrases WHERE speaker_id = ? AND phrase_id = ?",
                        (speaker, pid),
                    )
                conn.commit()
                state = self._get_speaker_state_unlocked(conn, speaker)
                return state["stats"]

    def append_phrase(self, text: str, category: str = "") -> dict:
        """Agrega una nueva frase al final de phrases.txt y devuelve su descriptor."""
        clean_text = " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())
        if not clean_text:
            raise ValueError("El texto de la frase no puede estar vacío.")

        clean_category = " ".join(str(category or "").replace("\r", " ").replace("\n", " ").split())
        if "|" in clean_category:
            raise ValueError("La categoría no puede contener el carácter '|'.")

        line = f"{clean_category}|{clean_text}" if clean_category else clean_text

        with self._lock:
            existing = self.phrases_path.read_text(encoding="utf-8-sig") if self.phrases_path.exists() else ""
            if existing and not existing.endswith("\n"):
                existing += "\n"
            new_content = existing + line + "\n"
            _atomic_write_bytes(self.phrases_path, new_content.encode("utf-8"))
            phrases = load_phrases(self.phrases_path)
            return phrases[-1]

    def get_audio_path(self, speaker_id: str, filename: str) -> Path:
        """Resuelve de forma segura la ruta de un WAV dentro del directorio de salida."""
        speaker = sanitize_speaker_id(speaker_id)
        if not isinstance(filename, str) or not _AUDIO_FILENAME_RE.match(filename):
            raise ValueError("Nombre de archivo de audio inválido.")
        if not filename.startswith(f"{speaker}_"):
            raise ValueError("El archivo solicitado no pertenece al hablante especificado.")

        base = self.output_dir.resolve()
        candidate = (base / speaker / "audio" / filename).resolve()
        if not candidate.is_relative_to(base):
            raise ValueError("Ruta fuera del directorio permitido.")
        if not candidate.is_file():
            raise FileNotFoundError(f"Audio no encontrado: {filename}")
        return candidate

    def export_speaker_zip(self, speaker_id: str) -> bytes:
        """Empaqueta metadata.csv y audio/*.wav del hablante en un ZIP compatible con merge_datasets.py."""
        speaker = sanitize_speaker_id(speaker_id)

        with self._lock, contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM recordings WHERE speaker_id = ? ORDER BY phrase_id ASC",
                (speaker,),
            ).fetchall()
            if not rows:
                raise ValueError(f"El hablante '{speaker}' todavía no tiene grabaciones para exportar.")

            self._write_speaker_metadata_csv(conn, speaker)
            speaker_dir = self.output_dir / speaker
            csv_path = speaker_dir / "metadata.csv"

            missing: list[str] = []
            files_to_pack: list[tuple[Path, str]] = []
            for row in rows:
                rel_name = row["file_name"]
                wav_path = speaker_dir / rel_name
                if not wav_path.is_file():
                    missing.append(rel_name)
                else:
                    files_to_pack.append((wav_path, f"{speaker}/{rel_name}"))

            if missing:
                raise FileNotFoundError(
                    f"Faltan archivos de audio en disco para '{speaker}': {', '.join(missing)}"
                )

            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(csv_path, arcname=f"{speaker}/metadata.csv")
                for src, arcname in files_to_pack:
                    zf.write(src, arcname=arcname)
            return buf.getvalue()
