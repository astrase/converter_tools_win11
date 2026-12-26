import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import Settings


def test_valid_values_are_kept():
    s = Settings.from_dict({'width': 1280, 'quality': 20, 'fps': 29.97,
                            'video_format': 'mkv', 'mute': True,
                            'background': '#12abEF', 'sample_rate': 44100})
    assert (s.width, s.quality, s.fps) == (1280, 20, 29.97)
    assert s.video_format == 'mkv' and s.mute is True
    assert s.background == '#12abEF' and s.sample_rate == 44100


def test_wrong_types_fall_back_to_defaults():
    # width is embedded in an ffmpeg scale filter; a string must not pass.
    s = Settings.from_dict({'width': '1280,evil', 'quality': '20',
                            'mute': 'yes', 'parallel_jobs': True,
                            'target_size_gb': '1', 'output_dir': 42})
    d = Settings()
    assert s.width == d.width and s.quality == d.quality
    assert s.mute == d.mute and s.parallel_jobs == d.parallel_jobs
    assert s.target_size_gb == d.target_size_gb and s.output_dir == d.output_dir


def test_out_of_range_and_unknown_choices_fall_back():
    s = Settings.from_dict({'width': -1, 'height': 999999, 'quality': 99,
                            'parallel_jobs': 100, 'fps': 1000,
                            'video_format': 'avi', 'codec': 'vp8',
                            'sample_rate': 12345, 'background': 'red'})
    d = Settings()
    assert s.width == d.width and s.height == d.height
    assert s.quality == d.quality and s.parallel_jobs == d.parallel_jobs
    assert s.fps == d.fps and s.video_format == d.video_format
    assert s.codec == d.codec and s.sample_rate == d.sample_rate
    assert s.background == d.background


def test_unknown_keys_and_non_dict_are_ignored():
    assert Settings.from_dict({'nope': 1}) == Settings()
    assert Settings.from_dict(None) == Settings()
    assert Settings.from_dict([1, 2]) == Settings()
