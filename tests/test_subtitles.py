import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import Job, Settings, build_command, burned_subtitle_filter


def job():
    return Job('in.mkv', kind='動画', duration=10, width=1920, height=1080,
               has_audio=True, audio_codecs=['aac'], subtitle_codecs=['subrip'])


def test_subtitle_track_removed_by_default(tmp_path):
    args = build_command(Settings(), job(), tmp_path / 'out.mp4', 'libx264')
    assert '-sn' in args
    assert '0:s?' not in args


def test_subtitle_track_kept_mkv_copy(tmp_path):
    s = Settings(video_format='mkv', subtitle_mode='保持')
    args = build_command(s, job(), tmp_path / 'out.mkv', 'libx264')
    assert args[args.index('0:s?') - 1] == '-map'
    assert args[args.index('-c:s') + 1] == 'copy'
    assert '-sn' not in args


def test_subtitle_track_kept_mp4_mov_text(tmp_path):
    s = Settings(video_format='mp4', subtitle_mode='保持')
    args = build_command(s, job(), tmp_path / 'out.mp4', 'libx264')
    assert args[args.index('-c:s') + 1] == 'mov_text'


def test_image_subtitle_to_mp4_rejected(tmp_path):
    j = job()
    j.subtitle_codecs = ['hdmv_pgs_subtitle']
    s = Settings(video_format='mp4', subtitle_mode='保持')
    with pytest.raises(ValueError, match='画像字幕'):
        build_command(s, j, tmp_path / 'out.mp4', 'libx264')


def test_burned_subtitle_delogo_filter(tmp_path):
    s = Settings(burned_subtitle_mode='補間して消す')
    assert burned_subtitle_filter(s, job()) == 'delogo=x=96:y=886:w=1728:h=162'
    args = build_command(s, job(), tmp_path / 'out.mp4', 'libx264')
    assert 'delogo=' in args[args.index('-vf') + 1]


def test_burned_subtitle_black_band_filter():
    s = Settings(burned_subtitle_mode='黒帯で隠す',
                 subtitle_x=0, subtitle_y=85, subtitle_w=100, subtitle_h=15)
    f = burned_subtitle_filter(s, job())
    assert f.startswith('drawbox=') and 'color=black' in f


def test_burned_subtitle_region_overflow_rejected():
    s = Settings(burned_subtitle_mode='黒帯で隠す', subtitle_x=50, subtitle_w=60)
    with pytest.raises(ValueError, match='はみ出'):
        burned_subtitle_filter(s, job())


def test_subtitle_settings_validation():
    s = Settings.from_dict({'subtitle_mode': '保持',
                            'burned_subtitle_mode': 'evil',
                            'subtitle_x': 500, 'subtitle_w': '90'})
    d = Settings()
    assert s.subtitle_mode == '保持'
    assert s.burned_subtitle_mode == d.burned_subtitle_mode
    assert s.subtitle_x == d.subtitle_x and s.subtitle_w == d.subtitle_w
