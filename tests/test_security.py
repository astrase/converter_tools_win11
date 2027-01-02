"""Regression tests for the 2027-01-02 security audit fixes."""
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import engine
from engine import (Settings, Job, Control, discover_tool, valid_tool_override,
                    probe_job, build_command, unique_output, convert_image,
                    iter_scan_files, run_ffmpeg)


# --- 1. Tool override paths -------------------------------------------------

def test_settings_tool_paths_validated():
    s = Settings.from_dict({'ffmpeg': r'C:\tools\ffmpeg.exe',
                            'ffprobe': '/usr/bin/ffprobe',
                            'output_dir': r'D:\converted'})
    assert s.ffmpeg == r'C:\tools\ffmpeg.exe'
    assert s.ffprobe == '/usr/bin/ffprobe'
    assert s.output_dir == r'D:\converted'
    for bad in (r'\\evil\share\ffmpeg.exe', '//evil/share/ffmpeg.exe',
                r'\\?\C:\tools\ffmpeg.exe', 'ffmpeg.exe', r'tools\ffmpeg.exe',
                r'C:ffmpeg.exe', r'\tools\ffmpeg.exe', r'C:\tools\evil.exe',
                r'C:\tools\ffmpeg.bat', r'C:\tools\ffmpeg.exe:ads',
                r'C:\tools\ffprobe.exe', '/tmp/ffmpeg.exe '):
        assert Settings.from_dict({'ffmpeg': bad}).ffmpeg == '', bad
    assert Settings.from_dict({'output_dir': r'\\evil\share'}).output_dir == ''
    assert Settings.from_dict({'ffmpeg': ''}).ffmpeg == ''


def test_discover_tool_rejects_arbitrary_executable(tmp_path):
    evil = tmp_path / 'evil.exe'
    evil.write_bytes(b'x')
    with pytest.raises(ValueError):
        discover_tool('ffmpeg', str(evil))
    with pytest.raises(ValueError):
        discover_tool('ffmpeg', r'\\evil\share\ffmpeg.exe')  # rejected pre-stat
    with pytest.raises(ValueError):
        discover_tool('ffmpeg', 'ffmpeg.exe')  # relative
    good = tmp_path / ('ffmpeg.exe' if sys.platform == 'win32' else 'ffmpeg')
    good.write_bytes(b'x')
    assert discover_tool('ffmpeg', str(good)) == str(good.resolve())
    with pytest.raises(ValueError):
        discover_tool('ffprobe', str(good))  # name must match the tool
    assert valid_tool_override('ffmpeg', r'C:\FFmpeg\FFMPEG.EXE')


# --- 2/3. Protocol whitelist + absolute subprocess paths --------------------

def test_build_command_whitelist_and_absolute_paths(tmp_path, monkeypatch):
    tool = tmp_path / ('ffmpeg.exe' if sys.platform == 'win32' else 'ffmpeg')
    tool.write_bytes(b'x')
    monkeypatch.chdir(tmp_path)
    job = Job('relative.mp4', kind='動画', duration=10, width=640, height=360)
    job.has_audio = False
    args = build_command(Settings(ffmpeg=str(tool)), job, 'out.part.mp4', 'libx264')
    i = args.index('-i')
    assert args[i - 2:i] == ['-protocol_whitelist', 'file']
    assert Path(args[i + 1]).is_absolute()
    assert Path(args[-1]).is_absolute()


def test_probe_job_whitelist_absolute_and_no_bare_ffprobe(tmp_path, monkeypatch):
    media = tmp_path / 'clip.mp4'
    media.write_bytes(b'not really media')
    captured = {}

    class FakeProc:
        args = []
        returncode = 0
        stdout = io.BytesIO(json.dumps({
            'streams': [{'codec_type': 'video', 'codec_name': 'h264',
                         'width': 640, 'height': 360, 'pix_fmt': 'yuv420p'}],
            'format': {'duration': '3.5'}}).encode())
        stderr = io.BytesIO(b'')

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    def fake_popen(args, **kwargs):
        captured['args'] = args
        return FakeProc()

    monkeypatch.setattr(engine.subprocess, 'Popen', fake_popen)
    monkeypatch.chdir(tmp_path)
    job = probe_job('clip.mp4', '/usr/bin/ffprobe')
    assert job.kind == '動画'
    args = captured['args']
    assert args[1:4] == ['-v', 'error', '-protocol_whitelist']
    assert args[4] == 'file'
    assert Path(args[-1]).is_absolute()
    with pytest.raises(ValueError):
        probe_job(media, '')  # no bare 'ffprobe' fallback


@pytest.mark.skipif(not shutil.which('ffprobe'), reason='ffprobe not installed')
def test_probe_hls_cannot_fetch_http(tmp_path):
    playlist = tmp_path / 'x.m3u8'
    playlist.write_text('#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\n'
                        'http://127.0.0.1:9/seg.ts\n#EXT-X-ENDLIST\n')
    with pytest.raises(ValueError):
        probe_job(playlist, shutil.which('ffprobe'))


def test_unique_output_absolutizes_and_rejects_unc(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    job = Job(str(tmp_path / 'a.mp4'), kind='動画')
    out = unique_output(job, Settings(output_dir='relative-out'))
    assert out.is_absolute() and out.parent.is_dir()
    with pytest.raises(ValueError):
        unique_output(job, Settings(output_dir=r'\\evil\share'))


# --- 4. Bounded scan / capture / log ----------------------------------------

def test_iter_scan_files_filters_and_caps(tmp_path):
    (tmp_path / 'a.mp4').write_bytes(b'x')
    (tmp_path / 'notes.txt').write_text('x')
    sub = tmp_path / 'sub'
    sub.mkdir()
    (sub / 'b.png').write_bytes(b'x')
    (sub / 'c.exe').write_bytes(b'x')
    found = {Path(p).name for p in iter_scan_files([str(tmp_path)])}
    assert found == {'a.mp4', 'b.png'}
    # Explicitly chosen files are probed regardless of extension.
    assert [Path(p).name for p in
            iter_scan_files([str(tmp_path / 'notes.txt')])] == ['notes.txt']
    limited = []
    capped = list(iter_scan_files([str(tmp_path)], on_limit=lambda: limited.append(1),
                                  max_files=1))
    assert len(capped) == 1 and limited == [1]


def test_run_capped_bounds_output():
    proc = subprocess.Popen(
        [sys.executable, '-c',
         "import sys; sys.stdout.write('o'*300000); sys.stderr.write('e'*300000+'END')"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    (stdout, stdout_total), (stderr, stderr_total) = engine._run_capped(
        proc, 30, stdout_cap=10000, stderr_cap=10000)
    assert len(stdout) == 10000 and stdout_total == 300000
    assert len(stderr) == 10000 and stderr_total == 300003
    assert stderr.endswith(b'END')  # tail kept


def test_run_ffmpeg_log_is_bounded():
    logs = []
    script = ("import sys; sys.stderr.write('x'*2000000); "
              "print('out_time_us=1000000'); print('speed=1x'); print('progress=end')")
    run_ffmpeg([sys.executable, '-c', script], 1, Control(),
               lambda *a: None, logs.append, True)
    assert sum(len(x) for x in logs) < engine.MAX_FFMPEG_LOG + 10000


# --- 5. Image pixel caps -----------------------------------------------------

def test_convert_image_output_pixel_explosion_rejected(tmp_path):
    src = tmp_path / 'small.png'
    Image.new('RGBA', (10, 10)).save(src)
    job = Job(str(src), kind='画像')
    settings = Settings(image_format='png', image_width=32768, image_height=32768,
                        image_aspect=False)
    with pytest.raises(ValueError):
        convert_image(job, settings, tmp_path / 'out.png', Control())


def test_convert_image_later_frame_size_checked(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, 'MAX_IMAGE_PIXELS', 10000)
    src = tmp_path / 'pages.tiff'
    Image.new('RGB', (50, 50)).save(
        src, save_all=True, append_images=[Image.new('RGB', (200, 200))])
    job = Job(str(src), kind='画像')
    with pytest.raises(ValueError):
        convert_image(job, Settings(image_format='tiff'),
                      tmp_path / 'out.tiff', Control())


def test_convert_image_output_cap_cumulative(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, 'MAX_IMAGE_PIXELS', 10000)
    src = tmp_path / 'anim.gif'
    Image.new('RGB', (20, 20), 'red').save(
        src, save_all=True, append_images=[Image.new('RGB', (20, 20), 'blue')],
        duration=100, loop=0)
    job = Job(str(src), kind='画像')
    settings = Settings(image_format='png', image_width=80, image_height=80,
                        image_aspect=False)
    with pytest.raises(ValueError):  # 2 frames x 6400 output pixels > cap
        convert_image(job, settings, tmp_path / 'out.png', Control())
