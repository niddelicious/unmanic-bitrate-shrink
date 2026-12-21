"""Bitrate Shrink's VMAF probe: the ladder, the search, the per-show memory and the worker."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

# Keep skipped.db (and any other profile file) out of the source tree.
os.environ.setdefault("BITRATE_SHRINK_PROFILE", tempfile.mkdtemp(prefix="bitrate-shrink-test-"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "source", "bitrate_shrink"))

import plugin as bs  # noqa: E402

EPISODE = "/library/tv/Show/Season 01/Show - S01E01.mkv"


def config(**overrides: Any) -> bs.Config:
    raw: Dict[str, Any] = dict(bs.DEFAULTS)
    raw.update(overrides)
    return bs.Config.from_mapping(raw)


def video(video_kbps: float = 6000, width: int = 1920, height: int = 1080, duration: float = 2400.0,
          fps: float = 23.976, codec: str = "h264", pix_fmt: str = "yuv420p") -> bs.VideoInfo:
    return bs.VideoInfo(codec=codec, pix_fmt=pix_fmt, width=width, height=height, duration=duration,
                        size=video_kbps * 1000 * duration / 8, total_bps=video_kbps * 1000, audio_bps=0.0,
                        video_bps=video_kbps * 1000, bitrate_source="test", fps=fps)


def score(passed: bool) -> bs.Score:
    return bs.Score(passed, 95.0 if passed else 88.0, 90.0 if passed else 70.0, 1440)


class SettingsTest(unittest.TestCase):
    def test_probe_on_by_default_with_spec_limits(self) -> None:
        cfg = config()
        self.assertTrue(cfg.vmaf_probe)
        self.assertEqual((cfg.vmaf_min_mean, cfg.vmaf_min_p5), (92, 85))
        self.assertEqual(cfg.probe_ladder, (50, 65, 80, 100, 125))

    def test_ladder_setting_is_parsed_and_sorted(self) -> None:
        self.assertEqual(bs.parse_ladder("100, 50;80,80"), (50, 80, 100))

    def test_bad_ladder_falls_back(self) -> None:
        self.assertEqual(bs.parse_ladder("abc"), (50, 65, 80, 100, 125))
        self.assertEqual(bs.parse_ladder("0,-5,9000"), (50, 65, 80, 100, 125))


class LadderTest(unittest.TestCase):
    def test_percentages_of_the_target(self) -> None:
        self.assertEqual(bs.ladder(config(), video(8000), 2000), [1000, 1300, 1600, 2000, 2500])

    def test_rungs_that_save_too_little_are_dropped(self) -> None:
        # source 2700 kbps, 20% saving -> at most 2160 kbps
        self.assertEqual(bs.ladder(config(), video(2700), 2000), [1000, 1300, 1600, 2000])

    def test_nothing_left_for_a_lean_source(self) -> None:
        self.assertEqual(bs.ladder(config(), video(1000), 2000), [])

    def test_ceiling_is_150_percent_of_target_by_default(self) -> None:
        self.assertEqual(config().ceiling_for(2000), 3000)
        self.assertEqual(config().ceiling_for(1200), 1800)
        self.assertEqual(config(max_percent_of_target=50).ceiling_for(2000), 2000)  # never below the target

    def test_rungs_above_the_ceiling_are_dropped(self) -> None:
        cfg = config(probe_ladder="50,100,150,200", max_percent_of_target=150)
        self.assertEqual(bs.ladder(cfg, video(20000), 2000), [1000, 2000, 3000])
        self.assertNotIn(4000, bs.ladder(cfg, video(20000), 2000))


class SearchTest(unittest.TestCase):
    RUNGS = [1000, 1300, 1600, 2000, 2500]

    def _search(self, threshold: int) -> tuple[Optional[int], List[int]]:
        tried: List[int] = []

        def passes(kbps: int) -> bool:
            tried.append(kbps)
            return kbps >= threshold

        return bs.cheapest_passing(self.RUNGS, passes), tried

    def test_finds_the_cheapest_pass(self) -> None:
        for threshold, expected in ((900, 1000), (1300, 1300), (1601, 2000), (2500, 2500)):
            best, tried = self._search(threshold)
            self.assertEqual(best, expected)
            self.assertLessEqual(len(tried), 3)  # binary search, not a walk up the ladder

    def test_none_when_nothing_passes(self) -> None:
        best, tried = self._search(9999)
        self.assertIsNone(best)
        self.assertNotIn(1000, tried)  # no point trying lower once higher failed

    def test_empty_ladder(self) -> None:
        self.assertIsNone(bs.cheapest_passing([], lambda k: True))


class ScoringTest(unittest.TestCase):
    def test_judge(self) -> None:
        self.assertTrue(bs.judge([96.0] * 100, config()).passed)
        self.assertFalse(bs.judge([91.5] * 100, config()).passed)
        self.assertTrue(bs.judge([92.66] * 100, config()).passed)  # The Daily Show's narrow 2026-12-14 fail at 93
        self.assertFalse(bs.judge([92.66] * 100, config(vmaf_min_mean=93)).passed)
        self.assertFalse(bs.judge([97.0] * 90 + [70.0] * 10, config()).passed)  # good mean, bad tail
        self.assertFalse(bs.judge([], config()).passed)

    def test_parse_vmaf_log(self) -> None:
        log = json.dumps({"frames": [{"metrics": {"vmaf": 95.5}}, {"metrics": {"vmaf": 101}}, {"metrics": {}}]})
        self.assertEqual(bs.parse_vmaf_log(log), [95.5, 100.0])
        self.assertEqual(bs.parse_vmaf_log("garbage"), [])

    def test_samples_spread_and_short_files(self) -> None:
        starts = bs.sample_starts(2400, 6, 10)
        self.assertEqual(len(starts), 6)
        self.assertGreaterEqual(starts[0], 120)
        self.assertLessEqual(starts[-1] + 10, 2280)
        self.assertEqual(bs.sample_starts(5, 6, 10), [0.0])
        self.assertEqual(bs.sample_starts(0, 6, 10), [])

    def test_sample_encode_matches_full_encode(self) -> None:
        cfg = config()
        cmd = bs.sample_encode_command("/in.mkv", "/tmp/s.mkv", cfg, 1600, 300.0)
        full = bs.build_command("/in.mkv", "/out.mkv", cfg, 1600)
        for arg in bs.video_codec_args(cfg, 1600):
            self.assertIn(arg, full)
            self.assertIn(arg, cmd)
        self.assertLess(cmd.index("-ss"), cmd.index("-i"))  # fast input seek
        self.assertIn("-an", cmd)
        self.assertNotIn("0:a?", cmd)
        self.assertEqual(cmd[-1], "/tmp/s.mkv")

    def test_vmaf_command_seeks_only_the_reference(self) -> None:
        cmd = bs.vmaf_command("ffmpeg", "/orig.mkv", 300.0, 10.0, "/s.mkv", 1920, 1080, "/l.json", 2)
        self.assertEqual([cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"], ["/s.mkv", "/orig.mkv"])
        self.assertEqual(cmd.count("-ss"), 1)
        self.assertGreater(cmd.index("-ss"), cmd.index("/s.mkv"))


class FrameRateTest(unittest.TestCase):
    def test_parses_fractions(self) -> None:
        self.assertAlmostEqual(bs.frame_rate({"avg_frame_rate": "24000/1001"}), 23.976, places=3)
        self.assertEqual(bs.frame_rate({"avg_frame_rate": "0/0", "r_frame_rate": "50/1"}), 50)

    def test_unknown(self) -> None:
        self.assertEqual(bs.frame_rate({}), 0.0)
        self.assertEqual(bs.frame_rate({"avg_frame_rate": "abc"}), 0.0)


class ReleaseGroupTest(unittest.TestCase):
    def test_same_kind_of_release_shares_a_group(self) -> None:
        cfg = config()
        group = bs.release_group(EPISODE, video(6000, fps=23.976), cfg)
        self.assertEqual(group, "Show|h264|1080|24fps|8bit|hevc_nvenc")
        # bitrate is not part of the group: it is matched with a tolerance
        self.assertEqual(group, bs.release_group("/library/tv/Show/Season 02/x.mkv", video(15000, fps=24), cfg))

    def test_other_shows_codecs_tiers_rates_depths_and_encoders_differ(self) -> None:
        cfg = config()
        group = bs.release_group(EPISODE, video(6000), cfg)
        self.assertNotEqual(group, bs.release_group("/library/tv/Other/Season 01/x.mkv", video(6000), cfg))
        self.assertNotEqual(group, bs.release_group(EPISODE, video(6000, codec="mpeg2video"), cfg))
        self.assertNotEqual(group, bs.release_group(EPISODE, video(6000, 1280, 720), cfg))
        self.assertNotEqual(group, bs.release_group(EPISODE, video(6000, fps=59.94), cfg))
        self.assertNotEqual(group, bs.release_group(EPISODE, video(6000, pix_fmt="yuv420p10le"), cfg))
        self.assertNotEqual(group, bs.release_group(EPISODE, video(6000), config(encoder="libx265")))


class MemoryTest(unittest.TestCase):
    G = "Show|h264|1080|24fps|8bit|hevc_nvenc"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.memory = bs.Memory(os.path.join(self.tmp.name, bs.MEMORY_FILE))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_round_trip(self) -> None:
        cfg = config()
        self.assertIsNone(self.memory.find(self.G, 3500, cfg, 2000))
        self.memory.add(self.G, 3500, 1300, cfg, 2000, score(True))
        preset = self.memory.find(self.G, 3500, cfg, 2000)
        assert preset is not None
        self.assertEqual((preset.source_kbps, preset.kbps, preset.episodes), (3500, 1300, 1))
        self.memory.used(self.G, preset)
        again = self.memory.find(self.G, 3500, cfg, 2000)
        assert again is not None
        self.assertEqual(again.episodes, 2)

    def test_reused_within_ten_percent(self) -> None:
        cfg = config()
        self.memory.add(self.G, 3500, 1300, cfg, 2000, score(True))
        for kbps in (3150, 3400, 3850):
            self.assertIsNotNone(self.memory.find(self.G, kbps, cfg, 2000), kbps)

    def test_not_reused_further_off(self) -> None:
        cfg = config()
        self.memory.add(self.G, 3500, 1300, cfg, 2000, score(True))
        for kbps in (3100, 3900, 8000):
            self.assertIsNone(self.memory.find(self.G, kbps, cfg, 2000), kbps)
        self.assertIsNone(self.memory.find("Other|h264|1080|24fps|8bit|hevc_nvenc", 3500, cfg, 2000))

    def test_tolerance_is_a_setting(self) -> None:
        self.memory.add(self.G, 3500, 1300, config(), 2000, score(True))
        self.assertIsNotNone(self.memory.find(self.G, 4300, config(preset_tolerance_percent=25), 2000))
        self.assertIsNone(self.memory.find(self.G, 3600, config(preset_tolerance_percent=0), 2000))

    def test_several_presets_per_show_closest_wins(self) -> None:
        cfg = config()
        self.memory.add(self.G, 3500, 1300, cfg, 2000, score(True))
        self.memory.add(self.G, 8000, 2000, cfg, 2000, score(True))
        self.memory.add(self.G, 12000, 2500, cfg, 2000, score(True))
        presets = self.memory.presets(self.G)
        self.assertEqual([p.source_kbps for p in presets], [3500, 8000, 12000])  # added, never replaced
        found = self.memory.find(self.G, 7700, cfg, 2000)
        assert found is not None
        self.assertEqual(found.kbps, 2000)
        found = self.memory.find(self.G, 3600, cfg, 2000)
        assert found is not None
        self.assertEqual(found.kbps, 1300)

    def test_presets_from_other_settings_are_kept(self) -> None:
        self.memory.add(self.G, 3500, 1300, config(), 2000, score(True))
        self.memory.add(self.G, 3500, 1600, config(vmaf_min_mean=95), 2000, score(True))
        self.assertEqual(len(self.memory.presets(self.G)), 2)
        old = self.memory.find(self.G, 3500, config(), 2000)  # switching back finds the old one again
        assert old is not None
        self.assertEqual(old.kbps, 1300)

    def test_changed_limits_or_target_probe_again(self) -> None:
        self.memory.add(self.G, 3500, 1300, config(), 2000, score(True))
        self.assertIsNone(self.memory.find(self.G, 3500, config(vmaf_min_mean=95), 2000))
        self.assertIsNone(self.memory.find(self.G, 3500, config(), 2400))

    def test_corrupt_or_old_format_file_is_empty_memory(self) -> None:
        for content in ("{not json", json.dumps({self.G: {"kbps": 1300}}), "[1, 2]"):
            with open(self.memory.path, "w", encoding="utf-8") as f:
                f.write(content)
            self.assertIsNone(self.memory.find(self.G, 3500, config(), 2000))
        self.memory.add(self.G, 3500, 1600, config(), 2000, None)  # and it recovers
        self.assertIsNotNone(self.memory.find(self.G, 3500, config(), 2000))


class ChooseBitrateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.probed: List[int] = []
        self.threshold = 1300

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _score(self, ffmpeg: str, file_in: str, info: bs.VideoInfo, cfg: bs.Config, kbps: int,
               work_dir: str, log: Optional[List[str]] = None) -> bs.Score:
        self.probed.append(kbps)
        return score(kbps >= self.threshold)

    def _choose(self, cfg: Optional[bs.Config] = None, ffmpeg: Optional[str] = "ffmpeg",
                info: Optional[bs.VideoInfo] = None) -> bs.Choice:
        with mock.patch.object(bs, "find_ffmpeg", return_value=ffmpeg), \
                mock.patch.object(bs, "score_bitrate", side_effect=self._score):
            return bs.choose_bitrate(EPISODE, info or video(6000), cfg or config(), 2000, self.tmp.name,
                                     base=self.tmp.name)

    def test_probe_picks_the_cheapest_pass(self) -> None:
        choice = self._choose()
        self.assertEqual(choice.kbps, 1300)
        self.assertIn(1300, self.probed)

    def test_next_episode_reuses_it_without_probing(self) -> None:
        self._choose()
        self.probed.clear()
        self.threshold = 99999  # would fail everything if probed again
        self.assertEqual(self._choose(info=video(6400)).kbps, 1300)  # within 10%
        self.assertEqual(self.probed, [])

    def test_a_different_release_of_the_show_gets_its_own_preset(self) -> None:
        self._choose()  # 6000 kbps source -> 1300
        self.probed.clear()
        self.threshold = 1600
        self.assertEqual(self._choose(info=video(12000)).kbps, 1600)  # far off: probed
        self.assertNotEqual(self.probed, [])
        self.probed.clear()
        self.assertEqual(self._choose(info=video(6000, fps=50)).kbps, 1600)  # other frame rate: probed
        self.assertNotEqual(self.probed, [])
        self.probed.clear()
        self.assertEqual(self._choose(info=video(5800)).kbps, 1300)  # the first one still holds
        self.assertEqual(self.probed, [])

    def test_a_preset_above_the_ceiling_is_capped(self) -> None:
        # The Daily Show's preset was raised to 3272 by Quality Check <= 0.2.3.
        memory = bs.Memory(os.path.join(self.tmp.name, bs.MEMORY_FILE))
        cfg = config()
        group = bs.release_group(EPISODE, video(6000), cfg)
        memory.add(group, 6000, 3272, cfg, 2000, None)
        choice = self._choose()
        self.assertEqual(choice.kbps, 3000)
        self.assertIn("ceiling", choice.reason)
        self.assertEqual(self.probed, [])

    def test_a_preset_under_the_ceiling_is_used_as_is(self) -> None:
        memory = bs.Memory(os.path.join(self.tmp.name, bs.MEMORY_FILE))
        cfg = config()
        memory.add(bs.release_group(EPISODE, video(6000), cfg), 6000, 2500, cfg, 2000, None)
        self.assertEqual(self._choose().kbps, 2500)

    def test_probe_off_uses_the_target(self) -> None:
        self.assertEqual(self._choose(config(vmaf_probe=False)).kbps, 2000)
        self.assertEqual(self.probed, [])

    def test_no_libvmaf_uses_the_target_and_remembers_nothing(self) -> None:
        self.assertEqual(self._choose(ffmpeg=None).kbps, 2000)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, bs.MEMORY_FILE)))

    def test_nothing_passes_skips_and_is_remembered(self) -> None:
        self.threshold = 99999
        self.assertEqual(self._choose().kbps, 0)
        self.probed.clear()
        self.assertEqual(self._choose().kbps, 0)
        self.assertEqual(self.probed, [])

    def test_unscorable_samples_use_the_target_and_are_not_remembered(self) -> None:
        with mock.patch.object(bs, "find_ffmpeg", return_value="ffmpeg"), \
                mock.patch.object(bs, "score_bitrate", return_value=bs.Score(False, 0.0, 0.0, 0)):
            choice = bs.choose_bitrate(EPISODE, video(6000), config(), 2000, self.tmp.name, base=self.tmp.name)
        self.assertEqual(choice.kbps, 2000)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, bs.MEMORY_FILE)))

    def test_lean_source_skips_probing(self) -> None:
        self.assertEqual(self._choose(info=video(1200)).kbps, 2000)  # cap 960 kbps: below every rung
        self.assertEqual(self.probed, [])


class WorkerTest(unittest.TestCase):
    PROBE: Dict[str, Any] = {
        "format": {"duration": "2400", "bit_rate": "6000000", "size": str(6000 * 1000 * 2400 // 8)},
        "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080}],
    }

    def _run(self, choice: bs.Choice) -> Dict[str, Any]:
        with tempfile.TemporaryDirectory() as d:
            data: Dict[str, Any] = {"file_in": EPISODE, "original_file_path": EPISODE, "library_id": 1,
                                    "file_out": os.path.join(d, "ep-WORKING-1-1.mkv")}
            with mock.patch.object(bs, "probe", return_value=self.PROBE), \
                    mock.patch.object(bs, "link_count", return_value=1), \
                    mock.patch.object(bs, "choose_bitrate", return_value=choice):
                return bs.on_worker_process(data)

    def test_encodes_at_the_chosen_bitrate(self) -> None:
        out = self._run(bs.Choice(1300, "VMAF probe picked 1300 kbps"))
        self.assertIn("1300k", out["exec_command"])
        self.assertNotIn("2000k", out["exec_command"])

    def test_skips_when_nothing_passes(self) -> None:
        out = self._run(bs.Choice(0, "no bitrate passed"))
        self.assertEqual(out["exec_command"], [])


if __name__ == "__main__":
    unittest.main()


class ProbeWorkDirTest(unittest.TestCase):
    """Unmanic creates a task's cache folder only at its first command, after the probe."""

    @staticmethod
    def _fake_run(seen_dirs: List[str]) -> Any:
        def run(cmd: List[str], timeout: float) -> Any:
            if cmd[-1].endswith(".mkv"):  # sample encode: fails like ffmpeg when the folder is missing
                folder = os.path.dirname(cmd[-1])
                if not os.path.isdir(folder):
                    return False, f"Error opening output {cmd[-1]}: No such file or directory"
                seen_dirs.append(folder)
                open(cmd[-1], "wb").close()
                return True, ""
            distorted = cmd[cmd.index("-i") + 1]
            with open(distorted[:-4] + ".json", "w", encoding="utf-8") as f:
                json.dump({"frames": [{"metrics": {"vmaf": 96.0}} for _ in range(240)]}, f)
            return True, ""
        return run

    def test_missing_work_dir_is_created_and_samples_score(self) -> None:
        seen: List[str] = []
        with tempfile.TemporaryDirectory() as root:
            work = os.path.join(root, "unmanic_file_conversion-abc")
            with mock.patch.object(bs, "_run", side_effect=self._fake_run(seen)):
                result = bs.score_bitrate("ffmpeg", EPISODE, video(), config(), 1600, work)
            self.assertTrue(result.passed)
            self.assertEqual(result.frames, 240 * config().probe_samples)
            self.assertTrue(os.path.isdir(work))
            # samples went to a folder of their own, cleaned up afterwards
            self.assertTrue(seen)
            self.assertTrue(all(os.path.dirname(d) == work for d in seen))
            self.assertEqual(os.listdir(work), [])

    def test_failed_samples_score_no_frames_and_fail(self) -> None:
        log: List[str] = []
        with tempfile.TemporaryDirectory() as root:
            with mock.patch.object(bs, "_run", return_value=(False, "boom")):
                result = bs.score_bitrate("ffmpeg", EPISODE, video(), config(), 1600, root, log)
        self.assertFalse(result.passed)
        self.assertEqual(result.frames, 0)
        self.assertTrue(any("failed: boom" in line for line in log))
