"""Local conversion engine; no Qt or network dependency."""
from __future__ import annotations
import copy
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from fractions import Fraction
from PIL import Image, ImageOps, ImageColor
import psutil
from gpu_pipeline import Pipeline, input_depth, validate_video, inspect_acceleration, candidates, audio_copy_allowed

ROOT = Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent
VIDEO_CODECS = {
    'H.264': {'CPU': 'libx264', 'NVIDIA': 'h264_nvenc', 'Intel': 'h264_qsv', 'AMD': 'h264_amf'},
    'H.265': {'CPU': 'libx265', 'NVIDIA': 'hevc_nvenc', 'Intel': 'hevc_qsv', 'AMD': 'hevc_amf'},
    'VP9': {'CPU': 'libvpx-vp9', 'Intel': 'vp9_qsv'},
    'AV1': {'CPU': 'libsvtav1', 'NVIDIA': 'av1_nvenc', 'Intel': 'av1_qsv', 'AMD': 'av1_amf'},
}
VIDEO_FORMATS = {'mp4': ['H.264', 'H.265', 'AV1'], 'mkv': list(VIDEO_CODECS),
                 'mov': ['H.264', 'H.265'], 'webm': ['VP9', 'AV1']}
VIDEO_AUDIO = {'mp4': ['aac'], 'mov': ['aac', 'pcm_s16le'],
               'mkv': ['aac', 'libopus', 'flac', 'pcm_s16le'], 'webm': ['libopus']}
AUDIO_FORMATS = {'mp3': 'libmp3lame', 'wav': 'pcm_s16le', 'flac': 'flac', 'm4a': 'aac', 'aac': 'aac', 'opus': 'libopus'}
IMAGE_FORMATS = ['png', 'jpg', 'webp', 'bmp', 'tiff']

# Resource caps: untrusted media/settings must not drive unbounded scans,
# subprocess output, logs, or image allocations.
MAX_SCAN_FILES = 5000
MAX_SCAN_VISITED = 50000
MEDIA_EXTENSIONS = frozenset({
    '.mp4', '.mkv', '.mov', '.webm', '.avi', '.wmv', '.flv', '.m4v', '.mpg',
    '.mpeg', '.ts', '.m2ts', '.mts', '.3gp', '.3g2', '.ogv', '.vob', '.asf',
    '.rm', '.rmvb', '.f4v', '.divx', '.mxf', '.dv',
    '.mp3', '.wav', '.wave', '.flac', '.m4a', '.m4b', '.aac', '.opus', '.ogg',
    '.oga', '.wma', '.aif', '.aiff', '.mka', '.weba', '.amr', '.ac3', '.dts',
    '.ape', '.wv',
    '.png', '.jpg', '.jpeg', '.jfif', '.webp', '.bmp', '.tiff', '.tif', '.gif',
    '.avif', '.heic', '.heif', '.jxl', '.ico', '.ppm', '.pgm', '.pbm', '.pnm',
    '.tga', '.dds',
})
MAX_IMAGE_PIXELS = 100_000_000
MAX_IMAGE_FRAMES = 500
MAX_PROBE_STDOUT = 16 * 1024 * 1024
MAX_CAPTURED_STDOUT = 4 * 1024 * 1024
MAX_CAPTURED_STDERR = 1024 * 1024
MAX_FFMPEG_LOG = 512 * 1024
MAX_ERROR_DETAIL = 4000


def subprocess_options():
    return {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}


def is_unc_path(value):
    """True for \\\\server\\share or //server/share (incl. \\\\?\\ and \\\\.\\)."""
    return isinstance(value, str) and value.replace('/', '\\').startswith('\\\\')


def _is_absolute_path(value):
    if not value or '\x00' in value or is_unc_path(value) or value.startswith('\\'):
        return False  # UNC and drive-relative/rooted Windows paths are rejected
    if re.match(r'^[A-Za-z]:[\\/]', value):
        return True
    return Path(value).is_absolute()


def valid_tool_override(name, value):
    """String-level check (no filesystem access, so a UNC path in a planted
    settings.json never triggers an SMB lookup): an override must be an
    absolute, non-UNC path to a file literally named ffmpeg(.exe) or
    ffprobe(.exe), matching the requested tool."""
    if name not in ('ffmpeg', 'ffprobe') or not isinstance(value, str) or not value:
        return False
    expanded = os.path.expanduser(value)
    basename = re.split(r'[\\/]', expanded)[-1].lower()
    return _is_absolute_path(expanded) and basename in (name, name + '.exe')


def discover_tool(name, override=''):
    if name not in ('ffmpeg', 'ffprobe'):
        raise ValueError(f'不明なツールです: {name}')
    if override:
        if not valid_tool_override(name, override):
            raise ValueError(
                f'{name}の指定が不正です。絶対パスで{name}（.exe）ファイル自体を'
                f'指定してください（相対パス・UNCパス・別名ファイルは不可）: '
                f'{str(override)[:200]}')
        p = Path(override).expanduser()
        if not p.is_file():
            raise ValueError(f'{name}が見つかりません: {p}')
        return str(p.resolve())
    for folder in (ROOT / 'tools', ROOT):
        p = folder / (name + ('.exe' if os.name == 'nt' else ''))
        if p.is_file():
            return str(p.resolve())
    p = shutil.which(name)
    if not p or not valid_tool_override(name, p):
        raise ValueError(f'{name}が未設定です。toolsフォルダーへ配置するか、設定で実行ファイルを指定してください。')
    return str(Path(p).resolve())


def _tail_text(data, limit=MAX_ERROR_DETAIL):
    text = data.decode('utf-8', 'replace') if isinstance(data, (bytes, bytearray)) else str(data)
    return text if len(text) <= limit else '…(省略)…\n' + text[-limit:]


def _drain(stream, cap, keep_tail, out):
    """Read a pipe to EOF keeping at most cap bytes (head or tail), so a
    chatty/hostile child cannot exhaust memory or fill a temp file."""
    buf, total = bytearray(), 0
    try:
        while True:
            chunk = stream.read1(65536) if hasattr(stream, 'read1') else stream.read(65536)
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode('utf-8', 'replace')
            total += len(chunk)
            if keep_tail:
                buf += chunk
                if len(buf) > cap:
                    del buf[:len(buf) - cap]
            elif len(buf) < cap:
                buf += chunk[:cap - len(buf)]
    except (OSError, ValueError):
        pass
    out.append((bytes(buf), total))


def _run_capped(proc, timeout, control=None,
                stdout_cap=MAX_CAPTURED_STDOUT, stderr_cap=MAX_CAPTURED_STDERR):
    """communicate() with bounded capture; returns ((stdout,total),(stderr,total)).

    Raises subprocess.TimeoutExpired (child killed) or Cancelled via control.
    """
    captured = [[], []]
    threads = [threading.Thread(target=_drain, args=(stream, cap, tail, captured[i]),
                                 daemon=True)
               for i, (stream, cap, tail) in enumerate(
                   ((proc.stdout, stdout_cap, False), (proc.stderr, stderr_cap, True)))
               if stream is not None]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + timeout if timeout else None
    try:
        while proc.poll() is None:
            if control:
                control.checkpoint()
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(proc.args, timeout)
            time.sleep(.02)
        proc.wait()
    except BaseException:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        raise
    finally:
        for thread in threads:
            thread.join(timeout=5)
    return (captured[0][0] if captured[0] else (b'', 0),
            captured[1][0] if captured[1] else (b'', 0))


def iter_scan_files(paths, should_stop=lambda: False, on_limit=None,
                    max_files=MAX_SCAN_FILES, max_visited=MAX_SCAN_VISITED):
    """Yield resolved media files to probe, bounded in count and traversal.

    Files chosen explicitly are always yielded; files found by expanding a
    folder are limited to known media extensions so adding a huge tree does
    not probe (and log an error for) every file in it.
    """
    seen, yielded, visited = set(), 0, 0
    for raw in paths:
        root = Path(raw)
        try:
            is_dir = root.is_dir()
        except OSError:
            continue
        iterator = iter(root.rglob('*') if is_dir else [root])
        while True:
            if should_stop():
                return
            try:
                item = next(iterator)
            except StopIteration:
                break
            except OSError:
                continue
            visited += 1
            if visited > max_visited:
                if on_limit:
                    on_limit()
                return
            try:
                if not item.is_file():
                    continue
                if is_dir and item.suffix.lower() not in MEDIA_EXTENSIONS:
                    continue
                resolved = str(item.resolve())
            except OSError:
                continue
            if resolved.casefold() in seen:
                continue
            if yielded >= max_files:
                if on_limit:
                    on_limit()
                return
            seen.add(resolved.casefold())
            yielded += 1
            yield resolved


@dataclass
class Settings:
    output_dir: str = ''
    same_folder: bool = False
    ffmpeg: str = ''
    ffprobe: str = ''
    extract_audio: bool = False
    video_format: str = 'mp4'
    codec: str = 'H.264'
    device: str = '自動'
    decode_mode: str = '自動'
    parallel_jobs: int = 1
    size_preset: str = '元のサイズ'
    width: int = 0
    height: int = 0
    keep_aspect: bool = True
    rate_mode: str = '品質'
    target_size_gb: float = 1.0
    quality: int = 23
    video_kbps: int = 5000
    video_keep_bitrate: bool = False
    fps: float = 0
    mute: bool = False
    subtitle_mode: str = '削除'
    burned_subtitle_mode: str = 'なし'
    subtitle_x: int = 5
    subtitle_y: int = 82
    subtitle_w: int = 90
    subtitle_h: int = 15
    video_audio: str = 'aac'
    video_audio_kbps: int = 192
    video_audio_keep_bitrate: bool = False
    audio_kbps: int = 192
    audio_keep_bitrate: bool = False
    audio_format: str = 'mp3'
    sample_rate: int = 0
    channels: int = 0
    image_format: str = 'png'
    image_width: int = 0
    image_height: int = 0
    image_aspect: bool = True
    image_quality: int = 90
    background: str = '#ffffff'

    @classmethod
    def from_dict(cls, data):
        """Build Settings from untrusted data (e.g. settings.json).

        Unknown keys are ignored. Values with the wrong type, out of the
        range the GUI allows, or not one of the known choices fall back to
        the field default instead of reaching ffmpeg argument/filter
        strings (width/height are embedded in a scale filter).
        """
        if not isinstance(data, dict):
            return cls()
        defaults = cls()
        values = {}
        bool_fields = {k for k, v in vars(defaults).items() if isinstance(v, bool)}
        int_ranges = {
            'parallel_jobs': (1, 8), 'width': (0, 16384), 'height': (0, 16384),
            'quality': (0, 51), 'video_kbps': (1, 500000),
            'video_audio_kbps': (16, 512), 'audio_kbps': (16, 512),
            'image_width': (0, 32768), 'image_height': (0, 32768),
            'image_quality': (1, 100), 'channels': (0, 2),
            'subtitle_x': (0, 99), 'subtitle_y': (0, 99),
            'subtitle_w': (1, 100), 'subtitle_h': (1, 100),
        }
        float_ranges = {'target_size_gb': (0.01, 999.99), 'fps': (0.0, 240.0)}
        choices = {
            'video_format': set(VIDEO_FORMATS), 'codec': set(VIDEO_CODECS),
            'device': {'自動', 'CPU', 'NVIDIA', 'Intel', 'AMD'},
            'decode_mode': {'自動', 'CPU', 'GPU'},
            'size_preset': {'元のサイズ', '2160p', '1440p', '1080p', '720p', '480p', 'カスタム'},
            'rate_mode': {'品質', 'ビットレート', '指定サイズ（GB）'},
            'video_audio': {'aac', 'libopus', 'flac', 'pcm_s16le', 'copy'},
            'audio_format': set(AUDIO_FORMATS), 'image_format': set(IMAGE_FORMATS),
            'subtitle_mode': {'削除', '保持'},
            'burned_subtitle_mode': {'なし', '補間して消す', '黒帯で隠す'},
            'sample_rate': {0, 8000, 12000, 16000, 22050, 24000, 32000, 44100, 48000, 96000},
        }
        for key, value in data.items():
            if key not in cls.__dataclass_fields__:
                continue
            if key in bool_fields:
                if isinstance(value, bool):
                    values[key] = value
            elif key in int_ranges:
                lo, hi = int_ranges[key]
                if isinstance(value, int) and not isinstance(value, bool) and lo <= value <= hi:
                    values[key] = value
            elif key in float_ranges:
                lo, hi = float_ranges[key]
                if isinstance(value, (int, float)) and not isinstance(value, bool) and lo <= value <= hi:
                    values[key] = float(value)
            elif key in choices:
                if value in choices[key]:
                    values[key] = value
            elif key == 'background':
                if isinstance(value, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', value):
                    values[key] = value
            elif key in ('ffmpeg', 'ffprobe'):
                # A planted settings.json must not point the auto-run
                # capability check at an arbitrary/UNC executable.
                if isinstance(value, str) and (not value or valid_tool_override(key, value)):
                    values[key] = value
            elif key == 'output_dir':
                if isinstance(value, str) and '\x00' not in value and not is_unc_path(value):
                    values[key] = value
        return cls(**values)


@dataclass
class Job:
    path: str
    kind: str = '調査中'
    duration: float = 0
    width: int = 0
    height: int = 0
    has_audio: bool = False
    video_bps: int = 0
    audio_bps: int = 0
    start: float = 0
    end: float = 0  # zero: full duration
    status: str = '待機'
    progress: int = 0
    output: str = ''
    error: str = ''
    video_codec: str = ''
    pix_fmt: str = 'yuv420p'
    bit_depth: int = 8
    sar: str = '1:1'
    rotation: int = 0
    hdr: bool = False
    color: dict = field(default_factory=dict)
    audio_codecs: list = field(default_factory=list)
    subtitle_codecs: list = field(default_factory=list)
    detail: str = ''
    uid: str = field(default_factory=lambda: uuid.uuid4().hex)


class Cancelled(Exception):
    pass


class Control:
    """Only this task's child process is suspended/terminated. No arbitrary PID."""
    def __init__(self):
        self.lock = threading.RLock()
        self.proc = None
        self.process_paused = False
        self.cancel_current = threading.Event()
        self.cancel_all = threading.Event()
        self.queue_paused = threading.Event()
        self.can_suspend = False

    def set_process(self, proc, can_suspend=False):
        with self.lock:
            self.proc = proc
            self.can_suspend = can_suspend
            self.process_paused = False
            if proc and (self.cancel_current.is_set() or self.cancel_all.is_set()):
                proc.terminate()

    def checkpoint(self):
        if self.cancel_current.is_set() or self.cancel_all.is_set():
            raise Cancelled()

    def suspend(self):
        with self.lock:
            if not self.can_suspend or not self.proc or self.proc.poll() is not None:
                raise ValueError('現在の処理は一時停止できません。キュー停止を使用してください。')
            if not self.process_paused:
                psutil.Process(self.proc.pid).suspend() if os.name == 'nt' else os.kill(self.proc.pid, signal.SIGSTOP)
                self.process_paused = True

    def resume(self):
        with self.lock:
            if self.process_paused and self.proc:
                try:
                    psutil.Process(self.proc.pid).resume() if os.name == 'nt' else os.kill(self.proc.pid, signal.SIGCONT)
                except (psutil.NoSuchProcess, ProcessLookupError):
                    pass
            self.process_paused = False

    def cancel(self, all_jobs=False):
        if all_jobs:
            self.cancel_all.set()
        self.cancel_current.set()
        with self.lock:
            self.resume()
            if self.proc and self.proc.poll() is None:
                try:
                    self.proc.kill()
                except ProcessLookupError:
                    pass

    def wait_queue(self):
        while self.queue_paused.is_set() and not self.cancel_all.is_set():
            time.sleep(.1)
        if self.cancel_all.is_set():
            raise Cancelled()


def stream_bitrate(stream):
    """Use the selected stream's bitrate, never the combined container bitrate."""
    candidates = [stream.get('bit_rate')]
    candidates += [v for k, v in stream.get('tags', {}).items() if k.upper().split('-')[0] == 'BPS']
    for value in candidates:
        try:
            rate = int(value)
            if rate > 0:
                return rate
        except (TypeError, ValueError, OverflowError):
            pass
    return 0


def target_size_bytes(settings):
    """Return the requested output-size cap in bytes (1 GUI GB = 1024**3 bytes)."""
    try:
        size_gb = float(settings.target_size_gb)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError('出力サイズ上限は0より大きい数値で指定してください。') from exc
    if not (size_gb > 0) or not (size_gb < float('inf')):
        raise ValueError('出力サイズ上限は0より大きい数値で指定してください。')
    return int(size_gb * (1024 ** 3))


def target_video_kbps(settings, job):
    """Estimate a video bitrate for a size target, leaving safety headroom.

    Audio must be muted or encoded with a bitrate-controlled lossy codec, because
    copied and lossless audio cannot be reliably budgeted in advance.
    """
    length = trim_length(job)
    if length <= 0:
        raise ValueError('指定サイズで変換するには、動画の長さを取得できる必要があります。')
    if settings.mute or not job.has_audio:
        audio_bps = 0
    else:
        if settings.video_audio in ('copy', 'flac', 'pcm_s16le'):
            raise ValueError('指定サイズモードでは音声コピー・FLAC・PCMを使えません。AAC/Opusなどの圧縮音声を選ぶか、「音声を削除」を有効にしてください。')
        per_track = int(bitrate_value(job, '音声', settings.video_audio_kbps,
                                      settings.video_audio_keep_bitrate, settings.video_audio))
        audio_tracks = max(1, len(job.audio_codecs))
        audio_bps = per_track * audio_tracks

    # Keep 12% headroom for mux/container overhead and bitrate variance. The
    # final file is measured and retried if any encoder still exceeds the cap.
    target_bps = target_size_bytes(settings) * 8.0 / length * 0.88
    video_bps = int((target_bps - audio_bps) // 1000) * 1000
    if video_bps < 64_000:
        raise ValueError('指定サイズが小さすぎるか、音声の容量が大きすぎます。上限を増やすか、音声ビットレートを下げてください。')
    return video_bps // 1000


def bitrate_value(job, media, manual_kbps, keep, codec=''):
    if not keep:
        return str(manual_kbps * 1000)
    rate = job.video_bps if media == '動画' else job.audio_bps
    if not rate:
        raise ValueError(f'元の{media}ビットレートを取得できません。「元のビットレートを使う」をOFFにして値を指定してください。')
    if codec == 'libmp3lame' and not 8000 <= rate <= 320000:
        raise ValueError('元の音声ビットレートはMP3の対応範囲（8〜320kbps）外です。元の値の使用をOFFにして指定してください。')
    if codec == 'libopus' and not 500 <= rate <= 512000:
        raise ValueError('元の音声ビットレートはOpusの対応範囲外です。元の値の使用をOFFにして指定してください。')
    return str(rate)


def probe_job(path, ffprobe, control=None):
    resolved = Path(path).resolve()
    job = Job(str(resolved))
    try:
        with Image.open(resolved) as im:
            job.kind = '画像'
            job.width, job.height = im.size
            try:
                if im.getexif().get(274) in (5, 6, 7, 8):  # EXIF orientation swaps axes
                    job.width, job.height = job.height, job.width
            except Exception:
                pass
            return job
    except (OSError, ValueError):
        pass
    if not ffprobe:
        raise ValueError('ffprobeが未設定のため動画・音声情報を取得できません。ツール設定を確認してください。')
    # -protocol_whitelist file: an HLS/concat playlist input must not make
    # ffprobe fetch http(s) segments or other protocol references.
    args = [ffprobe, '-v', 'error', '-protocol_whitelist', 'file',
            '-show_format', '-show_streams', '-of', 'json', str(resolved)]
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **subprocess_options())
    if control:
        control.set_process(proc)
    try:
        (stdout, stdout_total), (stderr, _stderr_total) = _run_capped(
            proc, 20, control, stdout_cap=MAX_PROBE_STDOUT)
        if control:
            control.checkpoint()
        if proc.returncode:
            raise ValueError('メディア情報を取得できません: ' + _tail_text(stderr))
        if stdout_total > len(stdout):
            raise ValueError('メディア情報が大きすぎます。')
        data = json.loads(stdout)
        streams = data.get('streams', [])
        videos = [s for s in streams if s.get('codec_type') == 'video' and not s.get('disposition', {}).get('attached_pic')]
        audio = [s for s in streams if s.get('codec_type') == 'audio']
        if not videos and not audio:
            raise ValueError('対応する動画・音声ストリームがありません。')
        job.kind = '動画' if videos else '音声'
        job.has_audio = bool(audio)
        job.audio_codecs = [a.get('codec_name', '') for a in audio]
        job.subtitle_codecs = [x.get('codec_name', '') for x in streams
                               if x.get('codec_type') == 'subtitle']
        job.video_bps = stream_bitrate(videos[0]) if videos else 0
        job.audio_bps = stream_bitrate(audio[0]) if audio else 0
        job.duration = float(data.get('format', {}).get('duration') or max([float(s.get('duration') or 0) for s in streams], default=0))
        if videos:
            stream = videos[0]
            job.video_codec = stream.get('codec_name', '')
            job.pix_fmt = stream.get('pix_fmt', '')
            job.bit_depth = input_depth(stream)
            job.sar = stream.get('sample_aspect_ratio', '1:1')
            job.color = {k: stream[k] for k in ('color_primaries', 'color_transfer', 'color_space', 'color_range') if stream.get(k) not in (None, 'unknown', 'unspecified')}
            job.hdr = stream.get('color_transfer') in ('smpte2084', 'arib-std-b67') or any(any(tag in x.get('side_data_type', '').lower() for tag in ('mastering display', 'content light', 'dovi', 'hdr')) for x in stream.get('side_data_list', []))
            job.width, job.height = int(videos[0].get('width', 0)), int(videos[0].get('height', 0))
            try:
                sar = Fraction(videos[0].get('sample_aspect_ratio', '1:1').replace(':', '/'))
                if sar > 0:
                    job.width = round(job.width * float(sar))
            except (ValueError, ZeroDivisionError):
                pass
            rotation = videos[0].get('tags', {}).get('rotate', 0)
            for side in videos[0].get('side_data_list', []):
                rotation = side.get('rotation', rotation)
            job.rotation = int(float(rotation)) % 360
            if job.rotation % 180:
                job.width, job.height = job.height, job.width
        return job
    except subprocess.TimeoutExpired:
        raise ValueError('情報取得が20秒でタイムアウトしました。')
    finally:
        if control:
            control.set_process(None)


def quality_args(encoder, value):
    if encoder.endswith('_nvenc'):
        return ['-rc', 'vbr', '-cq', str(value), '-b:v', '0']
    if encoder.endswith('_qsv'):
        return ['-global_quality', str(value)]
    if encoder.endswith('_amf'):
        return ['-usage', 'transcoding', '-rc', 'cqp', '-qp_i', str(value), '-qp_p', str(value)]
    if encoder == 'libvpx-vp9':
        return ['-crf', str(value), '-b:v', '0', '-deadline', 'good', '-cpu-used', '4']
    if encoder == 'libsvtav1':
        return ['-crf', str(value), '-preset', '10', '-threads', '2', '-svtav1-params', 'lp=2']
    return ['-crf', str(value), '-preset', 'medium', '-threads', '2']


def encoder_candidates():
    result = {enc: (codec, device) for codec, devices in VIDEO_CODECS.items() for device, enc in devices.items()}
    result['libaom-av1'] = ('AV1', 'CPU')
    return result


def checked_process(args, timeout, control):
    """Bounded, cancellable child; always reap it before returning."""
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **subprocess_options())
    control.set_process(proc)
    try:
        (stdout, _), (stderr, _) = _run_capped(proc, timeout, control)
        control.checkpoint()
        return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)
    finally:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        control.set_process(None)


def gpu_failure_reason(encoder, detail):
    detail = _tail_text(detail.strip()) or 'FFmpegが理由を出力しませんでした。'
    if encoder.endswith('_amf'):
        lower = detail.lower()
        if 'amfrt' in lower or 'amf runtime' in lower:
            hint = 'AMDのAMFランタイムを読み込めません。AMD公式のAdrenalinドライバーを確認してください。'
        elif 'no device' in lower or 'no capable' in lower or 'device not found' in lower:
            hint = 'AMDのエンコード用GPUを利用できません。ドライバーの状態とGPUの認識を確認してください。'
        elif 'not supported' in lower or 'not_supported' in lower or 'unsupported' in lower:
            hint = 'AMD AMFが試験設定を受け付けません。GPU・ドライバー・FFmpegの対応を確認してください。'
        else:
            hint = 'AMD AMFの実行試験に失敗しました。下の詳細でドライバー・FFmpeg・設定の問題を確認してください。'
        return hint + '\n' + detail
    return 'GPUの実行試験に失敗しました。\n' + detail


def check_capabilities(ffmpeg, callback=lambda *a: None, stop=None, control=None):
    control = control or Control()
    available, reasons = {}, {}
    proc = checked_process([ffmpeg, '-hide_banner', '-encoders'], 15, control)
    if proc.returncode:
        raise ValueError('FFmpegのエンコーダー一覧を取得できません。')
    listed = set(re.findall(r'^\s*[VAS][A-Z.]{5}\s+(\S+)', proc.stdout.decode('utf-8', 'replace'), re.M))
    for encoder, pair in encoder_candidates().items():
        if stop and stop.is_set():
            break
        if encoder not in listed:
            reasons[encoder] = 'このFFmpegに含まれていません'
            continue
        gpu = pair[1] != 'CPU'
        size, fps, frames = ('1280x720', '30', '8') if gpu else ('128x128', '10', '2')
        timeout = 15 if gpu else 8
        callback(f'{encoder}を試験中…（{size} / {frames}フレーム）')
        q = quality_args(encoder, 28) if encoder != 'libaom-av1' else ['-crf', '28', '-b:v', '0', '-cpu-used', '8', '-threads', '2']
        args = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i',
                f'color=size={size}:rate={fps}', '-frames:v', frames, '-an', '-c:v', encoder,
                '-pix_fmt', 'nv12' if encoder.endswith('_amf') else 'yuv420p', *q, '-f', 'null', '-']
        try:
            trial = checked_process(args, timeout, control)
            if trial.returncode:
                detail = _tail_text(trial.stderr)
                reasons[encoder] = gpu_failure_reason(encoder, detail) if gpu else detail or '試験エンコードに失敗'
            else:
                available[encoder] = pair
        except subprocess.TimeoutExpired:
            reasons[encoder] = f'試験が{timeout}秒でタイムアウト。GPUドライバーと利用状況を確認してください。'
    # audio encoders: list presence; actual errors are reported per job
    audio = {enc for enc in AUDIO_FORMATS.values() if enc in listed}
    extra = inspect_acceleration(ffmpeg, control, checked_process, callback)
    for encoder in available:
        try:
            info = checked_process([ffmpeg, '-hide_banner', '-h', 'encoder=' + encoder], 8, control)
            text = (info.stdout + info.stderr).decode('utf-8', 'replace')
            match = re.search(r'Supported pixel formats:\s*([^\r\n]+)', text)
            extra['pixel_formats'][encoder] = match[1].split() if match else []
        except subprocess.TimeoutExpired:
            extra['pixel_formats'][encoder] = []
    return {'video': available, 'audio': sorted(audio), 'reasons': reasons, **extra}


def select_encoder(settings, caps, cpu_only=False):
    requested = 'CPU' if cpu_only else settings.device
    matches = [(enc, pair[1]) for enc, pair in caps['video'].items() if pair[0] == settings.codec]
    priority = ['NVIDIA', 'Intel', 'AMD', 'CPU'] if requested == '自動' else [requested]
    for device in priority:
        for enc, d in matches:
            if d == device:
                return enc, d
    raise ValueError(f'{settings.codec} / {requested}に利用可能なエンコーダーがありません。機能確認を実行してください。')


def trim_length(job):
    if job.start < 0 or job.end < 0 or (job.end and job.end <= job.start):
        raise ValueError('トリミング開始・終了位置が不正です。')
    if job.duration and (job.start >= job.duration or job.end > job.duration + .05):
        raise ValueError('トリミング範囲が素材の長さを超えています。')
    if not job.duration and (job.start or job.end):
        if not job.end:
            raise ValueError('長さ不明の素材は終了位置も指定してください。')
    return (job.end or job.duration) - job.start


def scale_filter(settings, job):
    # Normalize non-square pixels before fitting; merely setsar=1 would stretch them.
    normalize = "scale=w='max(2,trunc(iw*if(gt(sar,0),sar,1)/2)*2)':h='max(2,trunc(ih/2)*2)',setsar=1,"
    w, h = settings.width, settings.height
    if not w and not h and job.sar in ('1:1', '0:1', 'N/A', '') and job.width % 2 == 0 and job.height % 2 == 0:
        return ''
    if settings.size_preset != 'カスタム' and job.height > job.width and w > h:
        w, h = h, w
    if not w and not h:
        return normalize.rstrip(',')
    if not w:
        return normalize + f'scale=-2:{h},setsar=1'
    if not h:
        return normalize + f'scale={w}:-2,setsar=1'
    if settings.keep_aspect:
        return normalize + f'scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1'
    return normalize + f'scale={w}:{h},setsar=1'


def burned_subtitle_filter(settings, job):
    """焼き付き字幕を消すフィルタ。範囲は画面に対する%で指定する。"""
    mode = settings.burned_subtitle_mode
    if mode == 'なし':
        return ''
    x, y = settings.subtitle_x, settings.subtitle_y
    w, h = settings.subtitle_w, settings.subtitle_h
    if x + w > 100 or y + h > 100:
        raise ValueError('焼き付き字幕の範囲が画面からはみ出しています。位置＋サイズが100%以内になるよう調整してください。')
    if mode == '黒帯で隠す':
        return (f'drawbox=x=iw*{x}/100:y=ih*{y}/100:w=iw*{w}/100:h=ih*{h}/100'
                ':color=black:t=fill')
    if mode == '補間して消す':
        if not job.width or not job.height:
            raise ValueError('焼き付き字幕の補間には動画サイズの取得が必要です。')
        # delogoは枠の外側ピクセルで補間するため、画面端に触れないよう内側へ寄せる
        px = min(max(1, round(job.width * x / 100)), job.width - 2)
        py = min(max(1, round(job.height * y / 100)), job.height - 2)
        pw = min(max(1, round(job.width * w / 100)), job.width - px - 1)
        ph = min(max(1, round(job.height * h / 100)), job.height - py - 1)
        return f'delogo=x={px}:y={py}:w={pw}:h={ph}'
    raise ValueError('焼き付き字幕の消し方が不正です。')


def video_filter(settings, job):
    return ','.join(x for x in (burned_subtitle_filter(settings, job),
                                scale_filter(settings, job)) if x)


# 字幕トラック保持時に使える出力コーデック(形式別)
SUBTITLE_CODECS = {'mkv': 'copy', 'mp4': 'mov_text', 'mov': 'mov_text', 'webm': 'webvtt'}
TEXT_SUBTITLE_CODECS = {'subrip', 'srt', 'ass', 'ssa', 'mov_text', 'webvtt', 'text'}


def build_command(settings, job, temp, encoder='', pipeline=None):
    ffmpeg = discover_tool('ffmpeg', settings.ffmpeg)
    length = trim_length(job)
    is_audio = job.kind == '音声' or settings.extract_audio
    pipeline = pipeline or Pipeline(filters=video_filter(settings, job))
    args = [ffmpeg, '-hide_banner', '-loglevel', 'info', '-nostdin', '-n']
    if not is_audio:
        args += list(pipeline.input_args)
    # Only the local file the user picked may be opened: playlist/concat
    # inputs must not pull http(s) or other protocol references. (No filter
    # here reads external files; subtitles are embedded streams only.)
    args += ['-protocol_whitelist', 'file', '-i', str(Path(job.path).resolve())]
    if job.start:
        args += ['-ss', str(job.start)]  # output seeking: decode for accurate cuts
    if job.end:
        args += ['-t', str(length)]
    if is_audio:
        if not job.has_audio:
            raise ValueError('この素材には音声がありません。')
        codec = AUDIO_FORMATS[settings.audio_format]
        args += ['-map', '0:a:0', '-vn', '-c:a', codec]
        if codec not in ('flac', 'pcm_s16le'):
            args += ['-b:a', bitrate_value(job, '音声', settings.audio_kbps, settings.audio_keep_bitrate, codec)]
        if settings.sample_rate:
            args += ['-ar', str(settings.sample_rate)]
        if settings.channels:
            args += ['-ac', str(settings.channels)]
    else:
        if settings.codec not in VIDEO_FORMATS.get(settings.video_format, []):
            raise ValueError('動画形式とコーデックの組み合わせが不正です。')
        if not encoder:
            raise ValueError('動画エンコーダーが未選択です。')
        validate_video(settings, job, encoder, getattr(pipeline, 'caps', None))
        args += ['-map', '0:V:0', '-c:v', encoder]
        if not pipeline.hardware_frames:
            fmt = ('p010le' if encoder.endswith(('_amf', '_nvenc', '_qsv')) else 'yuv420p10le') if job.bit_depth == 10 else ('nv12' if encoder.endswith('_amf') else 'yuv420p')
            args += ['-pix_fmt', fmt]
        if job.bit_depth == 10 and settings.codec == 'H.265':
            args += ['-profile:v', 'main10']
        if pipeline.filters:
            args += ['-vf', pipeline.filters]
        for key, value in job.color.items():
            args += ['-' + key.replace('color_space', 'colorspace').replace('color_transfer', 'color_trc'), value]
        if settings.rate_mode == 'ビットレート':
            args += ['-b:v', bitrate_value(job, '動画', settings.video_kbps, settings.video_keep_bitrate)]
        elif settings.rate_mode == '指定サイズ（GB）':
            args += ['-b:v', str(target_video_kbps(settings, job) * 1000)]
        elif encoder == 'libaom-av1':
            args += ['-crf', str(settings.quality), '-b:v', '0', '-cpu-used', '8', '-threads', '2']
        else:
            args += quality_args(encoder, settings.quality)
        if settings.fps:
            args += ['-r', str(settings.fps)]
        if settings.mute or not job.has_audio:
            args += ['-an']
        else:
            if settings.video_audio == 'copy' and not audio_copy_allowed(settings.video_format, job.audio_codecs):
                raise ValueError('音声コピーはこの出力形式/音声コーデックに対応していません。AACなどへの変換を選んでください。')
            if settings.video_audio != 'copy' and settings.video_audio not in VIDEO_AUDIO[settings.video_format]:
                raise ValueError('動画形式と音声コーデックの組み合わせが不正です。')
            args += ['-map', '0:a?', '-c:a', settings.video_audio]
            if settings.video_audio not in ('copy', 'flac', 'pcm_s16le'):
                args += ['-b:a', bitrate_value(job, '音声', settings.video_audio_kbps,
                                              settings.video_audio_keep_bitrate, settings.video_audio)]
        if settings.subtitle_mode == '保持':
            codec_s = SUBTITLE_CODECS.get(settings.video_format)
            if codec_s is None:
                raise ValueError('この出力形式では字幕トラックを保持できません。MKV/MP4/MOV/WebMを選んでください。')
            if codec_s != 'copy' and job.subtitle_codecs and not all(
                    c in TEXT_SUBTITLE_CODECS for c in job.subtitle_codecs):
                raise ValueError('画像字幕(PGS等)はこの出力形式へ変換できません。MKV出力で保持するか、字幕削除を選んでください。')
            args += ['-map', '0:s?', '-c:s', codec_s]
        else:
            args += ['-sn']
        if settings.codec == 'H.265' and settings.video_format in ('mp4', 'mov'):
            args += ['-tag:v', 'hvc1']
        if settings.video_format in ('mp4', 'mov'):
            args += ['-movflags', '+faststart']
    return args + ['-progress', 'pipe:1', '-nostats', str(Path(temp).resolve())]


def unique_output(job, settings):
    ext = settings.image_format if job.kind == '画像' else settings.audio_format if job.kind == '音声' or settings.extract_audio else settings.video_format
    if settings.output_dir and is_unc_path(settings.output_dir):
        raise ValueError('出力先にUNCパスは指定できません。ローカルフォルダーを選んでください。')
    source = Path(job.path).resolve()
    if settings.same_folder:
        folder = source.parent
    elif settings.output_dir:
        folder = Path(settings.output_dir).expanduser()
    else:
        folder = source.parent / 'converted'
    folder = folder.resolve()  # never hand a relative path to a subprocess
    folder.mkdir(parents=True, exist_ok=True)
    return folder / (source.stem + '_converted.' + ext)


def publish_file(temp, base):
    """Atomic, no-clobber publication on NTFS and normal local file systems."""
    for n in range(100000):
        target = base if not n else base.with_name(f'{base.stem}_{n}{base.suffix}')
        try:
            os.link(temp, target)
            temp.unlink()
            return target
        except FileExistsError:
            continue
        except OSError as exc:
            # Windows rename is also atomic and refuses an existing destination.
            if os.name == 'nt':
                try:
                    os.rename(temp, target)
                    return target
                except FileExistsError:
                    continue
            raise ValueError('出力先が安全な完成ファイル作成に対応していません。NTFSなどのローカルフォルダーを選んでください。') from exc
    raise ValueError('出力名を確保できません。')


def convert_image(job, settings, temp, control):
    control.checkpoint()
    fmt = settings.image_format
    if settings.image_width < 0 or settings.image_height < 0:
        raise ValueError('画像の出力サイズが不正です。')
    frames, durations = [], []
    with Image.open(Path(job.path).resolve()) as source:
        count = getattr(source, 'n_frames', 1)
        animated = bool(getattr(source, 'is_animated', False)) and source.format != 'TIFF'
        if count > 1 and fmt not in ('png', 'webp', 'tiff'):
            raise ValueError('アニメーション・複数ページ画像はPNG / WebP / TIFFのみ対応します。最初のフレームだけを保存しません。')
        if count > 1 and not animated and fmt != 'tiff':
            raise ValueError('複数ページ画像の出力はTIFFのみ対応します。')
        if count > MAX_IMAGE_FRAMES:
            raise ValueError('画像の総画素数またはフレーム数が上限を超えています（1億画素 / 500フレーム）。')
        loop = source.info.get('loop', 1)
        poster = bool(source.info.get('default_image', False))
        # Actual per-frame sizes are accumulated as frames are reached: a
        # small first frame must not vouch for huge later frames, and the
        # requested output size (up to 32768x32768 in the GUI) is capped by
        # the same total-pixel budget before any resize allocates it.
        input_pixels = output_pixels = 0
        for index in range(count):
            control.checkpoint()
            source.seek(index)
            if poster and index == 0 and fmt == 'webp':
                continue  # APNG poster is not part of the timed animation.
            input_pixels += source.width * source.height
            if input_pixels > MAX_IMAGE_PIXELS:
                raise ValueError('画像の総画素数またはフレーム数が上限を超えています（1億画素 / 500フレーム）。')
            try:
                orientation = source.getexif().get(274)
            except Exception:
                orientation = None
            src_w, src_h = ((source.height, source.width) if orientation in (5, 6, 7, 8)
                            else (source.width, source.height))
            w, h = settings.image_width, settings.image_height
            if w or h:
                if settings.image_aspect:
                    factor = min(w / src_w if w else float('inf'), h / src_h if h else float('inf'))
                    size = (max(1, round(src_w * factor)), max(1, round(src_h * factor)))
                else:
                    size = (w or src_w, h or src_h)
            else:
                size = (src_w, src_h)
            output_pixels += size[0] * size[1]
            if output_pixels > MAX_IMAGE_PIXELS:
                raise ValueError('出力画像の総画素数が上限（1億画素）を超えています。出力サイズを小さくしてください。')
            im = ImageOps.exif_transpose(source)
            if im.mode in ('P', 'PA'):
                im = im.convert('RGBA')  # palette resize would corrupt colours
            if size != im.size:
                im = im.resize(size, Image.Resampling.LANCZOS)
            if im.mode != 'RGBA':
                im = im.convert('RGBA')
            if fmt in ('jpg', 'bmp'):
                bg = Image.new('RGB', im.size, ImageColor.getrgb(settings.background))
                bg.paste(im, mask=im.getchannel('A'))
                im = bg
            frames.append(im)
            durations.append(source.info.get('duration', 100))
    if not frames:
        raise ValueError('画像フレームを取得できませんでした。')
    control.checkpoint()
    options = {'quality': settings.image_quality} if fmt in ('jpg', 'webp') else {}
    if fmt == 'tiff':
        options['compression'] = 'tiff_deflate'
    if len(frames) > 1:
        options.update(save_all=True, append_images=frames[1:])
        if fmt in ('png', 'webp'):
            options.update(duration=durations[1:] if poster and fmt == 'png' else durations, loop=loop)
        if fmt == 'png':
            options.update(default_image=poster, disposal=0, blend=0)
    frames[0].save(temp, **options)
    control.checkpoint()


def run_ffmpeg(args, length, control, callback, log, cpu):
    log('実行: ' + subprocess.list2cmdline(args))
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding='utf-8', errors='replace', **subprocess_options())
    control.set_process(proc, can_suspend=cpu)
    # Drain stderr in a thread keeping only a bounded tail: a spammy input
    # must not fill a temp file / the log without limit.
    captured = []
    drain = threading.Thread(target=_drain, args=(proc.stderr, MAX_FFMPEG_LOG, True, captured),
                             daemon=True)
    drain.start()
    data = {}
    try:
        for line in iter(lambda: proc.stdout.readline(65536), ''):
            control.checkpoint()
            key, _, value = line.strip().partition('=')
            data[key] = value
            if key == 'progress':
                try:
                    seconds = int(data.get('out_time_us', 0)) / 1_000_000
                    speed = float(data.get('speed', '0').rstrip('x'))
                except ValueError:
                    seconds, speed = 0, 0
                percent = min(99, max(0, int(100 * seconds / length))) if length > 0 else 0
                remaining = max(0, (length - seconds) / speed) if length > 0 and speed > 0 else None
                callback(percent, f'{speed:.2f}倍速 / 残り約{remaining:.0f}秒' if remaining is not None else '処理中（残り時間不明）')
        code = proc.wait()
        drain.join(timeout=5)
        runtime_log, log_total = captured[0] if captured else (b'', 0)
        runtime_log = runtime_log.decode('utf-8', 'replace')
        if log_total > MAX_FFMPEG_LOG:
            runtime_log = f'…(FFmpegログの先頭{log_total - MAX_FFMPEG_LOG}バイトを省略)…\n' + runtime_log
        log('[実変換 FFmpeg実行ログ]\n' + runtime_log)
        control.checkpoint()
        if code:
            raise RuntimeError(_tail_text(runtime_log) or f'FFmpeg終了コード: {code}')
    finally:
        if proc.poll() is None:
            control.resume()
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        drain.join(timeout=5)
        proc.stdout.close()
        control.set_process(None)


def prepare_pipeline(settings, job, temp, encoder, caps, control, log):
    validate_video(settings, job, encoder, caps)
    choices = candidates(settings, job, encoder, caps, video_filter(settings, job))
    for route in choices:
        route.caps = caps
        if route.name == 'CPU':
            log('[経路選択] ' + route.note + ' 圧縮: ' + encoder)
            return route
        trial = build_command(settings, job, temp, encoder, route)
        # Probe only video, using this input and these exact video settings.
        cut = trial.index('-progress')
        trial = trial[:cut]
        if '-map' in trial and '0:a?' in trial:
            audio_index = trial.index('0:a?') - 1
            end = trial.index('-tag:v') if '-tag:v' in trial else trial.index('-movflags') if '-movflags' in trial else len(trial)
            trial[audio_index:end] = []
        while '0:s?' in trial:
            i = trial.index('0:s?') - 1
            del trial[i:i + 4]  # -map 0:s? -c:s <codec>
        trial += ['-an', '-sn', '-frames:v', '8', '-f', 'null', '-']
        log('[入力別GPU経路試験] ' + subprocess.list2cmdline(trial))
        try:
            result = checked_process(trial, 30, control)
            detail = result.stderr.decode('utf-8', 'replace')
            log('[入力別GPU経路試験ログ] ' + route.name + '\n' + detail)
            if result.returncode == 0:
                log('[経路選択] ' + route.name + ' の短時間試験成功。実変換の成否とは別です。')
                return route
        except subprocess.TimeoutExpired:
            log('[入力別GPU経路試験] タイムアウト: ' + route.name)
    raise RuntimeError('この入力のGPU経路試験に失敗しました。デコード方式を変更するか、CPUでの再試行を選んでください。')


def convert_job(job, settings, caps, control, progress=lambda *a: None,
                log=lambda *a: None, encoder_changed=lambda *a: None, retry_cpu=lambda *a: False):
    control.checkpoint()
    base = unique_output(job, settings)
    temp = base.with_name(f'.{base.stem}.{uuid.uuid4().hex}.part{base.suffix}')
    try:
        if job.kind == '画像':
            encoder_changed('Pillow', False)
            convert_image(job, settings, temp, control)
        else:
            encoder, device = ('', 'CPU')
            if job.kind == '動画' and not settings.extract_audio:
                encoder, device = select_encoder(settings, caps)
            else:
                if AUDIO_FORMATS[settings.audio_format] not in caps['audio']:
                    raise ValueError('指定した音声エンコーダーがこのFFmpegにありません。')
            if job.kind == '動画' and not settings.extract_audio and not settings.mute and job.has_audio and settings.video_audio != 'copy' and settings.video_audio not in caps['audio']:
                raise ValueError('指定した動画用音声エンコーダーがこのFFmpegにありません。')
            if job.kind == '動画' and not settings.extract_audio and settings.rate_mode == '指定サイズ（GB）':
                # Validate before starting a long encode, including audio budget.
                target_size_bytes(settings)
                target_video_kbps(settings, job)

            encoder_changed(encoder or AUDIO_FORMATS[settings.audio_format], device == 'CPU')

            def encode_once(active_settings):
                try:
                    pipeline = prepare_pipeline(active_settings, job, temp, encoder, caps, control, log) if encoder else None
                    log('[実変換 開始] ' + (encoder or '音声') + (' / ' + pipeline.name + ' / ' + pipeline.note if pipeline else ''))
                    run_ffmpeg(build_command(active_settings, job, temp, encoder, pipeline), trim_length(job), control, progress, log, device == 'CPU')
                except RuntimeError as exc:
                    if not encoder or device == 'CPU':
                        raise
                    control.checkpoint()
                    try:
                        cpu_encoder, _ = select_encoder(active_settings, caps, cpu_only=True)
                    except ValueError:
                        raise exc
                    if not retry_cpu(str(exc)):
                        control.checkpoint()
                        raise exc
                    log('GPU変換に失敗。CPUで再試行: ' + str(exc))
                    temp.unlink(missing_ok=True)
                    encoder_changed(cpu_encoder, True)
                    cpu_settings = copy.deepcopy(active_settings)
                    cpu_settings.decode_mode = 'CPU'
                    pipeline = prepare_pipeline(cpu_settings, job, temp, cpu_encoder, caps, control, log)
                    run_ffmpeg(build_command(cpu_settings, job, temp, cpu_encoder, pipeline), trim_length(job), control, progress, log, True)

            size_mode = job.kind == '動画' and not settings.extract_audio and settings.rate_mode == '指定サイズ（GB）'
            maximum_bytes = target_size_bytes(settings) if size_mode else 0
            # A measured-size retry protects against encoders/muxers whose actual
            # bitrate differs from the estimate. An oversized result is never published.
            max_attempts = 4 if size_mode else 1
            active_settings = copy.deepcopy(settings)
            for attempt in range(max_attempts):
                control.checkpoint()
                temp.unlink(missing_ok=True)
                encode_once(active_settings)
                control.checkpoint()
                if not size_mode:
                    break
                actual_bytes = temp.stat().st_size if temp.is_file() else 0
                if 0 < actual_bytes <= maximum_bytes:
                    if attempt:
                        log(f'[サイズ上限調整] {actual_bytes / (1024 ** 3):.3f} GB / 上限 {settings.target_size_gb:.3f} GB（{attempt}回再変換）')
                    else:
                        log(f'[サイズ上限確認] {actual_bytes / (1024 ** 3):.3f} GB / 上限 {settings.target_size_gb:.3f} GB')
                    break
                if actual_bytes <= 0:
                    raise ValueError('出力ファイルが空です。')
                if attempt + 1 >= max_attempts:
                    raise ValueError(
                        f'出力サイズが上限を超えました（{actual_bytes / (1024 ** 3):.3f} GB / '
                        f'上限 {settings.target_size_gb:.3f} GB）。容量を増やすか、音声設定を見直してください。'
                    )
                # Estimate bitrate scaling from measured size, aiming for 92% of
                # the cap on the next pass. The helper also reserves 12% headroom.
                ratio = maximum_bytes / actual_bytes * 0.92
                active_settings = copy.deepcopy(settings)
                active_settings.target_size_gb = settings.target_size_gb * ratio
                log(f'[サイズ上限調整] 実サイズ {actual_bytes / (1024 ** 3):.3f} GB が上限を超えたため、動画ビットレートを下げて再変換します（{attempt + 1}/{max_attempts - 1}）。')
        control.checkpoint()
        if not temp.is_file() or temp.stat().st_size == 0:
            raise ValueError('出力ファイルが空です。')
        if job.kind == '動画' and not settings.extract_audio:
            verified = probe_job(temp, discover_tool('ffprobe', settings.ffprobe), control)
            if verified.bit_depth != job.bit_depth:
                raise ValueError(f'出力検証失敗: 入力{job.bit_depth}ビットに対し出力{verified.bit_depth}ビットです。完成ファイルとして保存しません。')
            if settings.mute and verified.has_audio:
                raise ValueError('出力検証失敗: 音声削除が反映されていません。')
            if settings.rate_mode == '指定サイズ（GB）':
                actual_bytes = temp.stat().st_size
                maximum_bytes = target_size_bytes(settings)
                if actual_bytes > maximum_bytes:
                    raise ValueError('最終検証で指定サイズの上限超過を検出しました。完成ファイルとして保存しません。')
                log(f'[出力サイズ検証] {actual_bytes / (1024 ** 3):.3f} GB / 上限 {settings.target_size_gb:.3f} GB')
            log(f'[出力検証] {verified.video_codec} / {verified.width}×{verified.height} / {verified.bit_depth}ビット / 音声{len(verified.audio_codecs)}トラック')
        output = publish_file(temp, base)
        progress(100, '完了')
        return str(output)
    finally:
        temp.unlink(missing_ok=True)
