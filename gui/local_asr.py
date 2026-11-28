"""Offline SenseVoice + Silero transcription, with bounded ffmpeg input buffering.

Call ``transcribe(path, progress=callback)`` to get dictionaries with start/end
(seconds) and text.  The callback receives ``(processed_seconds, total_seconds)``;
total is None when ffprobe cannot determine it.  ETA can be estimated as
``elapsed * (total - processed) / processed`` when both values are positive.
A callback may raise to cancel; ffmpeg is terminated and the exception propagates.
No network access or model downloads are performed.  Set ``model_dir`` to the
folder containing ``sensevoice-onnx`` and ``silero`` to override the default.
"""
from pathlib import Path
import importlib
import math
import shutil
import subprocess
import tempfile

SAMPLE_RATE = 16000
WINDOW_SAMPLES = 512
DEFAULT_MODEL_DIR = Path.home() / '.dsh' / 'speech-to-text' / 'sensevoice' / 'models'


class LocalASRError(RuntimeError):
    """Missing prerequisite, media decoding, or local recognition failure."""


def check_dependencies(model_dir=None):
    """Return prerequisite problems and installation guidance; never download anything."""
    root = Path(model_dir) if model_dir is not None else DEFAULT_MODEL_DIR
    problems = []
    for name in ('numpy', 'sherpa_onnx'):
        try:
            importlib.import_module(name)
        except (ImportError, OSError) as exc:
            problems.append(f'{name} 不可用 ({exc})；请在运行本程序的 Python 环境中手动执行 '
                            'python -m pip install numpy sherpa-onnx')
    if not shutil.which('ffmpeg'):
        problems.append('找不到 ffmpeg；请手动安装 FFmpeg 并将 ffmpeg 加入 PATH。')
    for rel in ('sensevoice-onnx/model.int8.onnx', 'sensevoice-onnx/tokens.txt',
                'silero/silero_vad.onnx'):
        path = root / rel
        if not path.is_file() or path.stat().st_size == 0:
            problems.append(f'模型文件缺失或为空: {path}；请手动准备对应 SenseVoice int8、tokens 和 Silero VAD 模型。')
    return problems


def _duration(path):
    probe = shutil.which('ffprobe')
    if not probe:
        return None
    try:
        p = subprocess.run([probe, '-v', 'error', '-show_entries', 'format=duration',
                            '-of', 'default=noprint_wrappers=1:nokey=1', str(path)],
                           capture_output=True, text=True, timeout=30, check=True)
        value = float(p.stdout.strip())
        return value if math.isfinite(value) and value > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def transcribe(path, *, model_dir=None, progress=None, num_threads=2, language='auto'):
    """Return VAD-aligned transcript segments; input is decoded incrementally.

    ``progress``, if supplied, is called with decoded audio time and optional
    ffprobe duration, including for silence. It can raise to cancel. For callers
    needing partial results, use :func:`iter_transcribe` instead.
    """
    return list(iter_transcribe(path, model_dir=model_dir, progress=progress,
                                num_threads=num_threads, language=language))


def iter_transcribe(path, *, model_dir=None, progress=None, num_threads=2, language='auto'):
    """Yield ``{'start': float, 'end': float, 'text': str}`` per VAD segment.

    Close the generator if stopping early, to promptly terminate ffmpeg. A VAD
    segment's own samples and recognition result must fit in memory. Silence and
    unprocessed full media are not accumulated; VAD has a bounded 60 s buffer.
    """
    path = Path(path)
    if not path.is_file():
        raise LocalASRError(f'输入文件不存在: {path}')
    if not isinstance(num_threads, int) or isinstance(num_threads, bool) or num_threads < 1:
        raise ValueError('num_threads must be a positive integer')
    problems = check_dependencies(model_dir)
    if problems:
        raise LocalASRError('\n'.join(problems))
    np = importlib.import_module('numpy')
    sherpa = importlib.import_module('sherpa_onnx')
    root = Path(model_dir) if model_dir is not None else DEFAULT_MODEL_DIR
    recognizer = sherpa.OfflineRecognizer.from_sense_voice(
        model=str(root / 'sensevoice-onnx/model.int8.onnx'),
        tokens=str(root / 'sensevoice-onnx/tokens.txt'),
        num_threads=num_threads, sample_rate=SAMPLE_RATE, language=language,
        use_itn=True, provider='cpu')
    config = sherpa.VadModelConfig()
    config.silero_vad.model = str(root / 'silero/silero_vad.onnx')
    config.sample_rate = SAMPLE_RATE
    config.num_threads = num_threads
    # Split long speech to bound memory, rather than retaining the full input.
    config.silero_vad.max_speech_duration = 30.0
    vad = sherpa.VoiceActivityDetector(config, buffer_size_in_seconds=60)
    total = _duration(path)
    command = [shutil.which('ffmpeg'), '-nostdin', '-v', 'error', '-i', str(path),
               '-vn', '-ac', '1', '-ar', str(SAMPLE_RATE), '-f', 's16le', 'pipe:1']
    samples_read = 0
    # A temporary file prevents stderr pipe deadlock without buffering it in RAM.
    with tempfile.TemporaryFile() as errors:
        try:
            proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors)
        except OSError as exc:
            raise LocalASRError(f'无法启动 ffmpeg: {exc}') from exc
        try:
            def drain():
                while not vad.empty():
                    segment = vad.front
                    stream = recognizer.create_stream()
                    stream.accept_waveform(SAMPLE_RATE, segment.samples)
                    recognizer.decode_stream(stream)
                    text = stream.result.text.strip()
                    start = segment.start / SAMPLE_RATE
                    end = min(segment.start + len(segment.samples), samples_read) / SAMPLE_RATE
                    vad.pop()
                    yield {'start': start, 'end': end, 'text': text}

            pending = b''
            while True:
                chunk = proc.stdout.read(WINDOW_SAMPLES * 2 - len(pending))
                if not chunk:
                    break
                pending += chunk
                if len(pending) < WINDOW_SAMPLES * 2:
                    continue
                audio = np.frombuffer(pending, dtype='<i2').astype(np.float32) / 32768.0
                pending = b''
                vad.accept_waveform(audio)
                samples_read += len(audio)
                yield from drain()
                if progress is not None:
                    progress(samples_read / SAMPLE_RATE, total)
            if len(pending) % 2:
                raise LocalASRError('ffmpeg 输出了不完整的 PCM 样本')
            if pending:
                audio = np.frombuffer(pending, dtype='<i2').astype(np.float32) / 32768.0
                # Pad to a complete VAD window; report only actual audio length.
                count = len(audio)
                vad.accept_waveform(np.pad(audio, (0, WINDOW_SAMPLES - count)))
                samples_read += count
            code = proc.wait()
            if code:
                errors.seek(0)
                detail = errors.read(8192).decode('utf-8', errors='replace').strip()
                raise LocalASRError(f'ffmpeg 解码失败 (退出码 {code}): {detail}')
            vad.flush()
            yield from drain()
            if progress is not None:
                progress(samples_read / SAMPLE_RATE, total)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            proc.stdout.close()
