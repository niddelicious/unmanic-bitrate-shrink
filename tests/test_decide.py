"""Decision rules of the bitrate_shrink plugin: what gets queued and what must not."""
from __future__ import annotations

import os
import sys
import unittest
from typing import Any, Dict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "source", "bitrate_shrink"))

from plugin import DEFAULTS, Config, VideoInfo, decide  # noqa: E402


def video(width: int, height: int, video_kbps: float, duration: float = 2400.0) -> VideoInfo:
    return VideoInfo(codec="h264", pix_fmt="yuv420p", width=width, height=height, duration=duration,
                     size=video_kbps * 1000 * duration / 8, total_bps=video_kbps * 1000, audio_bps=0.0,
                     video_bps=video_kbps * 1000, bitrate_source="test")


def config(**overrides: Any) -> Config:
    raw: Dict[str, Any] = dict(DEFAULTS)
    raw.update(overrides)
    return Config.from_mapping(raw)


class DefaultsTest(unittest.TestCase):
    def test_thresholds(self) -> None:
        cfg = config()
        self.assertEqual(cfg.leeway_percent, 30)
        self.assertEqual(cfg.min_saving_percent, 20)
        self.assertTrue(cfg.skip_4k)

    def test_blank_setting_falls_back_to_default(self) -> None:
        self.assertTrue(config(skip_4k="").skip_4k)
        self.assertEqual(config(leeway_percent=None).leeway_percent, 30)


class LeewayTest(unittest.TestCase):
    def test_queues_1080p_well_above_target(self) -> None:
        self.assertTrue(decide(video(1920, 1080, 5000), config()).process)

    def test_queues_just_above_leeway(self) -> None:
        self.assertTrue(decide(video(1920, 1080, 2601), config()).process)  # 2000 * 1.3 = 2600

    def test_does_not_queue_within_leeway(self) -> None:
        self.assertFalse(decide(video(1920, 1080, 2600), config()).process)
        self.assertFalse(decide(video(1920, 1080, 2300), config()).process)  # queued under the old 10%

    def test_720p_tier(self) -> None:
        self.assertTrue(decide(video(1280, 720, 1600), config()).process)   # 1200 * 1.3 = 1560
        self.assertFalse(decide(video(1280, 720, 1500), config()).process)


class Skip4kTest(unittest.TestCase):
    def test_skips_4k_by_default(self) -> None:
        d = decide(video(3840, 2160, 40000), config())
        self.assertFalse(d.process)
        self.assertIn("4K", d.reason)

    def test_skips_wide_4k(self) -> None:
        self.assertFalse(decide(video(3840, 1600, 40000), config()).process)

    def test_does_not_skip_cropped_1080p(self) -> None:
        self.assertTrue(decide(video(1920, 800, 5000), config()).process)

    def test_4k_processed_when_skip_off(self) -> None:
        d = decide(video(3840, 2160, 40000), config(skip_4k=False))
        self.assertTrue(d.process)
        self.assertEqual(d.target_kbps, 6000)

    def test_4k_within_leeway_when_skip_off(self) -> None:
        self.assertFalse(decide(video(3840, 2160, 7000), config(skip_4k=False)).process)


class GuardsTest(unittest.TestCase):
    def test_short_files_ignored(self) -> None:
        self.assertFalse(decide(video(1920, 1080, 9000, duration=30), config()).process)

    def test_unknown_bitrate_ignored(self) -> None:
        self.assertFalse(decide(video(1920, 1080, 0), config()).process)

    def test_unprobed_file_ignored(self) -> None:
        self.assertFalse(decide(None, config()).process)


if __name__ == "__main__":
    unittest.main()
