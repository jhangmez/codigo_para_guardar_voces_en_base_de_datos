![Grabador de Dataset de Voz para Whisper Tiny](docs/banner.svg)

# Grabador de Dataset de Voz para `openai/whisper-tiny`

Herramienta local en **Python 3 puro (cero dependencias externas)** con mini interfaz web para grabar datasets guiados de voz desde el micrófono de cada PC, validando y exportando en el formato exacto del hardware objetivo y listo para fine-tuning de `openai/whisper-tiny`.

---

## Especificaciones de audio alineadas al hardware

| Parámetro | Valor | Referencia en hardware |
| --- | --- | --- |
| Frecuencia de muestreo | **16,000 Hz** nominal | `audio_in.c`: `AudioFrequency = 16000` (reloj real `16,053 Hz`, `+0.3%`) |
| Resolución | **16-bit signed PCM** (`int16`) | `SAI_DATASIZE_16`, `WM8904_RESOLUTION_16B` |
| Canales | **Mono** (1 canal) | `SAI_MONOMODE` (solo canal izquierdo) |
| Ventana Whisper | **4.0 s = 64,000 muestras** | `STT_MEL_SAMPLES` |
| Piso de ruido medido | `≈ -58 dBFS` (RMS 35–45) | `stt_cmds.c:445` |
| Pico de voz medido | `≈ -15 dBFS` (amplitud ≈ 6000) | `stt_cmds.c:445` |

> **Nota sobre el reloj real de 16,053 Hz (`+0.3%`):** los archivos `.wav` se guardan con cabecera estándar `16,000 Hz` para compatibilidad directa con Whisper y Hugging Face `datasets`. Si quieres simular esa ligera deriva de reloj al entrenar, puedes aplicar *speed perturbation* de `±0.3%–0.5%` en el pipeline de data augmentation.

---

## Inicio rápido

No necesitas instalar paquetes con `pip`. Solo Python 3 (probado en Python 3.12):

```bash
git clone https://github.com/jhangmez/codigo_para_guardar_voces_en_base_de_datos.git
cd codigo_para_guardar_voces_en_base_de_datos
python3 app.py
```

El servidor abrirá automáticamente `http://localhost:8000` en tu navegador.
Opciones disponibles en `app.py`: `--host` (por defecto `127.0.0.1`), `--port` (por defecto `8000`), `--phrases` (por defecto `./phrases.txt`), `--output` (por defecto `./recordings`) y `--no-browser`:

```bash
python3 app.py --port 8080 --no-browser
```

---

## Estructura del proyecto

* `app.py`: Servidor HTTP local y API REST sin dependencias externas.
* `audio_utils.py`: Validación WAV (`16 kHz`, `16-bit PCM`, mono), métricas (`dBFS`, `RMS`, `exceeds_4s`, `clipped`) y relleno opcional a `4.0 s`.
* `storage.py`: Persistencia en SQLite, escritura atómica de WAVs, generación de `metadata.csv` y exportación a `.zip`.
* `merge_datasets.py`: Script CLI para unir carpetas de hablantes y archivos `.zip`.
* `phrases.txt`: Lista guiada de frases (soporta `frase` o `categoria|frase`).
* `static/`: Interfaz web (`index.html`, `styles.css`, `app.js`, `recorder-worklet.js`).
* `docs/banner.svg`: Banner vectorial de portada del `README.md`.
* `tests/test_pipeline.py`: Suite de pruebas unitarias y de integración (`unittest`).
* `AGENTS.md`: Guía técnica de arquitectura e invariantes para agentes de desarrollo.

Al grabar, los datos se organizan separando la base SQLite del formato `audiofolder` de Hugging Face:

```text
recordings/
├── dataset.db
└── <speaker_id>/
    ├── metadata.csv
    └── audio/
        └── <speaker_id>_p0001.wav
```

---

## Cómo editar `phrases.txt`

Abre `phrases.txt` y escribe una frase por línea. Hay dos formatos:

1. **Frase simple:**
   ```text
   Enciende el ventilador del laboratorio.
   ```
2. **Con categoría o tiempo verbal (`categoria|frase`):**
   ```text
   presente|Enciendo la luz principal ahora mismo.
   pasado|Ayer calibré el micrófono a dieciséis kilohercios.
   futuro|Mañana entrenaremos el modelo con las nuevas voces.
   ```

También puedes agregar nuevas frases directamente desde el botón **`+ Nueva frase`** en la barra lateral de la interfaz web. Agrega nuevas frases al **final** para mantener estables los IDs (`p0001`, `p0002`, ...).

---

## Atajos de teclado en la interfaz

- `Espacio`: Grabar / Detener
- `Enter`: Guardar toma y avanzar a la siguiente frase pendiente
- `R`: Reproducir toma o grabación guardada
- `X`: Descartar toma sin guardar
- `S`: Saltar / Quitar salto de frase
- `←` / `→`: Frase anterior / siguiente

*(Los atajos se desactivan automáticamente cuando estás escribiendo en un campo de texto.)*

---

## Trabajo en equipo y unificación de datasets

1. Cada compañero ejecuta `python3 app.py` en su computadora e ingresa **su propio `speaker_id` único** (por ejemplo: `jhan`, `maria`, `carlos`).
2. Al terminar, hace clic en **`Exportar ZIP`** para descargar `<speaker_id>_dataset.zip` (contiene `metadata.csv` y `audio/<speaker_id>_pXXXX.wav`).
3. Para unir todas las carpetas o archivos `.zip` en un solo dataset con partición `train` / `validation`:

```bash
python3 merge_datasets.py recordings/*.zip --output dataset_merged --val-ratio 0.15 --exclude-exceeds-4s --exclude-clipped --overwrite
```

O apuntando a una carpeta que contenga los `.zip` y/o subcarpetas de hablantes:

```bash
python3 merge_datasets.py --input-dir ./recoleccion --output dataset_merged --val-ratio 0.15 --overwrite
```

Si también quieres una base SQLite consolidada (colócala fuera de `dataset_merged`), rellenar clips cortos a `4.0 s` o exportar en JSONL con semilla reproducible:

```bash
python3 merge_datasets.py --input-dir ./recoleccion --output dataset_merged --pad-to-4s --format jsonl --val-ratio 0.15 --seed 42 --sqlite ./dataset_merged.db --overwrite
```

---

## Pruebas y verificación

```bash
python3 -m py_compile app.py audio_utils.py storage.py merge_datasets.py tests/test_pipeline.py
python3 -m unittest discover -s tests -v
node --check static/app.js && node --check static/recorder-worklet.js
```

---

## Carga directa para fine-tuning de `openai/whisper-tiny`

```python
from datasets import Audio, load_dataset
from transformers import WhisperProcessor

ds = load_dataset("audiofolder", data_dir="dataset_merged")
ds = ds.cast_column("audio", Audio(sampling_rate=16_000))

processor = WhisperProcessor.from_pretrained("openai/whisper-tiny", language="spanish", task="transcribe")
```
