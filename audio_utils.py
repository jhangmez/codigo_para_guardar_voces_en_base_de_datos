"""Utilidades de validación, métricas y codificación WAV PCM16 mono a 16 kHz.

Alineado con las especificaciones de audio para Whisper Tiny y el hardware
WM8904 (16 kHz nominal, 16-bit signed PCM, mono, ventana de 4.0 s = 64,000 muestras).
"""

from __future__ import annotations

import array
import io
import math
from pathlib import Path
import sys
import wave

TARGET_SAMPLE_RATE = 16_000
TARGET_CHANNELS = 1
TARGET_SAMPLE_WIDTH = 2
TARGET_BIT_DEPTH = 16
CLIP_SECONDS = 4.0
CLIP_SAMPLES = 64_000
MIN_SAMPLES = 1_600  # 0.1 s a 16 kHz
CLIP_THRESHOLD_INT16 = 32_700

# Referencias del hardware objetivo (audio_in.c / WM8904)
HW_ACTUAL_SAMPLE_RATE = 16_053
HW_NOISE_FLOOR_DBFS = -58.0
HW_VOICE_PEAK_DBFS = -15.0
CLIP_WARN_DBFS = -1.0
QUIET_WARN_DBFS = -30.0


class AudioValidationError(ValueError):
    """Error de validación de formato o duración de audio WAV."""


def encode_pcm16_wav(
    samples: array.array | list[int],
    sample_rate: int = TARGET_SAMPLE_RATE,
    channels: int = TARGET_CHANNELS,
) -> bytes:
    """Serializa muestras int16 en un WAV RIFF/WAVE PCM16 canónico little-endian."""
    pcm = samples if isinstance(samples, array.array) and samples.typecode == "h" else array.array("h", samples)
    if sys.byteorder != "little":
        pcm = array.array("h", pcm)
        pcm.byteswap()

    out_buf = io.BytesIO()
    with wave.open(out_buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(TARGET_SAMPLE_WIDTH)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    return out_buf.getvalue()


def process_wav_bytes(wav_bytes: bytes, pad_to_4s: bool = False) -> tuple[bytes, dict]:
    """Valida un WAV PCM16 mono a 16 kHz, calcula métricas y opcionalmente rellena a 4.0 s.

    Las métricas (pico, RMS, exceeds_4s, clipped, raw_num_samples) se calculan siempre
    sobre el audio original sin relleno. Nunca se truncan clips mayores a 64,000 muestras.
    """
    if not wav_bytes:
        raise AudioValidationError("El archivo de audio está vacío.")

    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            channels = wf.getnchannels()
            sample_width = wf.getsampwidth()
            sample_rate = wf.getframerate()
            comptype = wf.getcomptype()
            nframes = wf.getnframes()
            raw_frames = wf.readframes(nframes)
    except (wave.Error, EOFError) as exc:
        raise AudioValidationError(f"Archivo WAV inválido o corrupto: {exc}") from exc

    if comptype != "NONE":
        raise AudioValidationError(f"Compresión WAV no soportada: {comptype} (se requiere PCM sin compresión).")
    if channels != TARGET_CHANNELS:
        raise AudioValidationError(f"Se requiere audio mono (1 canal), pero llegó con {channels} canales.")
    if sample_width != TARGET_SAMPLE_WIDTH:
        raise AudioValidationError(
            f"Se requiere resolución de {TARGET_BIT_DEPTH} bits (2 bytes), pero llegó de {sample_width * 8} bits."
        )
    if sample_rate != TARGET_SAMPLE_RATE:
        raise AudioValidationError(
            f"Se requiere frecuencia de {TARGET_SAMPLE_RATE} Hz, pero llegó a {sample_rate} Hz."
        )

    expected_bytes = nframes * TARGET_SAMPLE_WIDTH * TARGET_CHANNELS
    if len(raw_frames) != expected_bytes:
        raise AudioValidationError("Archivo WAV truncado: el número de bytes no coincide con la cabecera.")

    samples = array.array("h")
    samples.frombytes(raw_frames)
    if sys.byteorder != "little":
        samples.byteswap()

    raw_num_samples = len(samples)
    if raw_num_samples < MIN_SAMPLES:
        raise AudioValidationError(
            f"El audio es demasiado corto ({raw_num_samples} muestras; mínimo {MIN_SAMPLES} = 0.1 s)."
        )

    raw_duration_s = round(raw_num_samples / TARGET_SAMPLE_RATE, 4)
    peak_int16 = max(abs(min(samples)), abs(max(samples)))
    peak_dbfs = round(20.0 * math.log10(peak_int16 / 32768.0), 2) if peak_int16 > 0 else -96.0
    sum_sq = sum(s * s for s in samples)
    rms_int16 = round(math.sqrt(sum_sq / raw_num_samples), 2)
    rms_dbfs = round(20.0 * math.log10(rms_int16 / 32768.0), 2) if rms_int16 > 0 else -96.0

    exceeds_4s = int(raw_num_samples > CLIP_SAMPLES)
    clipped = int(peak_int16 >= CLIP_THRESHOLD_INT16)

    padded_to_4s = 0
    if pad_to_4s and raw_num_samples < CLIP_SAMPLES:
        samples.extend(array.array("h", [0]) * (CLIP_SAMPLES - raw_num_samples))
        padded_to_4s = 1

    num_samples = len(samples)
    duration_s = round(num_samples / TARGET_SAMPLE_RATE, 4)
    canonical_wav = encode_pcm16_wav(samples, TARGET_SAMPLE_RATE, TARGET_CHANNELS)

    metrics = {
        "duration_s": duration_s,
        "raw_duration_s": raw_duration_s,
        "num_samples": num_samples,
        "raw_num_samples": raw_num_samples,
        "sample_rate": TARGET_SAMPLE_RATE,
        "bit_depth": TARGET_BIT_DEPTH,
        "channels": TARGET_CHANNELS,
        "peak_int16": peak_int16,
        "peak_dbfs": peak_dbfs,
        "rms_int16": rms_int16,
        "rms_dbfs": rms_dbfs,
        "exceeds_4s": exceeds_4s,
        "clipped": clipped,
        "padded_to_4s": padded_to_4s,
    }
    return canonical_wav, metrics


def validate_wav_file(path: Path) -> dict:
    """Lee un archivo WAV en disco, valida su formato y devuelve sus métricas."""
    return process_wav_bytes(path.read_bytes(), pad_to_4s=False)[1]
