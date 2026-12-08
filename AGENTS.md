# AGENTS.md

Guía de contexto y restricciones para agentes que trabajen en este repositorio.

## Propósito y restricción principal

Herramienta local de recolección guiada de datasets de voz desde micrófono para fine-tuning de `openai/whisper-tiny`, diseñada para que cualquier compañero la ejecute sin instalar paquetes externos:

- **100% biblioteca estándar de Python 3** (probado en Python 3.12). **No agregues dependencias externas de `pip`** (`flask`, `numpy`, `sounddevice`, `pyaudio`, etc.).
- **Frontend vanilla** (`HTML` + `CSS` + `JS` + `Web Audio API` con `AudioWorklet` y fallback a `ScriptProcessorNode`), sin bundlers ni frameworks.

## Mapa de archivos

- `app.py`: servidor `ThreadingHTTPServer` (`127.0.0.1:8000` por defecto), rutas estáticas y API REST (`/api/config`, `/api/state`, `/api/recordings`, `/api/skip`, `/api/phrases`, `/api/audio/<speaker>/<file>`, `/api/export`).
- `audio_utils.py`: validación estricta de WAV PCM16 mono a 16 kHz, cálculo de métricas (`peak_int16`, `peak_dbfs`, `rms_int16`, `rms_dbfs`, `exceeds_4s`, `clipped`) y relleno opcional con silencio (`pad_to_4s`).
- `storage.py`: persistencia en SQLite (`recordings/dataset.db`), escrituras atómicas de WAVs (`recordings/<speaker_id>/audio/<speaker_id>_pXXXX.wav`), regeneración de `metadata.csv` compatible con Hugging Face `audiofolder`, control de frases saltadas y exportación `.zip`.
- `merge_datasets.py`: CLI para unir carpetas de hablantes o `.zip` exportados en un dataset único (CSV o JSONL, partición `train`/`validation`, SQLite opcional).
- `phrases.txt`: lista guiada de frases (soporta `frase` o `categoria|frase`, p. ej. `presente|...`, `pasado|...`, `futuro|...`).
- `static/`: `index.html`, `styles.css`, `app.js`, `recorder-worklet.js`.
- `tests/test_pipeline.py`: pruebas unitarias y de integración (`unittest`).

## Contrato de audio del hardware objetivo (`WM8904` / `audio_in.c`)

- **Frecuencia de muestreo:** `16,000 Hz` nominal (`AudioFrequency = 16000`). El reloj real del hardware es `16,053 Hz` (`+0.3%`); **no alteres la cabecera WAV estándar de `16,000 Hz`**.
- **Resolución y canales:** `16-bit signed PCM` (`int16` little-endian), **Mono** (1 canal, `SAI_MONOMODE`).
- **Ventana objetivo Whisper:** `4.0 s = 64,000 muestras` (`STT_MEL_SAMPLES`).
- **Referencias de nivel medidas en hardware:** piso de ruido `≈ -58 dBFS` (RMS 35–45), pico de voz `≈ -15 dBFS` (amplitud ≈ 6000).

## Invariantes y trampas a respetar

- **Nunca escribas `metadata.csv` y `metadata.jsonl` en la misma carpeta `audiofolder`**: Hugging Face `datasets` falla si coexisten ambos. Mantén `recordings/dataset.db` un nivel por encima de `recordings/<speaker_id>/`.
- **Nunca trunques silenciosamente audios mayores a `4.0 s`**: marca `exceeds_4s = 1` y alerta en la interfaz (el truncado rompe la alineación con la transcripción).
- **Compatibilidad Safari y reproducción sin caché**: mantén el soporte de `Range: bytes=...` (`206 Partial Content`) y `Cache-Control: no-store` en `GET /api/audio/...`, y abre `http://localhost:<port>` (contexto seguro para `getUserMedia`).
- **Sin módulo `cgi`**: eliminado en Python 3.13+. `POST /api/recordings` recibe JSON con `audio_wav_b64` (en `static/app.js`, codifica el base64 por bloques para evitar stack overflow).
- **Captura cruda por defecto**: mantén desactivados `echoCancellation`, `noiseSuppression` y `autoGainControl` cuando `raw_mic_mode` esté activo.
- **Atomicidad y manejo de recursos**: usa archivos temporales `.tmp` + `os.replace()` para WAV/CSV/frases y `contextlib.closing(sqlite3.connect(...))` para cerrar descriptores limpiamente.
- **Seguridad de rutas**: conserva las validaciones contra path traversal en `app.py`/`storage.py` y contra Zip Slip en `merge_datasets.py`.

## Comandos clave

```bash
# Iniciar el grabador local
python3 app.py

# Unificar datasets exportados
python3 merge_datasets.py --input-dir ./recoleccion --output dataset_merged --overwrite

# Verificación de sintaxis y pruebas
python3 -m py_compile app.py audio_utils.py storage.py merge_datasets.py tests/test_pipeline.py
python3 -m unittest discover -s tests -v
node --check static/app.js && node --check static/recorder-worklet.js
```

## Flujo Git

- Después de completar y verificar los cambios, ejecuta siempre `git add` sobre los archivos del proyecto nuevos o modificados (nunca incluyas `recordings/`, `*.db`, `*.zip` ni `.github/modernize/`), haz `git commit` y `git push origin main`.

