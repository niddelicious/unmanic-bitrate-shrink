"""Rules of the quality_check plugin: sampling, pass/fail, series trust, retries and the runners."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "source"))

from quality_check import plugin as qc  # noqa: E402


def config(**overrides: Any) -> qc.Config:
    raw: Dict[str, Any] = dict(qc.DEFAULTS)
    raw.update(overrides)
    return qc.Config.from_mapping(raw)


def media(video_kbps: float = 6000, width: int = 1920, height: int = 1080, duration: float = 2400.0,
          codec: str = "h264", fps: float = 23.976, pix_fmt: str = "yuv420p") -> qc.MediaInfo:
    return qc.MediaInfo(codec=codec, width=width, height=height, duration=duration, video_bps=video_kbps * 1000,
                        pix_fmt=pix_fmt, fps=fps)


GROUP = "Show|h264|1080|24fps|8bit|hevc_nvenc"


def write_presets(path: str, presets: List[Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({GROUP: presets}, f)


def read_presets(path: str) -> List[Dict[str, Any]]:
    with open(path, "r", encoding="utf-8") as f:
        data: Dict[str, List[Dict[str, Any]]] = json.load(f)
    return data[GROUP]


def entry(comfortable: int = 0, since: int = 0, bitrate: int = 0) -> qc.SeriesEntry:
    return qc.SeriesEntry("show", bitrate, comfortable, since, comfortable, 0)


def verdict(passed: bool, comfortable: bool = False) -> qc.Verdict:
    return qc.Verdict(passed, comfortable and passed, 95.0 if passed else 80.0, 90.0 if passed else 60.0, 1920)


class ConfigTest(unittest.TestCase):
    def test_defaults_match_the_spec(self) -> None:
        cfg = config()
        self.assertEqual((cfg.min_vmaf_mean, cfg.min_vmaf_p5), (92, 85))
        self.assertEqual((cfg.sample_count, cfg.sample_seconds), (8, 10))
        self.assertEqual(cfg.encoder, "hevc_nvenc")
        self.assertTrue(cfg.download_ffmpeg)
        self.assertEqual(cfg.ffmpeg_path, "")

    def test_blank_settings_fall_back_to_defaults(self) -> None:
        cfg = config(min_vmaf_mean="", sample_count=None)
        self.assertEqual(cfg.min_vmaf_mean, 92)
        self.assertEqual(cfg.sample_count, 8)

    def test_thresholds_are_tunable(self) -> None:
        cfg = config(min_vmaf_mean="95", min_vmaf_p5=88)
        self.assertEqual((cfg.min_vmaf_mean, cfg.min_vmaf_p5), (95, 88))

    def test_nonsense_values_are_clamped(self) -> None:
        cfg = config(min_vmaf_mean=150, min_vmaf_p5=-3, sample_count=0, spot_check_every="abc", encoder="x264")
        self.assertEqual(cfg.min_vmaf_mean, 100)
        self.assertEqual(cfg.min_vmaf_p5, 0)
        self.assertEqual(cfg.sample_count, 1)
        self.assertEqual(cfg.spot_check_every, 1)
        self.assertEqual(cfg.encoder, "hevc_nvenc")  # unknown encoder falls back, never passes through


class SampleStartsTest(unittest.TestCase):
    def test_spreads_samples_over_the_middle(self) -> None:
        starts = qc.sample_starts(2400, 8, 10)
        self.assertEqual(len(starts), 8)
        self.assertEqual(starts, sorted(starts))
        self.assertGreaterEqual(starts[0], 2400 * 0.05)
        self.assertLessEqual(starts[-1] + 10, 2400 * 0.95)

    def test_samples_do_not_overlap(self) -> None:
        starts = qc.sample_starts(600, 10, 10)
        for a, b in zip(starts, starts[1:]):
            self.assertGreaterEqual(b - a, 10)

    def test_short_file_gets_fewer_samples(self) -> None:
        starts = qc.sample_starts(50, 8, 10)  # 45 s usable -> 4 samples
        self.assertEqual(len(starts), 4)
        self.assertTrue(all(s + 10 <= 50 for s in starts))

    def test_file_shorter_than_a_sample(self) -> None:
        self.assertEqual(qc.sample_starts(7, 8, 10), [0.0])

    def test_no_duration_no_samples(self) -> None:
        self.assertEqual(qc.sample_starts(0, 8, 10), [])
        self.assertEqual(qc.sample_starts(100, 0, 10), [])


class JudgeTest(unittest.TestCase):
    def test_percentile_interpolates(self) -> None:
        self.assertEqual(qc.percentile([1, 2, 3, 4, 5], 50), 3)
        self.assertAlmostEqual(qc.percentile(list(range(101)), 5), 5)
        self.assertAlmostEqual(qc.percentile([10, 20], 5), 10.5)
        with self.assertRaises(ValueError):
            qc.percentile([], 5)

    def test_passes_good_scores(self) -> None:
        v = qc.judge([96.0] * 100, config())
        self.assertTrue(v.passed)
        self.assertTrue(v.comfortable)

    def test_fails_low_mean(self) -> None:
        v = qc.judge([91.5] * 100, config())
        self.assertFalse(v.passed)
        self.assertFalse(v.comfortable)

    def test_fails_bad_tail_despite_good_mean(self) -> None:
        scores = [97.0] * 90 + [70.0] * 10  # mean 94.3, but the worst 10% of frames are bad
        v = qc.judge(scores, config())
        self.assertGreater(v.mean, 93)
        self.assertFalse(v.passed)

    def test_exactly_on_the_limits_passes_but_is_not_comfortable(self) -> None:
        v = qc.judge([93.0] * 50 + [93.0] * 50, config(min_vmaf_p5=93))
        self.assertTrue(v.passed)
        self.assertFalse(v.comfortable)

    def test_no_scores_fails(self) -> None:
        v = qc.judge([], config())
        self.assertFalse(v.passed)
        self.assertEqual(v.frames, 0)

    def test_parse_vmaf_log(self) -> None:
        log = json.dumps({"frames": [{"frameNum": 0, "metrics": {"vmaf": 95.5}},
                                     {"frameNum": 1, "metrics": {"vmaf": 101.0}},
                                     {"frameNum": 2, "metrics": {"psnr": 40}}]})
        self.assertEqual(qc.parse_vmaf_log(log), [95.5, 100.0])

    def test_parse_garbage_log(self) -> None:
        self.assertEqual(qc.parse_vmaf_log("not json"), [])
        self.assertEqual(qc.parse_vmaf_log("[1, 2]"), [])
        self.assertEqual(qc.parse_vmaf_log('{"frames": "nope"}'), [])


class SeriesTest(unittest.TestCase):
    def test_series_name_from_season_folder(self) -> None:
        self.assertEqual(qc.series_name("/library/tv/FBI/Season 09/FBI - S09E09.mkv"), "FBI")
        self.assertEqual(qc.series_name("/library/tv/Show/S02/ep.mkv"), "Show")
        self.assertEqual(qc.series_name("/library/tv/Show/Specials/ep.mkv"), "Show")

    def test_series_name_without_season_folder(self) -> None:
        self.assertEqual(qc.series_name("/library/movies/Heat (1995)/Heat.mkv"), "Heat (1995)")
        self.assertNotEqual(qc.series_name("/library/tv/Season 2 Show/ep.mkv"), "tv")

    def test_release_group_matches_bitrate_shrink(self) -> None:
        path = "/library/tv/Show/Season 01/ep.mkv"
        self.assertEqual(qc.release_group(path, media(), "hevc_nvenc"), GROUP)
        self.assertEqual(qc.release_group(path, media(4000), "hevc_nvenc"), qc.release_group(path, media(15000), "hevc_nvenc"))
        self.assertNotEqual(GROUP, qc.release_group(path, media(codec="mpeg2video"), "hevc_nvenc"))
        self.assertNotEqual(GROUP, qc.release_group(path, media(fps=50), "hevc_nvenc"))
        self.assertNotEqual(GROUP, qc.release_group(path, media(pix_fmt="yuv420p10le"), "hevc_nvenc"))
        self.assertNotEqual(GROUP, qc.release_group(path, media(), "libx265"))

    def test_closest_anchor_within_tolerance(self) -> None:
        self.assertEqual(qc.closest_anchor([3500, 8000], 3700, 10), 3500)
        self.assertEqual(qc.closest_anchor([3500, 3800], 3700, 10), 3800)
        self.assertIsNone(qc.closest_anchor([3500, 8000], 5000, 10))
        self.assertIsNone(qc.closest_anchor([], 5000, 10))
        self.assertIsNone(qc.closest_anchor([0], 0, 10))

    def test_plan_measures_new_and_untrusted_series(self) -> None:
        cfg = config()
        self.assertEqual(qc.plan_check(None, cfg).action, "measure")
        self.assertEqual(qc.plan_check(entry(comfortable=2), cfg).action, "measure")

    def test_plan_skips_trusted_series_between_spot_checks(self) -> None:
        cfg = config()
        self.assertEqual(qc.plan_check(entry(comfortable=3, since=0), cfg).action, "skip")
        self.assertEqual(qc.plan_check(entry(comfortable=3, since=3), cfg).action, "skip")

    def test_plan_spot_checks_every_nth(self) -> None:
        self.assertEqual(qc.plan_check(entry(comfortable=3, since=4), config()).action, "measure")
        self.assertEqual(qc.plan_check(entry(comfortable=9, since=0), config(spot_check_every=1)).action, "measure")

    def test_retry_bitrate(self) -> None:
        self.assertEqual(qc.retry_kbps(2000, 6000, config()), 2500)
        self.assertEqual(qc.retry_kbps(2000, 6000, config(retry_step_percent=50)), 3000)

    def test_asked_bitrate_from_the_tag(self) -> None:
        def raw(tags: Optional[Dict[str, str]]) -> Dict[str, Any]:
            return {"format": {"tags": tags} if tags is not None else {}}
        self.assertEqual(qc.encoded_at_kbps(raw({"BITRATE_SHRINK": '{"kbps":2500}'})), 2500)
        self.assertEqual(qc.encoded_at_kbps(raw({"bitrate_shrink": '{"kbps":2500.0}'})), 2500)
        self.assertEqual(qc.encoded_at_kbps(raw({"BITRATE_SHRINK": '{"kbps":true}'})), 0)
        self.assertEqual(qc.encoded_at_kbps(raw({"BITRATE_SHRINK": '{"kbps":-1}'})), 0)
        self.assertEqual(qc.encoded_at_kbps(raw({"BITRATE_SHRINK": '["2500"]'})), 0)
        self.assertEqual(qc.encoded_at_kbps(raw({"BITRATE_SHRINK": "old"})), 0)
        self.assertEqual(qc.encoded_at_kbps(raw({"TITLE": "x"})), 0)
        self.assertEqual(qc.encoded_at_kbps(raw(None)), 0)
        self.assertEqual(qc.encoded_at_kbps(None), 0)

    def test_capped_retry(self) -> None:
        self.assertEqual(qc.capped_retry_kbps(3125, 2500, 3000), 3000)
        self.assertEqual(qc.capped_retry_kbps(2500, 2000, 3000), 2500)  # under the ceiling: unchanged
        self.assertEqual(qc.capped_retry_kbps(3750, 3000, 3000), 0)     # no room left
        self.assertEqual(qc.capped_retry_kbps(3125, 2500, 0), 3125)     # unknown ceiling (old files)
        self.assertEqual(qc.capped_retry_kbps(0, 2500, 3000), 0)
        self.assertEqual(qc.ceiling_kbps({"format": {"tags": {"BITRATE_SHRINK": '{"max_kbps":3000}'}}}), 3000)
        self.assertEqual(qc.ceiling_kbps({"format": {"tags": {"BITRATE_SHRINK": '{"kbps":2500}'}}}), 0)

    def test_no_retry_when_it_would_not_save_enough(self) -> None:
        self.assertEqual(qc.retry_kbps(2000, 3000, config()), 0)  # 2500 > 80% of 3000
        self.assertEqual(qc.retry_kbps(2000, 0, config()), 0)
        self.assertEqual(qc.retry_kbps(0, 6000, config()), 0)


class HistoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.history = qc.History(os.path.join(self.tmp.name, "sub", "history.sqlite"))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_unknown_series(self) -> None:
        self.assertIsNone(self.history.get("nope"))

    def test_comfortable_passes_build_trust(self) -> None:
        for _ in range(3):
            self.history.record_check("s", "/p", "first", 2000, verdict(True, comfortable=True))
        e = self.history.get("s")
        assert e is not None
        self.assertEqual((e.comfortable_in_row, e.passes, e.fails, e.bitrate_kbps), (3, 3, 0, 0))
        self.assertEqual(qc.plan_check(e, config()).action, "skip")

    def test_narrow_pass_or_fail_resets_trust(self) -> None:
        self.history.record_check("s", "/p", "first", 2000, verdict(True, comfortable=True))
        self.history.record_check("s", "/p", "first", 2000, verdict(True, comfortable=False))
        e = self.history.get("s")
        assert e is not None
        self.assertEqual(e.comfortable_in_row, 0)
        self.history.record_check("s", "/p", "first", 2000, verdict(False))
        e = self.history.get("s")
        assert e is not None
        self.assertEqual((e.comfortable_in_row, e.fails), (0, 1))

    def test_skips_count_towards_the_spot_check(self) -> None:
        for _ in range(3):
            self.history.record_check("s", "/p", "first", 2000, verdict(True, comfortable=True))
        for _ in range(4):
            self.history.record_skip("s")
        e = self.history.get("s")
        assert e is not None
        self.assertEqual(e.since_check, 4)
        self.assertEqual(qc.plan_check(e, config()).action, "measure")
        self.history.record_check("s", "/p", "first", 2000, verdict(True, comfortable=True))
        e = self.history.get("s")
        assert e is not None
        self.assertEqual(e.since_check, 0)

    def test_skip_of_unknown_series_creates_nothing(self) -> None:
        self.history.record_skip("ghost")
        self.assertIsNone(self.history.get("ghost"))

    def test_raised_bitrate_is_remembered(self) -> None:
        self.history.record_check("s", "/p", "first", 2000, verdict(False))
        self.history.record_check("s", "/p", "retry", 2500, verdict(True, comfortable=True), raised_kbps=2500)
        e = self.history.get("s")
        assert e is not None
        self.assertEqual(e.bitrate_kbps, 2500)
        self.assertEqual([c[1] for c in self.history.iter_checks("s")], ["first", "retry"])

    def test_trust_is_kept_per_release_within_tolerance(self) -> None:
        key = self.history.trust_key(GROUP, 3500, 10)
        self.assertEqual(key, f"{GROUP}|3500")
        self.history.record_check(key, "/p", "first", 1300, verdict(True, comfortable=True))
        self.assertEqual(self.history.trust_key(GROUP, 3700, 10), key)        # within 10%: same release
        self.assertEqual(self.history.trust_key(GROUP, 8000, 10), f"{GROUP}|8000")  # further off: new one
        self.assertEqual(self.history.trust_key("Other|h264|1080|24fps|8bit|hevc_nvenc", 3500, 10),
                         "Other|h264|1080|24fps|8bit|hevc_nvenc|3500")

    def test_survives_reopening(self) -> None:
        self.history.record_check("s", "/p", "first", 2000, verdict(True, comfortable=True))
        again = qc.History(self.history.path)
        self.assertIsNotNone(again.get("s"))


class RaisePresetTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = qc.presets_path(os.path.join(self.tmp.name, "quality_check"))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_path_is_bitrate_shrinks_profile_folder(self) -> None:
        self.assertEqual(qc.presets_path("/config/.unmanic/userdata/quality_check"),
                         "/config/.unmanic/userdata/bitrate_shrink/bitrate_presets.json")

    def test_raises_only_the_matching_preset(self) -> None:
        write_presets(self.path, [{"source_kbps": 3500, "kbps": 1300}, {"source_kbps": 8000, "kbps": 2000}])
        self.assertEqual(qc.raise_preset(self.path, GROUP, 3600, 1625, 10), 1300)
        presets = read_presets(self.path)
        self.assertEqual([p["kbps"] for p in presets], [1625, 2000])
        self.assertEqual(len(presets), 2)  # nothing added or removed
        self.assertIn("raised_by_quality_check", presets[0])

    def test_raises_the_live_preset_not_one_from_an_older_vmaf_bar(self) -> None:
        write_presets(self.path, [{"source_kbps": 8949, "kbps": 3272, "min_mean": 93},
                                  {"source_kbps": 9100, "kbps": 2000, "min_mean": 92}])
        # 8949 is closer to this source, but it was made with the old bar of 93
        self.assertEqual(qc.raise_preset(self.path, GROUP, 8950, 2500, 10, min_mean=92, used_kbps=2000), 2000)
        self.assertEqual([p["kbps"] for p in read_presets(self.path)], [3272, 2500])

    def test_prefers_the_preset_the_file_was_encoded_at(self) -> None:
        write_presets(self.path, [{"source_kbps": 8000, "kbps": 1600}, {"source_kbps": 8300, "kbps": 2000}])
        self.assertEqual(qc.raise_preset(self.path, GROUP, 8000, 2500, 10, used_kbps=2000), 2000)
        self.assertEqual([p["kbps"] for p in read_presets(self.path)], [1600, 2500])

    def test_falls_back_to_the_closest_without_a_match(self) -> None:
        write_presets(self.path, [{"source_kbps": 8000, "kbps": 1600, "min_mean": 93},
                                  {"source_kbps": 8600, "kbps": 2000, "min_mean": 93}])
        self.assertEqual(qc.raise_preset(self.path, GROUP, 8050, 2500, 10, min_mean=92, used_kbps=1800), 1600)

    def test_never_lowers_or_touches_skips(self) -> None:
        write_presets(self.path, [{"source_kbps": 3500, "kbps": 2000}, {"source_kbps": 8000, "kbps": 0}])
        self.assertIsNone(qc.raise_preset(self.path, GROUP, 3500, 1625, 10))
        self.assertIsNone(qc.raise_preset(self.path, GROUP, 8000, 2500, 10))
        self.assertEqual([p["kbps"] for p in read_presets(self.path)], [2000, 0])

    def test_no_matching_preset_or_file(self) -> None:
        self.assertIsNone(qc.raise_preset(self.path, GROUP, 3500, 1625, 10))  # no file
        write_presets(self.path, [{"source_kbps": 8000, "kbps": 2000}])
        self.assertIsNone(qc.raise_preset(self.path, GROUP, 3500, 1625, 10))  # too far off
        self.assertIsNone(qc.raise_preset(self.path, "Other|x", 8000, 2500, 10))
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{broken")
        self.assertIsNone(qc.raise_preset(self.path, GROUP, 8000, 2500, 10))


class StateTest(unittest.TestCase):
    def test_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(qc.read_state(d))
            qc.write_state(d, qc.TaskState("retry", 2500, True))
            self.assertEqual(qc.read_state(d), qc.TaskState("retry", 2500, True, False))

    def test_corrupt_state_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, qc.STATE_FILE), "w", encoding="utf-8") as f:
                f.write('{"stage": "retry"}')
            self.assertIsNone(qc.read_state(d))


class CommandTest(unittest.TestCase):
    def test_vmaf_command_order_and_scaling(self) -> None:
        cmd = qc.vmaf_command("ffmpeg", "/ref.mkv", "/dis.mkv", 120.0, 10.0, 1920, 1080, "/tmp/x.json", 4)
        inputs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"]
        self.assertEqual(inputs, ["/dis.mkv", "/ref.mkv"])  # libvmaf: distorted first, reference second
        graph = cmd[cmd.index("-lavfi") + 1]
        self.assertIn("scale=1920:1080", graph)
        self.assertIn("libvmaf=model=version=vmaf_v0.6.1:n_threads=4", graph)
        self.assertEqual(cmd.count("-ss"), 2)
        self.assertEqual(cmd[-3:], ["-f", "null", "-"])

    def test_filter_path_escapes_colons(self) -> None:
        self.assertNotIn(":", qc._filter_path("C:/x.json").replace("\\:", ""))

    def test_retry_command_nvenc(self) -> None:
        cmd = qc.build_command("/in.mkv", "/out.mkv", config(), 2500)
        self.assertIn("hevc_nvenc", cmd)
        self.assertIn("2500k", cmd)
        self.assertIn("cuda", cmd)
        self.assertIn("0:t?", cmd)

    def test_retry_command_x265_mp4(self) -> None:
        cmd = qc.build_command("/in.mp4", "/out.mp4", config(encoder="libx265"), 2500)
        self.assertIn("libx265", cmd)
        self.assertNotIn("cuda", cmd)
        self.assertNotIn("0:t?", cmd)
        self.assertIn("hvc1", cmd)


class AnalyseTest(unittest.TestCase):
    PROBE: Dict[str, Any] = {
        "format": {"duration": "2400", "size": str(int(2500e3 * 2400 / 8)), "bit_rate": "2500000"},
        "streams": [
            {"codec_type": "video", "codec_name": "hevc", "width": 1920, "height": 1080,
             "tags": {"BPS": "8000000"}},  # stale tag copied from the source by ffmpeg
            {"codec_type": "audio", "codec_name": "aac", "channels": 2, "tags": {"BPS": "192000"}},
        ],
    }

    def test_trusts_tags_on_sources(self) -> None:
        info = qc.analyse(self.PROBE)
        assert info is not None
        self.assertEqual(info.video_bps, 8_000_000)

    def test_ignores_stale_tags_on_new_files(self) -> None:
        info = qc.analyse(self.PROBE, trust_tags=False)
        assert info is not None
        self.assertEqual(info.video_bps, 2_500_000 - 192_000)

    def test_no_video(self) -> None:
        self.assertIsNone(qc.analyse({"streams": [{"codec_type": "audio"}], "format": {}}))
        self.assertIsNone(qc.analyse(None))


class FindFfmpegTest(unittest.TestCase):
    def setUp(self) -> None:
        qc._ffmpeg_cache.clear()

    def test_configured_ffmpeg_without_libvmaf_is_refused(self) -> None:
        with mock.patch.object(qc, "has_libvmaf", return_value=False), \
                mock.patch.object(qc, "download_ffmpeg") as dl:
            self.assertIsNone(qc.find_ffmpeg(config(ffmpeg_path="/opt/ffmpeg"), "/nowhere"))
            dl.assert_not_called()

    def test_system_ffmpeg_with_libvmaf_is_used(self) -> None:
        with mock.patch.object(qc, "has_libvmaf", side_effect=lambda p: p == "ffmpeg"):
            self.assertEqual(qc.find_ffmpeg(config(), "/nowhere"), "ffmpeg")

    def test_downloads_when_missing_and_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            local = qc.downloaded_ffmpeg_path(d)
            with mock.patch.object(qc, "has_libvmaf", side_effect=lambda p: p == local and os.path.exists(p)), \
                    mock.patch.object(qc, "download_ffmpeg",
                                      side_effect=lambda url, dest: open(dest, "w").close()) as dl:
                os.makedirs(os.path.dirname(local))
                self.assertEqual(qc.find_ffmpeg(config(), d), local)
                dl.assert_called_once()

    def test_no_download_when_turned_off(self) -> None:
        with mock.patch.object(qc, "has_libvmaf", return_value=False), \
                mock.patch.object(qc, "download_ffmpeg") as dl:
            self.assertIsNone(qc.find_ffmpeg(config(download_ffmpeg=False), "/nowhere"))
            dl.assert_not_called()

    def test_failed_download_gives_none(self) -> None:
        with mock.patch.object(qc, "has_libvmaf", return_value=False), \
                mock.patch.object(qc, "download_ffmpeg", side_effect=OSError("offline")):
            self.assertIsNone(qc.find_ffmpeg(config(), "/nowhere"))


class RunnerTest(unittest.TestCase):
    """The worker and post-processor runners, with probing and VMAF faked."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = os.path.join(self.tmp.name, "unmanic_file_conversion-1")
        os.makedirs(self.cache)
        self.original = os.path.join(self.tmp.name, "Show", "Season 01", "ep1.mkv")
        self.encoded = os.path.join(self.cache, "ep1-WORKING-1-1.mkv")
        self.scores: List[List[float]] = []
        self.encoded_kbps = 2000
        self.encoded_tags: Optional[Dict[str, str]] = None
        self.patches = [
            mock.patch.object(qc, "profile_dir", return_value=os.path.join(self.tmp.name, "quality_check")),
            mock.patch.object(qc, "probe", side_effect=self._probe),
            mock.patch.object(qc, "find_ffmpeg", return_value="ffmpeg"),
            mock.patch.object(qc, "measure", side_effect=lambda *a, **k: self.scores.pop(0)),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _probe(self, path: str) -> Optional[Dict[str, Any]]:
        kbps = 6000 if path == self.original else self.encoded_kbps
        fmt: Dict[str, Any] = {"duration": "2400", "bit_rate": str(kbps * 1000)}
        if path != self.original and self.encoded_tags is not None:
            fmt["tags"] = self.encoded_tags
        return {"format": fmt,
                "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
                             "avg_frame_rate": "24000/1001", "pix_fmt": "yuv420p"}]}

    @property
    def presets(self) -> str:
        return qc.presets_path(os.path.join(self.tmp.name, "quality_check"))

    def _history(self) -> qc.History:
        return qc.History(qc.history_path(os.path.join(self.tmp.name, "quality_check")))

    def _data(self, file_in: str, pass_no: int = 2) -> Dict[str, Any]:
        return {"file_in": file_in, "file_out": os.path.join(self.cache, f"ep1-WORKING-2-{pass_no}.mkv"),
                "original_file_path": self.original, "library_id": 1, "worker_log": []}

    def _post(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {"file_in": os.path.join(self.cache, "ep1-final.mkv"),
                                "source_data": {"abspath": self.original},
                                "run_default_file_copy": True, "copy_file": False, "remove_source_file": False}
        return qc.on_postprocessor_file_movement(data)

    def test_nothing_encoded_nothing_checked(self) -> None:
        out = qc.on_worker_process(self._data(self.original))
        self.assertEqual(out["exec_command"], [])
        self.assertFalse(out["repeat"])
        self.assertIsNone(qc.read_state(self.cache))

    def test_pass_keeps_the_new_file(self) -> None:
        self.scores = [[96.0] * 100]
        out = qc.on_worker_process(self._data(self.encoded))
        self.assertEqual(out["file_in"], self.encoded)
        self.assertEqual(out["exec_command"], [])
        self.assertTrue(self._post()["run_default_file_copy"])

    def test_fail_retries_once_at_higher_bitrate(self) -> None:
        self.scores = [[85.0] * 100]
        out = qc.on_worker_process(self._data(self.encoded))
        self.assertTrue(out["repeat"])
        self.assertIn("2500k", out["exec_command"])
        self.assertIn(self.original, out["exec_command"])  # re-encodes from the original, not the encode
        self.assertEqual(qc.read_state(self.cache), qc.TaskState("retry", 2500, True))

    def test_retry_is_based_on_the_asked_bitrate_not_the_overshoot(self) -> None:
        # Seen on Obsidian: preset 2500, NVENC came out at 2617, the retry went to 3272 (+31%).
        write_presets(self.presets, [{"source_kbps": 6100, "kbps": 2500}])
        self.encoded_kbps = 2617
        self.encoded_tags = {"BITRATE_SHRINK": '{"plugin":"bitrate_shrink 0.10.0","kbps":2500}'}
        self.scores = [[85.0] * 100]
        out = qc.on_worker_process(self._data(self.encoded))
        self.assertIn("3125k", out["exec_command"])
        self.assertNotIn("3272k", out["exec_command"])
        self.assertEqual([p["kbps"] for p in read_presets(self.presets)], [3125])

    def test_retry_falls_back_to_the_measured_bitrate_without_a_usable_tag(self) -> None:
        self.encoded_kbps = 2617
        for tags in (None, {"BITRATE_SHRINK": "not json"}, {"BITRATE_SHRINK": '{"kbps": 0}'},
                     {"TITLE": "x"}):
            with self.subTest(tags=tags):
                self.encoded_tags = tags
                for name in os.listdir(self.cache):  # a fresh task each time
                    os.remove(os.path.join(self.cache, name))
                self.scores = [[85.0] * 100]
                out = qc.on_worker_process(self._data(self.encoded))
                self.assertIn("3272k", out["exec_command"])

    def test_retry_is_held_to_bitrate_shrinks_ceiling(self) -> None:
        write_presets(self.presets, [{"source_kbps": 6100, "kbps": 2500}])
        self.encoded_kbps = 2617
        self.encoded_tags = {"BITRATE_SHRINK": '{"kbps":2500,"max_kbps":3000}'}
        self.scores = [[85.0] * 100]
        out = qc.on_worker_process(self._data(self.encoded))
        self.assertIn("3000k", out["exec_command"])
        self.assertNotIn("3125k", out["exec_command"])
        self.assertEqual([p["kbps"] for p in read_presets(self.presets)], [3000])

    def test_fail_at_the_ceiling_keeps_the_original(self) -> None:
        write_presets(self.presets, [{"source_kbps": 6100, "kbps": 3000}])
        self.encoded_kbps = 3100
        self.encoded_tags = {"BITRATE_SHRINK": '{"kbps":3000,"max_kbps":3000}'}
        self.scores = [[85.0] * 100]
        out = qc.on_worker_process(self._data(self.encoded))
        self.assertEqual(out["file_in"], self.original)
        self.assertFalse(out["repeat"])
        self.assertEqual([p["kbps"] for p in read_presets(self.presets)], [3000])  # not raised

    def test_retry_pass_keeps_the_retry(self) -> None:
        self.scores = [[85.0] * 100, [96.0] * 100]
        qc.on_worker_process(self._data(self.encoded))
        retried = os.path.join(self.cache, "ep1-WORKING-2-1.mkv")
        out = qc.on_worker_process(self._data(retried, pass_no=2))
        self.assertEqual(out["file_in"], retried)
        self.assertFalse(out["repeat"])
        self.assertTrue(self._post()["run_default_file_copy"])
        e = self._history().get(f"{GROUP}|6000")
        assert e is not None
        self.assertEqual((e.passes, e.fails), (1, 1))

    def test_second_fail_keeps_the_original(self) -> None:
        self.scores = [[85.0] * 100, [88.0] * 100]
        qc.on_worker_process(self._data(self.encoded))
        out = qc.on_worker_process(self._data(os.path.join(self.cache, "ep1-WORKING-2-1.mkv"), pass_no=2))
        self.assertEqual(out["file_in"], self.original)
        self.assertFalse(out["repeat"])
        post = self._post()
        self.assertFalse(post["run_default_file_copy"])
        self.assertFalse(post["copy_file"])
        self.assertFalse(post["remove_source_file"])

    def test_unscorable_file_keeps_the_original(self) -> None:
        self.scores = [[]]
        out = qc.on_worker_process(self._data(self.encoded))
        self.assertEqual(out["file_in"], self.original)
        self.assertFalse(out["repeat"])

    def test_missing_ffmpeg_skips_without_blocking(self) -> None:
        with mock.patch.object(qc, "find_ffmpeg", return_value=None):
            out = qc.on_worker_process(self._data(self.encoded))
        self.assertEqual(out["file_in"], self.encoded)
        self.assertTrue(self._post()["run_default_file_copy"])

    def test_fail_raises_bitrate_shrinks_preset(self) -> None:
        write_presets(self.presets, [{"source_kbps": 6100, "kbps": 2000}, {"source_kbps": 12000, "kbps": 2500}])
        self.scores = [[85.0] * 100]
        qc.on_worker_process(self._data(self.encoded))
        self.assertEqual([p["kbps"] for p in read_presets(self.presets)], [2500, 2500])

    def test_pass_leaves_the_presets_alone(self) -> None:
        write_presets(self.presets, [{"source_kbps": 6100, "kbps": 2000}])
        self.scores = [[96.0] * 100]
        qc.on_worker_process(self._data(self.encoded))
        self.assertEqual(read_presets(self.presets), [{"source_kbps": 6100, "kbps": 2000}])

    def test_other_release_of_the_show_is_measured_separately(self) -> None:
        h = self._history()
        for _ in range(3):
            h.record_check(f"{GROUP}|12000", "/p", "first", 2000, verdict(True, comfortable=True))
        self.scores = [[96.0] * 100]
        qc.on_worker_process(self._data(self.encoded))  # 6000 kbps source: not the trusted 12000 one
        self.assertEqual(self.scores, [])  # it was measured

    def test_trusted_series_is_skipped(self) -> None:
        h = self._history()
        key = f"{GROUP}|6000"
        for _ in range(3):
            h.record_check(key, "/p", "first", 2000, verdict(True, comfortable=True))
        out = qc.on_worker_process(self._data(self.encoded))  # self.scores empty: measuring would raise
        self.assertEqual(out["file_in"], self.encoded)
        e = h.get(key)
        assert e is not None
        self.assertEqual(e.since_check, 1)

    def test_postprocessor_without_state_does_nothing(self) -> None:
        post = self._post()
        self.assertTrue(post["run_default_file_copy"])


if __name__ == "__main__":
    unittest.main()


class AlignmentTest(unittest.TestCase):
    """Each file is seeked on its own, so a sample can land a frame apart."""

    def test_offset_zero_has_no_trim(self) -> None:
        graph = qc.vmaf_command("f", "/r", "/d", 0.0, 10.0, 1920, 1080, "/x.json", 1)[-7]
        self.assertNotIn("trim", graph)

    def test_positive_offset_trims_the_reference(self) -> None:
        cmd = qc.vmaf_command("f", "/r", "/d", 0.0, 10.0, 1920, 1080, "/x.json", 1, 2)
        dis, ref = cmd[cmd.index("-lavfi") + 1].split(";")[:2]
        self.assertIn("trim=start_frame=2", ref)
        self.assertNotIn("trim", dis)

    def test_negative_offset_trims_the_distorted(self) -> None:
        cmd = qc.vmaf_command("f", "/r", "/d", 0.0, 10.0, 1920, 1080, "/x.json", 1, -1)
        dis, ref = cmd[cmd.index("-lavfi") + 1].split(";")[:2]
        self.assertIn("trim=start_frame=1", dis)
        self.assertNotIn("trim", ref)

    def test_offsets_nearest_first(self) -> None:
        self.assertEqual(qc.align_offsets(2), [1, -1, 2, -2])
        self.assertEqual(qc.align_offsets(0), [])

    def test_setting_is_bounded(self) -> None:
        self.assertEqual(config().align_frames, 2)
        self.assertEqual(config(align_frames=-3).align_frames, 0)
        self.assertEqual(config(align_frames=50).align_frames, 5)

    def _measure(self, by_offset: Dict[int, float], **cfg: Any) -> Any:
        calls: List[int] = []

        def score(ffmpeg: str, reference: str, distorted: str, start: float, ref_info: qc.MediaInfo,
                  c: qc.Config, offset: int, log_path: str) -> Any:
            calls.append(offset)
            return [by_offset.get(offset, 30.0)] * 10, ""

        log: List[str] = []
        with mock.patch.object(qc, "_score_sample", side_effect=score):
            scores = qc.measure("ffmpeg", "/r", "/d", media(), config(sample_count=1, **cfg), log)
        return scores, calls, log

    def test_low_sample_is_lined_up(self) -> None:
        scores, calls, log = self._measure({0: 79.0, 1: 95.0})
        self.assertEqual(scores, [95.0] * 10)
        self.assertEqual(calls, [0, 1, -1, 2, -2])
        self.assertTrue(any("lined up +1" in line for line in log))

    def test_good_sample_is_not_searched(self) -> None:
        scores, calls, _ = self._measure({0: 95.0})
        self.assertEqual(scores, [95.0] * 10)
        self.assertEqual(calls, [0])

    def test_a_truly_bad_sample_stays_bad(self) -> None:
        scores, calls, log = self._measure({0: 79.0})
        self.assertEqual(scores, [79.0] * 10)
        self.assertEqual(len(calls), 5)
        self.assertFalse(any("lined up" in line for line in log))

    def test_search_off(self) -> None:
        scores, calls, _ = self._measure({0: 79.0, 1: 95.0}, align_frames=0)
        self.assertEqual(scores, [79.0] * 10)
        self.assertEqual(calls, [0])
