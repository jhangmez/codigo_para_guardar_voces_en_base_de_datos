"""Servidor web local (solo biblioteca estándar Python 3) para grabar datasets de voz.

Objetivo: openai/whisper-tiny con especificaciones WM8904 / audio_in.c
(16 kHz, 16-bit signed PCM, mono, ventana de 4.0 s = 64,000 muestras).
"""

from __future__ import annotations

import argparse
import base64
import binascii
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sys
import threading
from urllib.parse import parse_qs, unquote, urlparse
import webbrowser

import audio_utils
from storage import ConflictError, DatasetStore, sanitize_speaker_id

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
MAX_BODY_BYTES = 15 * 1024 * 1024  # 15 MB

MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
}

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


class PayloadTooLargeError(Exception):
    """El cuerpo de la petición supera MAX_BODY_BYTES."""


class VoiceDatasetHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer con acceso compartido a DatasetStore y configuración."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], store: DatasetStore, static_dir: Path) -> None:
        self.store = store
        self.static_dir = static_dir.resolve()
        super().__init__(server_address, VoiceDatasetHandler)


class VoiceDatasetHandler(BaseHTTPRequestHandler):
    """Manejador HTTP para archivos estáticos y API REST del grabador."""

    server_version = "WhisperDatasetRecorder/1.0"

    def log_message(self, format: str, *args: object) -> None:
        # Silenciar logs verbosos por petición para mantener limpia la consola.
        return

    def _safe_write(self, data: bytes) -> None:
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self._safe_write(body)

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json(status, {"error": message})

    def _read_json_body(self) -> dict:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            raise ValueError("Falta la cabecera Content-Length.")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Content-Length inválido.") from exc
        if length < 0:
            raise ValueError("Content-Length negativo.")
        if length > MAX_BODY_BYTES:
            raise PayloadTooLargeError(f"El tamaño de la petición ({length} bytes) supera el límite de 15 MB.")

        raw_body = self.rfile.read(length)
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"JSON inválido: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("El cuerpo JSON debe ser un objeto.")
        return parsed

    def _serve_static_file(self, rel_path: str) -> None:
        if not rel_path or rel_path.startswith("/") or "\\" in rel_path:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Ruta estática inválida.")
            return
        static_root = self.server.static_dir
        target = (static_root / rel_path).resolve()
        if not target.is_relative_to(static_root):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Ruta fuera del directorio estático.")
            return
        if not target.is_file():
            self._send_error_json(HTTPStatus.NOT_FOUND, "Archivo no encontrado.")
            return

        mime = MIME_TYPES.get(target.suffix.lower(), "application/octet-stream")
        data = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self._safe_write(data)

    def _serve_audio_file(self, speaker_raw: str, filename_raw: str) -> None:
        try:
            wav_path = self.server.store.get_audio_path(unquote(speaker_raw), unquote(filename_raw))
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return
        except FileNotFoundError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, str(exc))
            return

        data = wav_path.read_bytes()
        total = len(data)
        range_header = self.headers.get("Range")

        if range_header:
            match = _RANGE_RE.match(range_header.strip())
            if not match or (not match.group(1) and not match.group(2)):
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{total}")
                self.end_headers()
                return

            start_str, end_str = match.groups()
            if start_str == "":
                suffix_len = int(end_str)
                if suffix_len <= 0:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{total}")
                    self.end_headers()
                    return
                start = max(0, total - suffix_len)
                end = total - 1
            else:
                start = int(start_str)
                end = int(end_str) if end_str != "" else total - 1

            if start >= total or end < start:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{total}")
                self.end_headers()
                return

            end = min(end, total - 1)
            chunk = data[start : end + 1]
            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.send_header("Content-Length", str(len(chunk)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self._safe_write(chunk)
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(total))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self._safe_write(data)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query, keep_blank_values=True)

        if path == "/":
            self._serve_static_file("index.html")
            return

        if path.startswith("/static/"):
            self._serve_static_file(path[len("/static/") :])
            return

        if path == "/api/config":
            store: DatasetStore = self.server.store
            self._send_json(
                HTTPStatus.OK,
                {
                    "model_target": "openai/whisper-tiny",
                    "sample_rate": audio_utils.TARGET_SAMPLE_RATE,
                    "bit_depth": audio_utils.TARGET_BIT_DEPTH,
                    "channels": audio_utils.TARGET_CHANNELS,
                    "clip_seconds": audio_utils.CLIP_SECONDS,
                    "clip_samples": audio_utils.CLIP_SAMPLES,
                    "hw_actual_sample_rate": audio_utils.HW_ACTUAL_SAMPLE_RATE,
                    "hw_noise_floor_dbfs": audio_utils.HW_NOISE_FLOOR_DBFS,
                    "hw_voice_peak_dbfs": audio_utils.HW_VOICE_PEAK_DBFS,
                    "clip_warn_dbfs": audio_utils.CLIP_WARN_DBFS,
                    "quiet_warn_dbfs": audio_utils.QUIET_WARN_DBFS,
                    "phrases_file": str(store.phrases_path),
                    "output_dir": str(store.output_dir),
                    "speakers": store.list_speakers(),
                },
            )
            return

        if path == "/api/state":
            speaker_raw = (query.get("speaker_id") or [""])[0]
            try:
                state = self.server.store.get_state(speaker_raw if speaker_raw.strip() else None)
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
                return
            self._send_json(HTTPStatus.OK, state)
            return

        if path.startswith("/api/audio/"):
            rest = path[len("/api/audio/") :]
            parts = rest.split("/")
            if len(parts) != 2:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "Ruta de audio inválida.")
                return
            self._serve_audio_file(parts[0], parts[1])
            return

        if path == "/api/export":
            speaker_raw = (query.get("speaker_id") or [""])[0]
            if not speaker_raw.strip():
                self._send_error_json(HTTPStatus.BAD_REQUEST, "Falta el parámetro speaker_id.")
                return
            try:
                speaker = sanitize_speaker_id(speaker_raw)
                zip_bytes = self.server.store.export_speaker_zip(speaker)
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
                return
            except FileNotFoundError as exc:
                self._send_error_json(HTTPStatus.NOT_FOUND, str(exc))
                return

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{speaker}_dataset.zip"')
            self.send_header("Content-Length", str(len(zip_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self._safe_write(zip_bytes)
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, "Ruta no encontrada.")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            payload = self._read_json_body()
        except PayloadTooLargeError as exc:
            self._send_error_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(exc))
            return
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        if path == "/api/recordings":
            b64_raw = payload.get("audio_wav_b64")
            if not isinstance(b64_raw, str) or not b64_raw.strip():
                self._send_error_json(HTTPStatus.BAD_REQUEST, "Falta audio_wav_b64.")
                return
            try:
                raw_wav = base64.b64decode(b64_raw, validate=True)
            except (binascii.Error, ValueError):
                self._send_error_json(HTTPStatus.BAD_REQUEST, "audio_wav_b64 no es base64 válido.")
                return

            pad_to_4s = bool(payload.get("pad_to_4s", False))
            raw_mic_mode = bool(payload.get("raw_mic_mode", True))
            try:
                canonical_wav, metrics = audio_utils.process_wav_bytes(raw_wav, pad_to_4s=pad_to_4s)
                recording, stats = self.server.store.save_recording(
                    speaker_id=str(payload.get("speaker_id", "")),
                    phrase_id=str(payload.get("phrase_id", "")),
                    transcription=str(payload.get("transcription", "")),
                    category=str(payload.get("category", "")),
                    language=str(payload.get("language", "es")),
                    task=str(payload.get("task", "transcribe")),
                    wav_bytes=canonical_wav,
                    metrics=metrics,
                    raw_mic_mode=raw_mic_mode,
                )
            except (audio_utils.AudioValidationError, ValueError) as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
                return

            self._send_json(HTTPStatus.CREATED, {"recording": recording, "stats": stats})
            return

        if path == "/api/skip":
            try:
                stats = self.server.store.set_skipped(
                    speaker_id=str(payload.get("speaker_id", "")),
                    phrase_id=str(payload.get("phrase_id", "")),
                    skip=bool(payload.get("skip", True)),
                )
            except ConflictError as exc:
                self._send_error_json(HTTPStatus.CONFLICT, str(exc))
                return
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
                return

            self._send_json(HTTPStatus.OK, {"stats": stats})
            return

        if path == "/api/phrases":
            try:
                phrase = self.server.store.append_phrase(
                    text=str(payload.get("text", "")),
                    category=str(payload.get("category", "")),
                )
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
                return

            self._send_json(HTTPStatus.CREATED, {"phrase": phrase})
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, "Ruta no encontrada.")

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/api/recordings":
            self._send_error_json(HTTPStatus.NOT_FOUND, "Ruta no encontrada.")
            return

        query = parse_qs(parsed.query, keep_blank_values=True)
        speaker_raw = (query.get("speaker_id") or [""])[0]
        phrase_raw = (query.get("phrase_id") or [""])[0]
        try:
            deleted, stats = self.server.store.delete_recording(speaker_raw, phrase_raw)
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        self._send_json(HTTPStatus.OK, {"deleted": deleted, "stats": stats})


def create_server(host: str, port: int, phrases_path: Path, output_dir: Path) -> VoiceDatasetHTTPServer:
    """Crea una instancia de servidor lista para ejecutar (útil también en pruebas)."""
    store = DatasetStore(phrases_path=phrases_path, output_dir=output_dir)
    return VoiceDatasetHTTPServer((host, port), store, STATIC_DIR)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Servidor local para recolección guiada de dataset de voz (Whisper Tiny)."
    )
    parser.add_argument("--host", default="127.0.0.1", help="Dirección de escucha (por defecto 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8000, help="Puerto HTTP (por defecto 8000).")
    parser.add_argument(
        "--phrases",
        type=Path,
        default=BASE_DIR / "phrases.txt",
        help="Ruta al archivo phrases.txt (por defecto ./phrases.txt).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=BASE_DIR / "recordings",
        help="Directorio de salida para grabaciones y database (por defecto ./recordings).",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="No abrir el navegador automáticamente al iniciar.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        server = create_server(args.host, args.port, args.phrases, args.output)
    except OSError as exc:
        print(
            f"[ERROR] No se pudo iniciar el servidor en {args.host}:{args.port} ({exc}).\n"
            f"Prueba con otro puerto, por ejemplo: python3 app.py --port {args.port + 1}",
            file=sys.stderr,
        )
        return 1

    actual_port = server.server_address[1]
    browser_host = "localhost" if args.host in ("127.0.0.1", "0.0.0.0", "::") else args.host
    url = f"http://{browser_host}:{actual_port}"

    print("=" * 64)
    print("  Grabador de Dataset de Voz · openai/whisper-tiny")
    print("=" * 64)
    print(f"  URL local    : {url}")
    print(f"  Frases       : {args.phrases.resolve()}")
    print(f"  Salida       : {args.output.resolve()}")
    print("  Audio target : 16,000 Hz · 16-bit signed PCM · Mono · 4.0 s (64,000 muestras)")
    print("  Presiona Ctrl+C para detener el servidor.")
    print("=" * 64)

    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor detenido correctamente.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
