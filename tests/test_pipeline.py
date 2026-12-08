"""Pruebas unitarias e integración end-to-end para el grabador y unificador de dataset."""

from __future__ import annotations

import array
import base64
import contextlib
import csv
import io
import json
import math
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import wave
import zipfile

import app as app_mod
import audio_utils
import merge_datasets
import storage


def make_wav_bytes(
    samples: list[int] | array.array,
    sample_rate: int = 16_000,
    channels: int = 1,
    sample_width: int = 2,
) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width)
        wf.setframerate(sample_rate)
        if sample_width == 2:
            arr = array.array("h", samples)
            wf.writeframes(arr.tobytes())
        elif sample_width == 1:
            wf.writeframes(bytes((s & 0xFF) for s in samples))
        else:
            raise ValueError("sample_width no soportado en helper de prueba")
    return buf.getvalue()


def http_request(url: str, method: str = "GET", payload: dict | None = None, headers: dict | None = None):
    req_headers = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers.items()), err.read()


class TestAudioUtils(unittest.TestCase):
    def test_valid_wav_and_hw_reference_levels(self) -> None:
        # Alternando +40 / -40 da RMS exacto = 40 -> ~ -58.27 dBFS (piso ruido HW)
        noise_wav = make_wav_bytes([40 if i % 2 == 0 else -40 for i in range(16_000)])
        _, noise_m = audio_utils.process_wav_bytes(noise_wav)
        self.assertEqual(noise_m["rms_int16"], 40.0)
        self.assertAlmostEqual(noise_m["rms_dbfs"], 20 * math.log10(40 / 32768), places=1)
        self.assertEqual(noise_m["exceeds_4s"], 0)
        self.assertEqual(noise_m["clipped"], 0)

        # Pico de voz = 6000 -> ~ -14.74 dBFS (pico de voz HW)
        voice_samples = [6000 if i % 20 == 0 else 40 for i in range(32_000)]
        voice_wav = make_wav_bytes(voice_samples)
        _, voice_m = audio_utils.process_wav_bytes(voice_wav)
        self.assertEqual(voice_m["peak_int16"], 6000)
        self.assertAlmostEqual(voice_m["peak_dbfs"], 20 * math.log10(6000 / 32768), places=1)
        self.assertEqual(voice_m["duration_s"], 2.0)

    def test_rejects_invalid_formats(self) -> None:
        with self.assertRaises(audio_utils.AudioValidationError):
            audio_utils.process_wav_bytes(make_wav_bytes([100] * 16_000, sample_rate=44_100))
        with self.assertRaises(audio_utils.AudioValidationError):
            audio_utils.process_wav_bytes(make_wav_bytes([100] * 32_000, channels=2))
        with self.assertRaises(audio_utils.AudioValidationError):
            audio_utils.process_wav_bytes(make_wav_bytes([128] * 16_000, sample_width=1))
        with self.assertRaises(audio_utils.AudioValidationError):
            audio_utils.process_wav_bytes(make_wav_bytes([100] * 1_599))  # < 0.1 s

        # WAV truncado
        valid = make_wav_bytes([100] * 3_200)
        with self.assertRaises(audio_utils.AudioValidationError):
            audio_utils.process_wav_bytes(valid[:-100])

    def test_4s_boundary_clipping_and_padding(self) -> None:
        exact_4s = make_wav_bytes([500] * 64_000)
        _, m_exact = audio_utils.process_wav_bytes(exact_4s)
        self.assertEqual(m_exact["exceeds_4s"], 0)
        self.assertEqual(m_exact["num_samples"], 64_000)

        over_4s = make_wav_bytes([500] * 64_001)
        _, m_over = audio_utils.process_wav_bytes(over_4s)
        self.assertEqual(m_over["exceeds_4s"], 1)
        self.assertEqual(m_over["num_samples"], 64_001)  # nunca trunca

        clipped = make_wav_bytes([32_700] * 3_200)
        _, m_clip = audio_utils.process_wav_bytes(clipped)
        self.assertEqual(m_clip["clipped"], 1)

        # Pad de 2.0 s (32,000) a 4.0 s (64,000) conserva raw_num_samples y RMS crudo
        half_wav = make_wav_bytes([1000 if i % 2 == 0 else -1000 for i in range(32_000)])
        padded_bytes, m_pad = audio_utils.process_wav_bytes(half_wav, pad_to_4s=True)
        self.assertEqual(m_pad["raw_num_samples"], 32_000)
        self.assertEqual(m_pad["num_samples"], 64_000)
        self.assertEqual(m_pad["raw_duration_s"], 2.0)
        self.assertEqual(m_pad["duration_s"], 4.0)
        self.assertEqual(m_pad["rms_int16"], 1000.0)
        self.assertEqual(m_pad["padded_to_4s"], 1)

        with wave.open(io.BytesIO(padded_bytes), "rb") as wf:
            self.assertEqual(wf.getnframes(), 64_000)
            arr = array.array("h")
            arr.frombytes(wf.readframes(64_000))
            self.assertTrue(all(v == 0 for v in arr[32_000:]))


class TestStorage(unittest.TestCase):
    def test_phrases_parsing_and_append(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pfile = Path(td) / "phrases.txt"
            pfile.write_bytes(
                "\ufeff# comentario\n\npresente|Hola mundo\nTexto sin categoría\npasado|Ayer | con barra\n".encode("utf-8")
            )
            phrases = storage.load_phrases(pfile)
            self.assertEqual(len(phrases), 3)
            self.assertEqual(phrases[0], {"phrase_id": "p0001", "index": 0, "text": "Hola mundo", "category": "presente"})
            self.assertEqual(phrases[1]["category"], "")
            self.assertEqual(phrases[2]["text"], "Ayer | con barra")

            store = storage.DatasetStore(pfile, Path(td) / "out")
            added = store.append_phrase("Mañana probamos", "futuro")
            self.assertEqual(added["phrase_id"], "p0004")
            self.assertEqual(added["category"], "futuro")

    def test_speaker_sanitization(self) -> None:
        self.assertEqual(storage.sanitize_speaker_id("  Jhan Carlos "), "jhan_carlos")
        for bad in ("", "../evil", "a/b", ".hidden", "a..b"):
            with self.assertRaises(ValueError):
                storage.sanitize_speaker_id(bad)

    def test_save_rerecord_skip_delete_and_zip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pfile = root / "phrases.txt"
            pfile.write_text("presente|Uno\npasado|Dos\nfuturo|Tres\n", encoding="utf-8")
            store = storage.DatasetStore(pfile, root / "recordings")

            wav_bytes, metrics = audio_utils.process_wav_bytes(make_wav_bytes([2000] * 16_000))

            # Saltar p0001, luego grabar p0001 debe quitar el salto
            stats = store.set_skipped("ana", "p0001", True)
            self.assertEqual(stats["skipped"], 1)

            rec, stats = store.save_recording("ana", "p0001", "Uno", "presente", "es", "transcribe", wav_bytes, metrics)
            self.assertEqual(rec["file_name"], "audio/ana_p0001.wav")
            self.assertEqual(stats["recorded"], 1)
            self.assertEqual(stats["skipped"], 0)

            # No se puede saltar una frase ya grabada
            with self.assertRaises(storage.ConflictError):
                store.set_skipped("ana", "p0001", True)

            # Regrabar sobrescribe sin duplicar fila en metadata.csv
            wav2, metrics2 = audio_utils.process_wav_bytes(make_wav_bytes([4000] * 24_000))
            store.save_recording("ana", "p0001", "Uno corregido", "presente", "es", "transcribe", wav2, metrics2)
            csv_path = root / "recordings" / "ana" / "metadata.csv"
            with csv_path.open("r", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["transcription"], "Uno corregido")
            self.assertEqual(rows[0]["raw_num_samples"], "24000")

            # Exportar ZIP
            zbytes = store.export_speaker_zip("ana")
            with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
                names = set(zf.namelist())
                self.assertIn("ana/metadata.csv", names)
                self.assertIn("ana/audio/ana_p0001.wav", names)

            # Eliminar grabación limpia WAV, SQLite y metadata.csv
            deleted, stats = store.delete_recording("ana", "p0001")
            self.assertTrue(deleted)
            self.assertEqual(stats["recorded"], 0)
            self.assertFalse((root / "recordings" / "ana" / "audio" / "ana_p0001.wav").exists())
            with csv_path.open("r", encoding="utf-8") as f:
                self.assertEqual(list(csv.DictReader(f)), [])


class TestHttpServer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.pfile = self.root / "phrases.txt"
        self.pfile.write_text("presente|Prueba uno\npasado|Prueba dos\n", encoding="utf-8")
        self.out_dir = self.root / "recordings"
        self.server = app_mod.create_server("127.0.0.1", 0, self.pfile, self.out_dir)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.tmpdir.cleanup()

    def test_full_api_lifecycle(self) -> None:
        status, headers, body = http_request(f"{self.base}/")
        self.assertEqual(status, 200)
        self.assertIn(b"Whisper Tiny", body)

        status, headers, _ = http_request(f"{self.base}/static/recorder-worklet.js")
        self.assertEqual(status, 200)
        self.assertIn("application/javascript", headers.get("Content-Type", ""))

        status, _, cfg_raw = http_request(f"{self.base}/api/config")
        self.assertEqual(status, 200)
        cfg = json.loads(cfg_raw.decode("utf-8"))
        self.assertEqual(cfg["sample_rate"], 16_000)
        self.assertEqual(cfg["clip_samples"], 64_000)

        status, _, st_raw = http_request(f"{self.base}/api/state?speaker_id=luis")
        self.assertEqual(status, 200)
        st = json.loads(st_raw.decode("utf-8"))
        self.assertEqual(st["stats"]["total"], 2)

        # Guardar grabación
        wav_bytes = make_wav_bytes([3000] * 16_000)
        b64 = base64.b64encode(wav_bytes).decode("ascii")
        status, _, post_raw = http_request(
            f"{self.base}/api/recordings",
            method="POST",
            payload={
                "speaker_id": "luis",
                "phrase_id": "p0001",
                "transcription": "Prueba uno",
                "category": "presente",
                "language": "es",
                "task": "transcribe",
                "pad_to_4s": False,
                "raw_mic_mode": True,
                "audio_wav_b64": b64,
            },
        )
        self.assertEqual(status, 201)
        post_data = json.loads(post_raw.decode("utf-8"))
        self.assertEqual(post_data["stats"]["recorded"], 1)

        # Audio completo con Cache-Control: no-store
        status, headers, audio_full = http_request(f"{self.base}/api/audio/luis/luis_p0001.wav")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("Accept-Ranges"), "bytes")
        self.assertTrue(audio_full.startswith(b"RIFF"))

        # Safari Range request (primeros 44 bytes)
        status, headers, audio_part = http_request(
            f"{self.base}/api/audio/luis/luis_p0001.wav",
            headers={"Range": "bytes=0-43"},
        )
        self.assertEqual(status, 206)
        self.assertEqual(len(audio_part), 44)
        self.assertTrue(headers.get("Content-Range", "").startswith("bytes 0-43/"))

        # Traversal bloqueado
        status, _, _ = http_request(f"{self.base}/api/audio/luis/..%2F..%2Fapp.py")
        self.assertIn(status, (400, 404))

        # Saltar p0001 -> 409 Conflict; saltar p0002 -> 200 OK
        status, _, _ = http_request(
            f"{self.base}/api/skip",
            method="POST",
            payload={"speaker_id": "luis", "phrase_id": "p0001", "skip": True},
        )
        self.assertEqual(status, 409)

        status, _, _ = http_request(
            f"{self.base}/api/skip",
            method="POST",
            payload={"speaker_id": "luis", "phrase_id": "p0002", "skip": True},
        )
        self.assertEqual(status, 200)

        # Agregar nueva frase
        status, _, add_raw = http_request(
            f"{self.base}/api/phrases",
            method="POST",
            payload={"text": "Prueba tres", "category": "futuro"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(add_raw.decode("utf-8"))["phrase"]["phrase_id"], "p0003")

        # Exportar ZIP
        status, headers, zip_data = http_request(f"{self.base}/api/export?speaker_id=luis")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "application/zip")
        with zipfile.ZipFile(io.BytesIO(zip_data), "r") as zf:
            self.assertIn("luis/metadata.csv", zf.namelist())
            self.assertIn("luis/audio/luis_p0001.wav", zf.namelist())

        # Eliminar grabación
        status, _, del_raw = http_request(
            f"{self.base}/api/recordings?speaker_id=luis&phrase_id=p0001",
            method="DELETE",
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(del_raw.decode("utf-8"))["deleted"])


class TestMergeDatasets(unittest.TestCase):
    def _build_speaker_store(self, root: Path, speaker: str, clips: list[tuple[str, str, int, int]]) -> storage.DatasetStore:
        pfile = root / "phrases.txt"
        if not pfile.exists():
            pfile.write_text("presente|Frase A\npasado|Frase B\nfuturo|Frase C\n", encoding="utf-8")
        store = storage.DatasetStore(pfile, root / "recordings")
        for pid, text, num_samples, amp in clips:
            wav_bytes, metrics = audio_utils.process_wav_bytes(make_wav_bytes([amp] * num_samples))
            store.save_recording(speaker, pid, text, "presente", "es", "transcribe", wav_bytes, metrics)
        return store

    def test_merge_dir_and_zip_splits_filters_and_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = self._build_speaker_store(
                root,
                "eva",
                [
                    ("p0001", "Frase A", 32_000, 3000),
                    ("p0002", "Frase B", 70_000, 3000),  # > 4.0 s
                ],
            )
            self._build_speaker_store(
                root,
                "max",
                [
                    ("p0001", "Frase A", 32_000, 32_750),  # clipped
                    ("p0002", "Frase B", 40_000, 4000),
                ],
            )
            zip_path = root / "eva_dataset.zip"
            zip_path.write_bytes(store.export_speaker_zip("eva"))

            out_dir = root / "merged"
            sqlite_out = root / "merged.db"
            summary = merge_datasets.run_merge(
                sources=[zip_path, root / "recordings" / "max"],
                output_dir=out_dir,
                exclude_exceeds_4s=True,
                exclude_clipped=True,
                pad_to_4s=True,
                fmt="jsonl",
                val_ratio=0.5,
                sqlite_path=sqlite_out,
            )
            self.assertEqual(summary["total_kept"], 2)
            self.assertEqual(summary["excluded_exceeds_4s"], 1)
            self.assertEqual(summary["excluded_clipped"], 1)
            self.assertTrue((out_dir / "train" / "metadata.jsonl").is_file())
            self.assertTrue((out_dir / "validation" / "metadata.jsonl").is_file())

            # Verificar que los audios fueron rellenados a 64,000 muestras
            for split in ("train", "validation"):
                lines = (out_dir / split / "metadata.jsonl").read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(lines), 1)
                row = json.loads(lines[0])
                self.assertEqual(row["num_samples"], 64_000)
                self.assertEqual(row["padded_to_4s"], 1)
                self.assertTrue((out_dir / split / row["file_name"]).is_file())

            with contextlib.closing(sqlite3.connect(sqlite_out)) as conn:
                count = conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0]
                self.assertEqual(count, 2)

    def test_rejects_zip_slip_and_duplicate_filenames(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            evil_zip = root / "evil.zip"
            with zipfile.ZipFile(evil_zip, "w") as zf:
                zf.writestr("../evil.wav", b"not_a_wav")
                zf.writestr("evil/metadata.csv", "file_name,transcription\naudio/evil_p0001.wav,hola\n")

            with self.assertRaises(merge_datasets.MergeError):
                merge_datasets.run_merge([evil_zip], root / "out_evil")

            store = self._build_speaker_store(root, "teo", [("p0001", "Frase A", 16_000, 2000)])
            z1 = root / "teo1.zip"
            z2 = root / "teo2.zip"
            z1.write_bytes(store.export_speaker_zip("teo"))
            z2.write_bytes(store.export_speaker_zip("teo"))

            with self.assertRaises(merge_datasets.MergeError):
                merge_datasets.run_merge([z1, z2], root / "out_dup")


if __name__ == "__main__":
    unittest.main()
