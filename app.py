import os
import glob
import time
import json
import uuid
import shutil
import hashlib
import re
import sys
import gc
import ctypes
import subprocess
import wave
os.environ.setdefault('OMP_NUM_THREADS', '4')
from threading import RLock, Lock, Thread
from flask import Flask, render_template, request, jsonify, send_from_directory

# ================= KOKORO (EN) =================
try:
    import kokoro_onnx
    import soundfile as sf
    KOKORO_AVAILABLE = True
    print("✅ kokoro-onnx loaded")
except ImportError as e:
    KOKORO_AVAILABLE = False
    print(f"⚠️ kokoro-onnx not installed: {e}")

# ================= НОРМАЛИЗАЦИЯ ТЕКСТА =================
try:
    from ru_normalizr import Normalizer, NormalizeOptions
    NORMALIZATION_AVAILABLE = True
except ImportError:
    NORMALIZATION_AVAILABLE = False
    print("⚠️ ru-normalizr not installed. Numbers and symbols will not be normalized.")

_normalizer = None
if NORMALIZATION_AVAILABLE:
    try:
        _normalizer = Normalizer(NormalizeOptions.tts())
        print("✅ ru-normalizr loaded")
    except Exception as e:
        print(f"⚠️ Failed to create Normalizer: {e}")
        NORMALIZATION_AVAILABLE = False


def normalize_text(text: str) -> str:
    if not NORMALIZATION_AVAILABLE or _normalizer is None:
        return text
    try:
        return _normalizer.normalize(text)
    except Exception as e:
        print(f"⚠️ Normalization error: {e}. Using original text.")
        return text


# ================= ABBREVIATIONS (JSON) =================
_ABBREV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'abbreviations.json')
try:
    with open(_ABBREV_FILE, 'r', encoding='utf-8') as _f:
        _ABBREV_DICT = json.load(_f)
    print(f"✅ abbreviations.json loaded ({len(_ABBREV_DICT)} entries)")
except Exception:
    _ABBREV_DICT = {}
    print("⚠️ abbreviations.json not found — abbreviations not expanded")


# ================= АНГЛИЙСКАЯ НОРМАЛИЗАЦИЯ (num2words) =================
try:
    from num2words import num2words
    EN_NORMALIZATION_AVAILABLE = True
    print("✅ English Normalizer (num2words) loaded")
except ImportError:
    EN_NORMALIZATION_AVAILABLE = False
    print("⚠️ num2words not installed. English numbers will not be spoken. "
          "Install: pip install num2words")


def normalize_en_text(text: str) -> str:
    """Превращает цифры и спецсимволы в английские слова для Silero."""
    if not text:
        return text
    text = re.sub(r"\([()]*[А-Яа-яЁё]+[()]*\)", "", text)
    if not EN_NORMALIZATION_AVAILABLE:
        return text
    try:
        # 0. Аббревиатуры из JSON (длинные первыми)
        for abbr in sorted(_ABBREV_DICT.keys(), key=len, reverse=True):
            if abbr[-1] == '.':
                pattern = re.escape(abbr)
            else:
                pattern = r'\b' + re.escape(abbr) + r'\b'
            text = re.sub(pattern, ' ' + _ABBREV_DICT[abbr] + ' ', text)
        text = re.sub(r'\s+', ' ', text).strip()

        # 1. Валюты
        text = re.sub(r'\$(\d+(?:\.\d+)?)', r'\1 dollars', text)
        text = re.sub(r'£(\d+(?:\.\d+)?)', r'\1 pounds', text)
        text = re.sub(r'€(\d+(?:\.\d+)?)', r'\1 euros', text)

        # 2. Проценты
        text = re.sub(r'(\d+)%', r'\1 percent', text)

        # 3. Порядковые (1st, 2nd, 3rd, 21st, 4th)
        def replace_ordinal(match):
            val = int(match.group(1))
            return num2words(val, to='ordinal', lang='en')
        text = re.sub(r'\b(\d+)(?:st|nd|rd|th)\b', replace_ordinal, text, flags=re.IGNORECASE)

        # 4. Года (1800–2099)
        def replace_year(match):
            val = int(match.group(0))
            if 1800 <= val <= 2099:
                return num2words(val, to='year', lang='en')
            return num2words(val, lang='en')
        text = re.sub(r'\b(1[89]\d{2}|20\d{2})\b', replace_year, text)

        # 5. Дроби и десятичные (3.14 → three point one four)
        def replace_decimal(match):
            whole, frac = match.group(1), match.group(2)
            whole_str = num2words(int(whole), lang='en')
            frac_str = " ".join([num2words(int(d), lang='en') for d in frac])
            return f"{whole_str} point {frac_str}"
        text = re.sub(r'\b(\d+)\.(\d+)\b', replace_decimal, text)

        # 6. Обычные целые числа
        def replace_number(match):
            return num2words(int(match.group(0)), lang='en')
        text = re.sub(r'\b\d+\b', replace_number, text)

        # 7. Спецсимволы
        text = text.replace('&', ' and ')
        text = text.replace('@', ' at ')
        text = text.replace('+', ' plus ')

        text = re.sub(r'\s+', ' ', text).strip()
        return text
    except Exception as e:
        print(f"⚠️ EN normalization error: {e}")
        return text
# =========================================================================


# ================= ОСВОБОЖДЕНИЕ ПАМЯТИ =================
try:
    _libc = ctypes.CDLL("libc.so.6")
    _HAS_MALLOC_TRIM = True
except Exception:
    _libc = None
    _HAS_MALLOC_TRIM = False


def _malloc_trim():
    """Возвращает освобождённые страницы glibc обратно ядру ОС (только Linux)."""
    if _HAS_MALLOC_TRIM:
        try:
            _libc.malloc_trim(0)
        except Exception:
            pass


def _get_rss_mb():
    """RSS текущего процесса в мегабайтах (только Linux)."""
    try:
        with open('/proc/self/status', 'r') as f:
            for line in f:
                if line.startswith('VmRSS:'):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return -1


def _get_swap_mb():
    """Swap текущего процесса в мегабайтах (только Linux)."""
    try:
        with open('/proc/self/status', 'r') as f:
            for line in f:
                if line.startswith('VmSwap:'):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return -1


def _force_memory_release():
    """gc.collect + malloc_trim — освобождает память Python и возвращает её ОС."""
    gc.collect()
    _malloc_trim()


app = Flask(__name__)

# ================= ПУТИ =================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, 'static')
AUDIO_DIR = os.path.join(STATIC_DIR, 'audio')
MODELS_DIR = os.path.join(BASE_DIR, 'models')
PROGRESS_FILE = os.path.join(BASE_DIR, 'progress.json')
BOOKMARKS_FILE = os.path.join(BASE_DIR, 'bookmarks.json')
TEMP_TXT = os.path.join(BASE_DIR, 'temp_input.txt')

CACHE_TTL_SECONDS = 600

os.makedirs(AUDIO_DIR, exist_ok=True)
os.makedirs(MODELS_DIR, exist_ok=True)

if os.path.isdir('/sdcard/Music/Youtube/1'):
    AUDIOBOOKS_DIR = '/sdcard/Music/Youtube/1/audiobooks'
else:
    AUDIOBOOKS_DIR = os.path.join(BASE_DIR, 'audiobooks')
os.makedirs(AUDIOBOOKS_DIR, exist_ok=True)


def find_ffmpeg_executable():
    exe_name = 'ffmpeg.exe' if os.name == 'nt' else 'ffmpeg'
    for candidate in (
        os.path.join(BASE_DIR, exe_name),
        os.path.join(BASE_DIR, 'bin', exe_name),
    ):
        if os.path.isfile(candidate):
            return candidate
    return shutil.which(exe_name) or shutil.which('ffmpeg') or exe_name


FFMPEG_BIN = find_ffmpeg_executable()

# ================= LOCK'И =================
silero_lock = RLock()
edge_tts_lock = Lock()

# ================= PIPER =================
def find_piper_executable():
    env_path = os.getenv("PIPER_CMD")
    if env_path:
        return env_path
    local_win = os.path.join(BASE_DIR, 'piper', 'piper.exe')
    local_linux = os.path.join(BASE_DIR, 'piper', 'piper')
    if os.name == 'nt' and os.path.exists(local_win):
        return local_win
    if os.path.exists(local_linux):
        return local_linux
    termux_path = "/root/piper/piper"
    if os.path.exists(termux_path):
        return termux_path
    system_piper = shutil.which("piper.exe") if os.name == 'nt' else shutil.which("piper")
    return system_piper if system_piper else ("piper.exe" if os.name == 'nt' else "piper")


PIPER_CMD = find_piper_executable()

MODELS = {
    'piper-en-lessac': 'en_US-lessac-medium.onnx',
    'piper-en-ryan': 'en_US-ryan-medium.onnx',
    'piper-ru-irina': 'ru_RU-irina-medium.onnx',
    'piper-ru-ruslan': 'ru_RU-ruslan-medium.onnx'
}

# ================= SILERO =================
SILERO_RU_MODEL = os.path.join(MODELS_DIR, 'v5_ru.pt')
SILERO_EN_MODEL = os.path.join(MODELS_DIR, 'v3_en.pt')

SILERO_RU_VOICES = {'aidar', 'baya', 'kseniya', 'xenia', 'eugene'}
SILERO_EN_VOICE_IDS = [56]  # только Silero EN
SILERO_VOICES = ({f'silero-{v}' for v in SILERO_RU_VOICES} |
                 {f'silero-en_{i}' for i in SILERO_EN_VOICE_IDS})

SILERO_RELOAD_EVERY = 40
SILERO_RSS_LOG_EVERY = 10

# ================= KOKORO КОНСТАНТЫ =================
KOKORO_MODEL_PATH = os.path.join(MODELS_DIR, 'kokoro-v1.0.fp16.onnx')
KOKORO_VOICES_PATH = os.path.join(MODELS_DIR, 'voices-v1.0.bin')

# Единственный EN-голос, остающийся на Silero
SILERO_EN_SILERO_VOICE = 'en_56'

# Голоса Kokoro (порядок = приоритет качества)
KOKORO_EN_VOICES = [
    'af_heart', 'af_bella', 'af_sarah', 'am_michael',
    'am_fenrir', 'bf_emma', 'bm_george',
    'af_nicole', 'af_sky', 'af_alloy', 'af_aoede',
    'af_jessica', 'af_kore', 'af_nova', 'af_river',
    'am_adam', 'am_echo', 'am_eric', 'am_liam',
    'am_onyx', 'am_puck', 'am_santa',
    'bf_alice', 'bf_isabella', 'bf_lily',
    'bm_daniel', 'bm_fable', 'bm_lewis',
]


def en_id_to_kokoro_voice(en_id):
    """en_0...en_117 → имя голоса Kokoro (циклически). en_56 не должен сюда попадать."""
    try:
        idx = int(en_id.replace('en_', ''))
    except (ValueError, AttributeError):
        idx = 0
    return KOKORO_EN_VOICES[idx % len(KOKORO_EN_VOICES)]

silero_model = None
silero_model_path = None
torch_module = None
_silero_request_count = 0

# ================= KOKORO STATE =================
kokoro_model = None
kokoro_lock = Lock()


def get_kokoro_model():
    """Ленивая загрузка Kokoro ONNX. ONNX inference thread-safe, лок только на загрузку."""
    global kokoro_model
    with kokoro_lock:
        if kokoro_model is not None:
            return kokoro_model
        if not KOKORO_AVAILABLE:
            raise RuntimeError("kokoro-onnx not installed. pip install kokoro-onnx soundfile")
        if not os.path.exists(KOKORO_MODEL_PATH):
            raise FileNotFoundError(f"Kokoro model not found: {KOKORO_MODEL_PATH}")
        if not os.path.exists(KOKORO_VOICES_PATH):
            raise FileNotFoundError(f"Kokoro voices file not found: {KOKORO_VOICES_PATH}")
        print("⏳ Loading Kokoro ONNX...", flush=True)
        kokoro_model = kokoro_onnx.Kokoro(KOKORO_MODEL_PATH, KOKORO_VOICES_PATH)
        print("✅ Kokoro ready", flush=True)
        return kokoro_model


def synthesize_kokoro(text, kokoro_voice, output_path):
    """Генерация EN через Kokoro. Скорость всегда 1.0, ускорение — на фронте через playbackRate."""
    model = get_kokoro_model()
    samples, sample_rate = model.create(
        text,
        voice=kokoro_voice,
        speed=1.0,
        lang="en-us",
    )
    sf.write(output_path, samples, sample_rate)


def get_silero_model(model_path):
    global silero_model, silero_model_path, torch_module
    with silero_lock:
        if silero_model is not None and silero_model_path == model_path:
            return silero_model
        if silero_model is not None:
            print(f"♻️ Unloading {os.path.basename(silero_model_path or '?')}...", flush=True)
            del silero_model
            silero_model = None
            silero_model_path = None
            _force_memory_release()
        if not os.path.exists(model_path):
            raise FileNotFoundError(
                f"Silero model not found: {model_path}. "
                f"Download manually from https://models.silero.ai/models/tts/"
            )
        if torch_module is None:
            import torch
            torch.set_num_threads(2)
            torch_module = torch
        print(f"⏳ Loading {os.path.basename(model_path)}...", flush=True)
        silero_model = torch_module.package.PackageImporter(model_path).load_pickle("tts_models", "model")
        silero_model.to(torch_module.device('cpu'))
        silero_model_path = model_path
        print(f"✅ Silero ready | RSS: {_get_rss_mb()} MB | Swap: {_get_swap_mb()} MB", flush=True)
        return silero_model


def save_tensor_to_wav(audio_tensor, output_path, sample_rate=24000):
    audio_data = (audio_tensor.clamp(-1.0, 1.0) * 32767).to(torch_module.int16).cpu().numpy()
    with wave.open(output_path, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(audio_data.tobytes())


def synthesize_silero(text, voice_id, output_path):
    """voice_id: 'xenia' (RU) или 'en_56' (EN)."""
    global silero_model, silero_model_path, _silero_request_count
    is_english = voice_id.startswith('en_')

    with silero_lock:
        if is_english:
            model = get_silero_model(SILERO_EN_MODEL)
            sample_rate = 24000
            with torch_module.no_grad():
                audio = model.apply_tts(text=text, speaker=voice_id, sample_rate=sample_rate)
        else:
            model = get_silero_model(SILERO_RU_MODEL)
            sample_rate = 24000
            with torch_module.no_grad():
                audio = model.apply_tts(
                    text=text, speaker=voice_id, sample_rate=sample_rate,
                    put_accent=True, put_yo=True
                )

        save_tensor_to_wav(audio, output_path, sample_rate)
        del audio
        _force_memory_release()

        _silero_request_count += 1
        if _silero_request_count % SILERO_RSS_LOG_EVERY == 0:
            print(
                f"📊 Silero #{_silero_request_count} | "
                f"RSS: {_get_rss_mb()} MB | Swap: {_get_swap_mb()} MB",
                flush=True
            )
        if _silero_request_count % SILERO_RELOAD_EVERY == 0:
            rss_before = _get_rss_mb()
            swap_before = _get_swap_mb()
            print(
                f"♻️ Reloading Silero after {_silero_request_count} requests "
                f"(RSS before: {rss_before} MB, Swap: {swap_before} MB)",
                flush=True
            )
            silero_model = None
            silero_model_path = None
            _force_memory_release()
            print(
                f"✅ Silero unloaded | RSS after: {_get_rss_mb()} MB | Swap: {_get_swap_mb()} MB",
                flush=True
            )


# ================= EDGE TTS =================
def run_edge_tts_cli(text, voice, output_path, timeout_sec=30):
    with edge_tts_lock:
        clean_text = text.strip()
        if not clean_text:
            raise ValueError("Empty text fragment")
        with open(TEMP_TXT, 'w', encoding='utf-8') as f:
            f.write(clean_text)
        cmd = [
            sys.executable, '-m', 'edge_tts',
            '-f', TEMP_TXT,
            '-v', voice,
            '--write-media', output_path
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)
        if proc.returncode != 0:
            err = proc.stderr.strip() or f"Error code: {proc.returncode}"
            raise RuntimeError(err)
        if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
            raise FileNotFoundError("Audio file was not created")


# ================= КЭШ И УТИЛИТЫ =================
def cleanup_old_audio():
    now = time.time()
    for ext in ('*.mp3', '*.wav'):
        for f in glob.glob(os.path.join(AUDIO_DIR, ext)):
            try:
                if os.stat(f).st_mtime < (now - CACHE_TTL_SECONDS):
                    os.remove(f)
            except Exception:
                pass


def _has_speakable_chars(s: str) -> bool:
    """Проверяет, есть ли в строке хотя бы одна буква или цифра."""
    return bool(re.search(r'[A-Za-zА-Яа-яЁё0-9]', s or ''))


def split_into_chunks(text, max_chars=300, min_chars=20):
    cleaned = " ".join(text.split()).strip()
    if not cleaned or not _has_speakable_chars(cleaned):
        return []
    abbreviations = [
        "т.е.", "т.к.", "т.д.", "т.п.", "и т.д.", "и т.п.",
        "г-н.", "г-жа.", "д-р.", "проф.", "акад.", "доц.",
        "руб.", "коп.", "Mr.", "Mrs.", "Ms.", "Dr.", "e.g.", "i.e.", "etc."
    ]
    working_text = cleaned
    replacements = {}
    working_text = re.sub(r'(\d+)\.(\d+)', r'\1@@DOT@@\2', working_text)
    working_text = re.sub(r'\b([A-ZА-ЯЁ])\.\s*([A-ZА-ЯЁ])\.', r'\1@@DOT@@\2@@DOT@@', working_text)
    working_text = re.sub(r'\b([A-ZА-ЯЁ])\.\s+(?=[A-ZА-ЯЁ])', r'\1@@DOT@@ ', working_text)
    for idx, abbr in enumerate(abbreviations):
        matches = list(re.finditer(re.escape(abbr), working_text, flags=re.IGNORECASE))
        for m in reversed(matches):
            token = f"@@ABBR_{idx}_{m.start()}@@"
            replacements[token] = m.group(0)
            working_text = working_text[:m.start()] + token + working_text[m.end():]
    raw_sentences = re.split(r'(?<=[\.\?!])\s+(?=[A-ZА-ЯЁ\d«"\(])', working_text)
    restored_sentences = []
    for s in raw_sentences:
        s_restored = s.replace('@@DOT@@', '.')
        for token, original in replacements.items():
            if token in s_restored:
                s_restored = s_restored.replace(token, original)
        s_restored = s_restored.strip()
        if s_restored and _has_speakable_chars(s_restored):
            restored_sentences.append(s_restored)
    sub_divided = []
    for sent in restored_sentences:
        if len(sent) > max_chars:
            clauses = re.split(r'(?<=[\,\;\:\—])\s+', sent)
            curr = ""
            for cl in clauses:
                if len(curr) + len(cl) + 1 <= max_chars:
                    curr = f"{curr} {cl}".strip()
                else:
                    if curr and _has_speakable_chars(curr):
                        sub_divided.append(curr)
                    curr = cl
            if curr and _has_speakable_chars(curr):
                sub_divided.append(curr)
        else:
            sub_divided.append(sent)
    chunks = []
    buffer = ""
    for s in sub_divided:
        if not buffer:
            buffer = s
        elif len(buffer) + len(s) + 1 <= max_chars:
            buffer = f"{buffer} {s}"
            chunks.append(buffer)
            buffer = ""
        else:
            chunks.append(buffer)
            buffer = s
    if buffer:
        chunks.append(buffer)
    merged = []
    for chunk in chunks:
        if not _has_speakable_chars(chunk):
            continue
        if merged and (len(chunk) < min_chars or len(merged[-1]) < min_chars):
            merged[-1] = f"{merged[-1]} {chunk}".strip()
        else:
            merged.append(chunk)
    return merged


def load_progress_data():
    if os.path.exists(PROGRESS_FILE):
        try:
            with open(PROGRESS_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_progress_data(data):
    with open(PROGRESS_FILE, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=4)


# ================= ЗАКЛАДКИ =================
def load_bookmarks_data():
    if os.path.exists(BOOKMARKS_FILE):
        try:
            with open(BOOKMARKS_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_bookmarks_data(data):
    with open(BOOKMARKS_FILE, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=4)


# ================= AUDIOBOOK BUILDER =================
audiobook_jobs = {}
jobs_lock = Lock()


def sanitize_filename(name: str) -> str:
    base = os.path.splitext(name or 'audiobook')[0]
    safe = re.sub(r'[\\/:*?"<>|]+', '_', base).strip(' ._')
    return (safe or 'audiobook')[:80]


def make_silence_wav(path: str, duration_ms: int, sample_rate: int = 24000):
    n_samples = int(sample_rate * max(0, duration_ms) / 1000.0)
    with wave.open(path, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b'\x00\x00' * n_samples)


def synthesize_chunk_to_wav(text: str, voice: str, output_path: str):
    # Synthesizes a single chunk using Kokoro, Silero, or Piper.
    if voice.startswith('kokoro-'):
        kokoro_voice = voice.replace('kokoro-', '')
        tts_text = normalize_en_text(text)
        if not _has_speakable_chars(tts_text):
            tts_text = text.strip()
        synthesize_kokoro(text=tts_text, kokoro_voice=kokoro_voice, output_path=output_path)
        return

    if voice in SILERO_VOICES:
        speaker_name = voice.replace('silero-', '')
        is_english = speaker_name.startswith('en_')
        tts_text = normalize_en_text(text) if is_english else normalize_text(text)
        if not _has_speakable_chars(tts_text):
            tts_text = text.strip()
        synthesize_silero(text=tts_text, voice_id=speaker_name, output_path=output_path)
        return

    if voice in MODELS:
        model_path = os.path.join(MODELS_DIR, MODELS[voice])
        if not os.path.exists(model_path):
            raise FileNotFoundError(f"Model {MODELS[voice]} not found")
        tts_text = normalize_en_text(text) if voice.startswith('piper-en') else normalize_text(text)
        if not _has_speakable_chars(tts_text):
            tts_text = text.strip()
        cmd = [PIPER_CMD, '--model', model_path, '--output_file', output_path]
        result = subprocess.run(cmd, input=tts_text.encode('utf-8'), capture_output=True, timeout=60)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.decode('utf-8', errors='ignore'))
        return

    raise ValueError(f"Unknown voice: {voice}")


def _run_audiobook_job(job_id: str, book_name: str, chunks: list, voice: str, pause_ms: int, chunk_voices: list = None):
    tmp_dir = os.path.join(AUDIOBOOKS_DIR, f"_tmp_{job_id}")
    os.makedirs(tmp_dir, exist_ok=True)
    started_at = time.time()
    total = len(chunks)
    wav_files = []
    detected_sr = 24000

    try:
        with jobs_lock:
            audiobook_jobs[job_id]['phase'] = 'Synthesizing chunks...'

        gen_started_at = time.time()
        for idx, chunk_text in enumerate(chunks):
            with jobs_lock:
                if audiobook_jobs[job_id]['cancel_requested']:
                    audiobook_jobs[job_id]['status'] = 'cancelled'
                    audiobook_jobs[job_id]['phase'] = 'Cancelled by user'
                    return
                audiobook_jobs[job_id]['current_text'] = chunk_text[:90]

            out_wav = os.path.join(tmp_dir, f"chunk_{idx:05d}.wav")
            current_chunk_voice = (chunk_voices[idx] if chunk_voices and idx < len(chunk_voices) and chunk_voices[idx] else voice)
            synthesize_chunk_to_wav(chunk_text, current_chunk_voice, out_wav)
            wav_files.append(out_wav)

            if idx == 0 and os.path.exists(out_wav):
                try:
                    with wave.open(out_wav, 'rb') as wf:
                        detected_sr = wf.getframerate()
                except Exception:
                    detected_sr = 24000

            done = idx + 1
            elapsed = time.time() - gen_started_at
            avg_per_chunk = elapsed / done
            eta_sec = max(0.0, avg_per_chunk * (total - done))
            percent = round((done / total) * 100, 1)

            with jobs_lock:
                job = audiobook_jobs[job_id]
                job['done_chunks'] = done
                job['percent'] = percent
                job['elapsed_sec'] = round(time.time() - started_at, 1)
                job['eta_sec'] = round(eta_sec, 1)

            if done % 10 == 0 or done == total:
                print(f"📚 [{job_id[:6]}] {done}/{total} ({percent}%) | ETA: {int(eta_sec)}s", flush=True)

        with jobs_lock:
            audiobook_jobs[job_id]['status'] = 'merging'
            audiobook_jobs[job_id]['phase'] = 'Merging into MP3 via FFmpeg...'
            audiobook_jobs[job_id]['eta_sec'] = 0

        concat_list_path = os.path.join(tmp_dir, 'concat.txt')
        silence_path = None
        if pause_ms > 0:
            silence_path = os.path.join(tmp_dir, 'silence.wav')
            make_silence_wav(silence_path, pause_ms, sample_rate=detected_sr)

        with open(concat_list_path, 'w', encoding='utf-8') as f:
            for i, wf_path in enumerate(wav_files):
                safe_p = wf_path.replace('\\', '/').replace("'", "'\\''")
                f.write(f"file '{safe_p}'\n")
                if silence_path and i < len(wav_files) - 1:
                    safe_s = silence_path.replace('\\', '/').replace("'", "'\\''")
                    f.write(f"file '{safe_s}'\n")

        timestamp = time.strftime("%Y%m%d_%H%M%S")
        safe_title = sanitize_filename(book_name)
        out_filename = f"{safe_title}_{timestamp}.mp3"
        out_filepath = os.path.join(AUDIOBOOKS_DIR, out_filename)

        cmd = [
            FFMPEG_BIN, '-y',
            '-f', 'concat', '-safe', '0',
            '-i', concat_list_path,
            '-ar', str(detected_sr), '-ac', '1',
            '-c:a', 'libmp3lame', '-b:a', '192k',
            out_filepath
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"FFmpeg error: {proc.stderr[-400:]}")

        with jobs_lock:
            job = audiobook_jobs[job_id]
            job['status'] = 'done'
            job['phase'] = 'Done!'
            job['percent'] = 100.0
            job['elapsed_sec'] = round(time.time() - started_at, 1)
            job['eta_sec'] = 0
            job['output_filename'] = out_filename
            job['download_url'] = f'/api/audiobook/download/{out_filename}'

        print(f"✅ Audiobook ready: {out_filepath}", flush=True)

    except Exception as e:
        print(f"❌ Audiobook build error [{job_id[:6]}]: {e}", flush=True)
        with jobs_lock:
            audiobook_jobs[job_id]['status'] = 'error'
            audiobook_jobs[job_id]['phase'] = 'Error'
            audiobook_jobs[job_id]['error'] = str(e)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        _force_memory_release()


# ================= РОУТЫ =================
@app.route('/')
def index():
    return render_template('index.html')


@app.route('/manifest.json')
def serve_manifest():
    return send_from_directory(STATIC_DIR, 'manifest.json', mimetype='application/manifest+json')


@app.route('/sw.js')
def serve_sw():
    response = send_from_directory(STATIC_DIR, 'sw.js', mimetype='application/javascript')
    response.headers['Service-Worker-Allowed'] = '/'
    return response


@app.route('/save_progress', methods=['POST'])
def save_progress():
    data = request.json or {}
    book_name = data.get('book_name')
    index = data.get('index')
    if not book_name:
        return jsonify({'success': False, 'error': 'Missing book_name'})
    progress = load_progress_data()
    progress[book_name] = {
        'index': index,
        'updated_at': time.strftime("%Y-%m-%d %H:%M:%S")
    }
    save_progress_data(progress)
    return jsonify({'success': True})


@app.route('/load_progress', methods=['GET'])
def load_progress():
    book_name = request.args.get('book_name')
    progress = load_progress_data()
    return jsonify(progress.get(book_name, {'index': 0}))


@app.route('/api/bookmarks', methods=['GET'])
def get_bookmarks():
    book_name = request.args.get('book_name')
    if not book_name:
        return jsonify({'success': False, 'error': 'Missing book_name'})
    data = load_bookmarks_data()
    return jsonify({'success': True, 'bookmarks': data.get(book_name, [])})


@app.route('/api/bookmarks/save', methods=['POST'])
def save_bookmark():
    data = request.json or {}
    book_name = data.get('book_name')
    if not book_name:
        return jsonify({'success': False, 'error': 'Missing book_name'})
    unit_index = data.get('unit_index')
    if unit_index is None:
        return jsonify({'success': False, 'error': 'Missing unit_index'})

    paragraph_index = data.get('paragraph_index', 0)
    text = (data.get('text') or '')[:300]
    name = (data.get('name') or '').strip() or text[:40]

    bookmarks = load_bookmarks_data()
    book_bm = bookmarks.get(book_name, [])

    bm = {
        'id': int(time.time() * 1000),
        'unit_index': unit_index,
        'paragraph_index': paragraph_index,
        'text': text,
        'name': name,
        'created_at': time.strftime("%Y-%m-%d %H:%M:%S")
    }
    book_bm.append(bm)
    book_bm.sort(key=lambda x: x['unit_index'])
    bookmarks[book_name] = book_bm
    save_bookmarks_data(bookmarks)
    return jsonify({'success': True, 'bookmark': bm})


@app.route('/api/bookmarks/delete', methods=['POST'])
def delete_bookmark():
    data = request.json or {}
    book_name = data.get('book_name')
    bm_id = data.get('id')
    if not book_name or bm_id is None:
        return jsonify({'success': False, 'error': 'Missing params'})

    bookmarks = load_bookmarks_data()
    book_bm = bookmarks.get(book_name, [])
    book_bm = [b for b in book_bm if b['id'] != bm_id]
    bookmarks[book_name] = book_bm
    save_bookmarks_data(bookmarks)
    return jsonify({'success': True})


@app.route('/api/split', methods=['POST'])
def api_split():
    data = request.get_json(silent=True) or {}
    if 'paragraphs' in data and isinstance(data['paragraphs'], list):
        results = [split_into_chunks(p) for p in data['paragraphs']]
        return jsonify({'results': results})
    text = data.get('text', '')
    if not text:
        return jsonify({'chunks': []})
    return jsonify({'chunks': split_into_chunks(text)})


@app.route('/synthesize', methods=['POST'])
def synthesize():
    text = (request.form.get('text') or (request.json or {}).get('text') or '').strip()
    voice = (request.form.get('voice') or (request.json or {}).get('voice') or 'ru-RU-DmitryNeural').strip()

    if not text or not _has_speakable_chars(text):
        return jsonify({'success': False, 'error': 'Text has no speakable characters'}), 400

    cleanup_old_audio()

    hash_seed = f"{text}_{voice}".encode('utf-8')
    cache_hash = hashlib.md5(hash_seed).hexdigest()

    try:
        # ================= KOKORO (EN) =================
        if voice.startswith('kokoro-'):
            kokoro_voice = voice.replace('kokoro-', '')
            tts_text = normalize_en_text(text)
            if not _has_speakable_chars(tts_text):
                return jsonify({'success': False, 'error': 'Normalized text is empty'}), 400

            filename = f"speech_kokoro_{cache_hash}.wav"
            filepath = os.path.join(AUDIO_DIR, filename)

            if os.path.exists(filepath) and (time.time() - os.path.getmtime(filepath) < CACHE_TTL_SECONDS):
                return jsonify({'success': True, 'audio_url': f'/static/audio/{filename}',
                                'engine': 'kokoro', 'cached': True})

            try:
                synthesize_kokoro(text=tts_text, kokoro_voice=kokoro_voice, output_path=filepath)
                return jsonify({'success': True, 'audio_url': f'/static/audio/{filename}',
                                'engine': 'kokoro', 'cached': False})
            except Exception as kokoro_err:
                print(f"❌ Kokoro failed ({kokoro_err})", flush=True)
                return jsonify({'success': False, 'error': f'Kokoro: {kokoro_err}'}), 500

        # --- 1. SILERO ---
        if voice in SILERO_VOICES:
            speaker_name = voice.replace('silero-', '')
            is_english = speaker_name.startswith('en_')

            # SILERO (RU + en_56)
            tts_text = normalize_en_text(text) if is_english else normalize_text(text)
            if not _has_speakable_chars(tts_text):
                return jsonify({'success': False, 'error': 'Normalized text is empty'}), 400

            filename = f"speech_silero_{cache_hash}.wav"
            filepath = os.path.join(AUDIO_DIR, filename)

            if os.path.exists(filepath) and (time.time() - os.path.getmtime(filepath) < CACHE_TTL_SECONDS):
                return jsonify({'success': True, 'audio_url': f'/static/audio/{filename}',
                                'engine': 'silero', 'cached': True})

            try:
                synthesize_silero(text=tts_text, voice_id=speaker_name, output_path=filepath)
                return jsonify({'success': True, 'audio_url': f'/static/audio/{filename}',
                                'engine': 'silero', 'cached': False})
            except Exception as silero_err:
                print(f"⚠️ Silero failed ({silero_err})", flush=True)
                return jsonify({'success': False, 'error': f'Silero: {silero_err}'}), 500

        # --- 2. PIPER ---
        elif voice in MODELS:
            model_name = MODELS[voice]
            model_path = os.path.join(MODELS_DIR, model_name)

            if not os.path.exists(model_path):
                return jsonify({'success': False, 'error': f'Model {model_name} not found'})

            filename = f"speech_{cache_hash}.wav"
            filepath = os.path.join(AUDIO_DIR, filename)

            if os.path.exists(filepath) and (time.time() - os.path.getmtime(filepath) < CACHE_TTL_SECONDS):
                return jsonify({'success': True, 'audio_url': f'/static/audio/{filename}',
                                'engine': 'piper', 'cached': True})

            cmd = [PIPER_CMD, '--model', model_path, '--output_file', filepath]
            result = subprocess.run(cmd, input=normalize_text(text).encode('utf-8'),
                                    capture_output=True, timeout=60)

            if result.returncode != 0:
                return jsonify({'success': False,
                                'error': result.stderr.decode('utf-8', errors='ignore')})

            return jsonify({'success': True, 'audio_url': f'/static/audio/{filename}',
                            'engine': 'piper', 'cached': False})

        else:
            return jsonify({'success': False, 'error': f'Unknown voice: {voice}'}), 400

    except subprocess.TimeoutExpired:
        return jsonify({'success': False, 'error': 'Audio generation timed out.'}), 504
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ================= AUDIOBOOK EXPORT ROUTES =================
@app.route('/api/audiobook/start', methods=['POST'])
def audiobook_start():
    data = request.get_json(silent=True) or {}
    book_name = data.get('book_name') or 'audiobook'
    raw_chunks = data.get('chunks') or []
    raw_voices = data.get('voices') or []
    chunks = []
    chunk_voices = []
    for i, c in enumerate(raw_chunks):
        if _has_speakable_chars(c):
            chunks.append(c.strip())
            v = raw_voices[i].strip() if i < len(raw_voices) and isinstance(raw_voices[i], str) else ''
            chunk_voices.append(v)
    voice = (data.get('voice') or 'silero-xenia').strip()
    pause_ms = int(data.get('pause_ms', 300))

    if not chunks:
        return jsonify({'success': False, 'error': 'No speakable text to build audiobook'}), 400

    with jobs_lock:
        for existing in audiobook_jobs.values():
            if existing['status'] in ('running', 'merging'):
                return jsonify({'success': False, 'error': 'Another audiobook build is already running'}), 409

        job_id = uuid.uuid4().hex
        audiobook_jobs[job_id] = {
            'job_id': job_id,
            'book_name': book_name,
            'status': 'running',
            'phase': 'Starting...',
            'done_chunks': 0,
            'total_chunks': len(chunks),
            'percent': 0.0,
            'elapsed_sec': 0.0,
            'eta_sec': None,
            'current_text': '',
            'output_filename': None,
            'download_url': None,
            'error': None,
            'cancel_requested': False,
        }

    t = Thread(
        target=_run_audiobook_job,
        args=(job_id, book_name, chunks, voice, pause_ms, chunk_voices),
        daemon=True
    )
    t.start()
    return jsonify({'success': True, 'job_id': job_id, 'total_chunks': len(chunks)})


@app.route('/api/audiobook/status/<job_id>', methods=['GET'])
def audiobook_status(job_id):
    with jobs_lock:
        job = audiobook_jobs.get(job_id)
        if not job:
            return jsonify({'success': False, 'error': 'Job not found'}), 404
        return jsonify({'success': True, **job})


@app.route('/api/audiobook/cancel/<job_id>', methods=['POST'])
def audiobook_cancel(job_id):
    with jobs_lock:
        job = audiobook_jobs.get(job_id)
        if not job:
            return jsonify({'success': False, 'error': 'Job not found'}), 404
        job['cancel_requested'] = True
        return jsonify({'success': True})


@app.route('/api/audiobook/download/<path:filename>', methods=['GET'])
def audiobook_download(filename):
    return send_from_directory(AUDIOBOOKS_DIR, filename, as_attachment=True)


@app.route('/api/audiobook/open-folder', methods=['POST'])
def audiobook_open_folder():
    try:
        if os.name == 'nt':
            os.startfile(AUDIOBOOKS_DIR)
        elif shutil.which('xdg-open'):
            subprocess.Popen(['xdg-open', AUDIOBOOKS_DIR])
        return jsonify({'success': True, 'path': AUDIOBOOKS_DIR})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


if __name__ == '__main__':
    with app.app_context():
        cleanup_old_audio()

    print("\n" + "=" * 60)
    print("📖 SileroRead TTS Server")
    print("🔊 Engine: Silero (RU + EN)")
    print(f"📦 RU model: {os.path.basename(SILERO_RU_MODEL)}")
    print(f"📦 EN model: {os.path.basename(SILERO_EN_MODEL)}")
    print(f"📝 RU Normalization: {'✅ ru-normalizr' if NORMALIZATION_AVAILABLE else '❌ disabled'}")
    print(f"📝 EN Normalization: {'✅ num2words' if EN_NORMALIZATION_AVAILABLE else '❌ disabled'}")
    print(f"🧹 malloc_trim:   {'✅ available' if _HAS_MALLOC_TRIM else '❌ not available'}")
    print(f"♻️  Silero reload: every {SILERO_RELOAD_EVERY} requests")
    print(f"🎙️  Kokoro (EN): {'✅ available' if KOKORO_AVAILABLE else '❌ disabled'}")
    print(f"🔀 EN routing: en_56 → Silero, kokoro-* → Kokoro")
    print(f"🎬 FFmpeg:     {FFMPEG_BIN}")
    print(f"📚 Audiobooks: {AUDIOBOOKS_DIR}")
    print("📍 UI:     http://127.0.0.1:5008")
    print("=" * 60 + "\n")

    app.run(debug=False, host='0.0.0.0', port=5008, threaded=True)