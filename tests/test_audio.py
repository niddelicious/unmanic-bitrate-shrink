"""Audio re-encode and the whole-file ceiling (issue #4): what is re-encoded, what is
copied, which files get queued for their audio alone, and which must not."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from typing import Any, Dict, List, Optional, Sequence
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
# Keep skipped.db (and any other profile file) out of the source tree.
os.environ.setdefault("BITRATE_SHRINK_PROFILE", tempfile.mkdtemp(prefix="bitrate-shrink-test-"))
sys.path.insert(0, os.path.join(HERE, "..", "source", "bitrate_shrink"))
sys.path.insert(0, os.path.join(HERE, "..", "source"))

import plugin as bs  # noqa: E402
from quality_check import plugin as qc  # noqa: E402

HOUR = 3600.0


def config(**overrides: Any) -> bs.Config:
    raw: Dict[str, Any] = dict(bs.DEFAULTS)
    raw.update(overrides)
    return bs.Config.from_mapping(raw)


def track(codec: str, channels: int, kbps: float, profile: str = "") -> bs.AudioTrack:
    return bs.AudioTrack(codec=codec, profile=profile, channels=channels, bps=kbps * 1000)


def media(video_kbps: float, tracks: Sequence[bs.AudioTrack], width: int = 1920, height: int = 1080,
          other_kbps: float = 0.0) -> bs.VideoInfo:
    audio_bps = sum(t.bps or 64_000.0 * (t.channels or 2) for t in tracks)
    total = video_kbps * 1000 + audio_bps + other_kbps * 1000
    return bs.VideoInfo(codec="h264", pix_fmt="yuv420p", width=width, height=height, duration=HOUR,
                        size=total * HOUR / 8, total_bps=total, audio_bps=audio_bps,
                        video_bps=video_kbps * 1000, bitrate_source="test", audio=tuple(tracks))


class LosslessTest(unittest.TestCase):
    def test_lossless_codecs(self) -> None:
        for t in (track("truehd", 8, 4000), track("flac", 2, 900), track("pcm_s24le", 2, 2304),
                  track("alac", 2, 800), track("dts", 6, 3500, "DTS-HD MA"),
                  track("dts", 8, 4000, "DTS-HD MA + DTS:X")):
            self.assertTrue(t.lossless, t)

    def test_lossy_codecs_are_not_lossless(self) -> None:
        for t in (track("dts", 6, 1509, "DTS"), track("dts", 6, 1509, "DTS-HD HRA"), track("eac3", 6, 640),
                  track("ac3", 6, 448), track("aac", 2, 256), track("opus", 2, 128), track("mp3", 2, 320)):
            self.assertFalse(t.lossless, t)


class PlanTest(unittest.TestCase):
    def test_stereo_above_target_goes_to_aac_192(self) -> None:
        a = bs.plan_audio_track(track("aac", 2, 320), config())
        self.assertEqual((a.codec, a.kbps, a.channels), ("aac", 192, 0))

    def test_surround_above_target_goes_to_eac3_384_keeping_channels(self) -> None:
        a = bs.plan_audio_track(track("ac3", 6, 640), config())
        self.assertEqual((a.codec, a.kbps, a.channels), ("eac3", 384, 0))

    def test_mono_counts_as_stereo(self) -> None:
        self.assertEqual(bs.plan_audio_track(track("ac3", 1, 256), config()).codec, "aac")

    def test_tracks_at_or_below_target_are_copied(self) -> None:
        for t in (track("aac", 2, 192), track("aac", 2, 128), track("eac3", 6, 384), track("eac3", 6, 256)):
            self.assertTrue(bs.plan_audio_track(t, config()).copy, t)

    def test_a_track_just_over_its_target_is_still_copied(self) -> None:
        self.assertTrue(bs.plan_audio_track(track("aac", 2, 200), config()).copy)   # within 10%
        self.assertFalse(bs.plan_audio_track(track("aac", 2, 212), config()).copy)  # 192 * 1.1 = 211.2

    def test_lossless_is_always_re_encoded(self) -> None:
        a = bs.plan_audio_track(track("flac", 2, 150), config())  # even below the target
        self.assertEqual((a.codec, a.kbps), ("aac", 192))
        b = bs.plan_audio_track(track("dts", 6, 0, "DTS-HD MA"), config())  # even without a bitrate
        self.assertEqual((b.codec, b.kbps), ("eac3", 384))

    def test_7_1_folds_to_5_1_for_eac3(self) -> None:
        a = bs.plan_audio_track(track("truehd", 8, 4000), config())
        self.assertEqual((a.codec, a.kbps, a.channels), ("eac3", 384, 6))

    def test_5_1_is_not_folded(self) -> None:
        self.assertEqual(bs.plan_audio_track(track("truehd", 6, 3000), config()).channels, 0)

    def test_unknown_lossy_bitrate_is_copied(self) -> None:
        self.assertTrue(bs.plan_audio_track(track("ac3", 6, 0), config()).copy)

    def test_option_off_copies_everything_even_lossless(self) -> None:
        cfg = config(audio_reencode=False)
        for t in (track("truehd", 8, 4000), track("ac3", 6, 640), track("aac", 2, 320)):
            self.assertTrue(bs.plan_audio_track(t, cfg).copy, t)

    def test_targets_are_settings(self) -> None:
        cfg = config(audio_kbps_stereo=160, audio_kbps_surround=448)
        self.assertEqual(bs.plan_audio_track(track("aac", 2, 192), cfg).kbps, 160)
        self.assertTrue(bs.plan_audio_track(track("ac3", 6, 448), cfg).copy)


class CeilingTest(unittest.TestCase):
    def test_ceiling_by_channel_count(self) -> None:
        cfg = config()
        self.assertEqual(bs.file_ceiling_kbps(media(2000, [track("aac", 2, 128)]), cfg, 2000), 2192)
        self.assertEqual(bs.file_ceiling_kbps(media(2000, [track("eac3", 6, 384)]), cfg, 2000), 2384)
        # the widest track decides: a stereo commentary does not lower a 5.1 film's ceiling
        both = media(2000, [track("eac3", 6, 384), track("aac", 2, 96)])
        self.assertEqual(bs.file_ceiling_kbps(both, cfg, 2000), 2384)

    def test_ceiling_is_about_1_gb_per_hour(self) -> None:
        cfg = config()
        stereo = bs.file_ceiling_kbps(media(2000, [track("aac", 2, 128)]), cfg, 2000) * 1000 * HOUR / 8 / 1e9
        surround = bs.file_ceiling_kbps(media(2000, [track("eac3", 6, 384)]), cfg, 2000) * 1000 * HOUR / 8 / 1e9
        self.assertAlmostEqual(stereo, 0.99, places=2)
        self.assertAlmostEqual(surround, 1.07, places=2)

    def test_without_audio_the_ceiling_is_the_video_target(self) -> None:
        self.assertEqual(bs.file_ceiling_kbps(media(2000, []), config(), 2000), 2000)


class DecideTest(unittest.TestCase):
    def test_fine_video_with_a_huge_audio_track_is_queued_for_its_audio(self) -> None:
        d = bs.decide(media(2400, [track("dts", 6, 1509, "DTS")]), config())
        self.assertTrue(d.process)
        self.assertFalse(d.encode_video)
        self.assertIn("audio", d.reason)

    def test_lossless_audio_with_fine_video_is_queued(self) -> None:
        d = bs.decide(media(2000, [track("truehd", 8, 4000)]), config())
        self.assertTrue(d.process)
        self.assertFalse(d.encode_video)

    def test_a_file_within_the_ceiling_is_not_queued(self) -> None:
        d = bs.decide(media(2000, [track("aac", 2, 128)]), config())
        self.assertFalse(d.process)
        self.assertIn("within 2192", d.reason)

    def test_too_small_an_audio_saving_is_not_queued(self) -> None:
        # 2500 + 448 = 2948 kbps is above 2384, but E-AC3 384 only saves ~2%
        d = bs.decide(media(2500, [track("ac3", 6, 448)]), config())
        self.assertFalse(d.process)
        self.assertIn("saves only", d.reason)

    def test_above_the_ceiling_with_nothing_to_re_encode_is_not_queued(self) -> None:
        d = bs.decide(media(2500, [track("eac3", 6, 384), track("aac", 2, 192)]), config())
        self.assertFalse(d.process)
        self.assertIn("no audio track", d.reason)

    def test_option_off_keeps_the_old_video_only_rule(self) -> None:
        self.assertFalse(bs.decide(media(2400, [track("truehd", 8, 4000)]), config(audio_reencode=False)).process)

    def test_big_video_still_re_encodes_the_video(self) -> None:
        d = bs.decide(media(5000, [track("dts", 6, 1509, "DTS")]), config())
        self.assertTrue(d.process)
        self.assertTrue(d.encode_video)

    def test_4k_stays_skipped_whatever_the_audio(self) -> None:
        self.assertFalse(bs.decide(media(5000, [track("truehd", 8, 4000)], 3840, 2160), config()).process)

    def test_estimated_new_bitrate(self) -> None:
        info = media(2400, [track("dts", 6, 1509, "DTS"), track("aac", 2, 128)], other_kbps=50)
        plan = bs.plan_audio(info.audio, config())
        self.assertAlmostEqual(bs.estimated_new_bps(info, 0, plan) / 1000, 2400 + 384 + 128 + 50)
        self.assertAlmostEqual(bs.estimated_new_bps(info, 2000, plan) / 1000, 2000 + 384 + 128 + 50)


class AnalyseTest(unittest.TestCase):
    def raw(self, audio: List[Dict[str, Any]], total_kbps: int = 4000) -> Dict[str, Any]:
        streams: List[Dict[str, Any]] = [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
                                          "bit_rate": "2000000"}]
        return {"format": {"duration": "3600", "size": str(total_kbps * 1000 * 3600 // 8),
                           "bit_rate": str(total_kbps * 1000)}, "streams": streams + audio}

    def test_reads_every_audio_track(self) -> None:
        info = bs.analyse(self.raw([
            {"codec_type": "audio", "codec_name": "dts", "profile": "DTS-HD MA", "channels": 8},
            {"codec_type": "audio", "codec_name": "aac", "channels": 2, "tags": {"BPS": "128000"}},
        ]))
        assert info is not None
        self.assertEqual([(t.codec, t.channels, t.bps) for t in info.audio], [("dts", 8, 0.0), ("aac", 2, 128000.0)])
        self.assertTrue(info.audio[0].lossless)
        self.assertTrue(info.surround)

    def test_an_impossible_audio_tag_counts_as_unknown(self) -> None:
        info = bs.analyse(self.raw([{"codec_type": "audio", "codec_name": "ac3", "channels": 6,
                                     "tags": {"BPS": "99000000"}}]))
        assert info is not None
        self.assertEqual(info.audio[0].bps, 0.0)

    def test_no_audio(self) -> None:
        info = bs.analyse(self.raw([]))
        assert info is not None
        self.assertEqual(info.audio, ())
        self.assertFalse(info.surround)


class CommandTest(unittest.TestCase):
    def test_re_encoded_tracks_get_their_codec_and_bitrate(self) -> None:
        plan = [bs.AudioAction("copy"), bs.AudioAction("eac3", 384, 6), bs.AudioAction("aac", 192)]
        cmd = bs.build_command("/in.mkv", "/out.mkv", config(), 2000, None, plan)
        joined = " ".join(cmd)
        self.assertIn("-c:a:1 eac3 -b:a:1 384k -ac:a:1 6", joined)
        self.assertIn("-c:a:2 aac -b:a:2 192k", joined)
        self.assertNotIn("-c:a:0", joined)
        self.assertNotIn("-ac:a:2", joined)
        self.assertIn("-metadata:s:a:1", cmd)
        self.assertNotIn("-metadata:s:a:0", cmd)
        self.assertLess(cmd.index("copy"), cmd.index("-c:a:1"))  # per-track codecs override the -c copy

    def test_audio_only_job_copies_the_video(self) -> None:
        cmd = bs.build_command("/in.mkv", "/out.mkv", config(), 0, None, [bs.AudioAction("aac", 192)])
        self.assertNotIn("hevc_nvenc", cmd)
        self.assertNotIn("-c:v:0", cmd)
        self.assertNotIn("-hwaccel", cmd)
        self.assertNotIn("-metadata:s:v:0", cmd)
        self.assertIn("-c:a:0", cmd)

    def test_audio_only_mp4_keeps_the_video_tag(self) -> None:
        cmd = bs.build_command("/in.mp4", "/out.mp4", config(), 0, None, [bs.AudioAction("aac", 192)])
        self.assertNotIn("hvc1", cmd)
        self.assertIn("+faststart+use_metadata_tags", cmd)

    def test_all_copied_audio_adds_nothing(self) -> None:
        plain = bs.build_command("/in.mkv", "/out.mkv", config(), 2000)
        self.assertEqual(bs.build_command("/in.mkv", "/out.mkv", config(), 2000, None, [bs.AudioAction("copy")]), plain)
        self.assertFalse(any(a.startswith("-c:a") for a in plain))


class RenameTest(unittest.TestCase):
    def test_copied_video_keeps_its_codec_in_the_name(self) -> None:
        self.assertEqual(bs.copied_codec_tag("h264"), "h264")
        self.assertEqual(bs.copied_codec_tag("hevc"), "h265")
        self.assertEqual(bs.simple_name("/tv/Show.S01E02.1080p.WEB.H264-GRP.mkv", "hevc_nvenc", "1080p", "h264"),
                         "/tv/Show.S01E02.1080p.h264.mkv")

    def test_unknown_copied_codec_is_not_named(self) -> None:
        self.assertIsNone(bs.copied_codec_tag("mpeg2video"))


class StateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [mock.patch.object(bs, "_converted_file",
                                          return_value=os.path.join(self.tmp.name, "converted.json")),
                        mock.patch.object(bs, "_state_file",
                                          return_value=os.path.join(self.tmp.name, "rejected.json"))]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _file(self, name: str, size: int) -> str:
        path = os.path.join(self.tmp.name, name)
        with open(path, "wb") as f:
            f.write(b"x" * size)
        return path


def ffprobe(video_kbps: int, audio: List[Dict[str, Any]], tags: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    audio_kbps = sum(int(a.get("bit_rate", 0)) for a in audio) // 1000
    total = (video_kbps + audio_kbps) * 1000
    fmt: Dict[str, Any] = {"duration": "3600", "size": str(total * 3600 // 8), "bit_rate": str(total)}
    if tags:
        fmt["tags"] = tags
    return {"format": fmt, "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
                                        "bit_rate": str(video_kbps * 1000)}, *audio]}


def tag_of(cmd: List[str]) -> Dict[str, Any]:
    value = next(a for a in cmd if a.startswith(bs.OUTPUT_TAG + "="))
    parsed: Dict[str, Any] = json.loads(value.split("=", 1)[1])
    return parsed


DTS = {"codec_type": "audio", "codec_name": "dts", "profile": "DTS", "channels": 6, "bit_rate": "1509000"}


class WorkerTest(StateTest):
    def test_audio_only_job(self) -> None:
        path = self._file("Show S01E01 1080p WEB h264.mkv", 100)
        data: Dict[str, Any] = {"file_in": path, "file_out": os.path.join(self.tmp.name, "out.mkv")}
        with mock.patch.object(bs, "load_config", return_value=config(skip_hardlinked=False)), \
                mock.patch.object(bs, "probe", return_value=ffprobe(2400, [DTS])), \
                mock.patch.object(bs, "choose_bitrate") as choose:
            out = bs.on_worker_process(data)
        choose.assert_not_called()  # no VMAF probe: the video is not encoded
        cmd: List[str] = out["exec_command"]
        self.assertNotIn("hevc_nvenc", cmd)
        self.assertIn("eac3", cmd)
        tag = tag_of(cmd)
        self.assertEqual((tag["video"], tag["kbps"], tag["audio"]), ("copy", 0, ["eac3 384"]))

    def test_video_job_re_encodes_the_audio_too(self) -> None:
        path = self._file("Show S01E02 1080p WEB h264.mkv", 100)
        data: Dict[str, Any] = {"file_in": path, "file_out": os.path.join(self.tmp.name, "out.mkv")}
        with mock.patch.object(bs, "load_config", return_value=config(skip_hardlinked=False)), \
                mock.patch.object(bs, "probe", return_value=ffprobe(6000, [DTS])), \
                mock.patch.object(bs, "choose_bitrate", return_value=bs.Choice(1600, "preset")):
            out = bs.on_worker_process(data)
        cmd: List[str] = out["exec_command"]
        self.assertIn("hevc_nvenc", cmd)
        self.assertIn("eac3", cmd)
        tag = tag_of(cmd)
        self.assertNotIn("video", tag)
        self.assertEqual((tag["kbps"], tag["audio"]), (1600, ["eac3 384"]))

    def test_nothing_to_do_gives_no_job(self) -> None:
        path = self._file("Show S01E03 1080p WEB h264.mkv", 100)
        aac = {"codec_type": "audio", "codec_name": "aac", "channels": 2, "bit_rate": "128000"}
        data: Dict[str, Any] = {"file_in": path, "file_out": os.path.join(self.tmp.name, "out.mkv")}
        with mock.patch.object(bs, "load_config", return_value=config(skip_hardlinked=False)), \
                mock.patch.object(bs, "probe", return_value=ffprobe(2000, [aac])):
            out = bs.on_worker_process(data)
        self.assertEqual(out["exec_command"], [])

    def test_postprocessor_keeps_the_copied_codec_in_the_name(self) -> None:
        source = self._file("Show S01E04 1080p WEB H264-GRP.mkv", 1000)
        cache = self._file("cache.mkv", 600)
        tag = json.dumps({"plugin": "bitrate_shrink 0.12.0", "kbps": 0, "video": "copy"})
        data: Dict[str, Any] = {"source_data": {"abspath": source}, "file_in": cache, "file_out": source,
                                "copy_file": False, "run_default_file_copy": True, "remove_source_file": False}
        with mock.patch.object(bs, "load_config", return_value=config(skip_hardlinked=False)), \
                mock.patch.object(bs, "probe", return_value=ffprobe(2400, [], {"BITRATE_SHRINK": tag})):
            out = bs.on_postprocessor_file_movement(data)
        self.assertEqual(os.path.basename(out["file_out"]), "Show S01E04 1080p h264.mkv")


class QualityCheckTest(unittest.TestCase):
    def raw(self, tag: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        return {"format": {"tags": {"BITRATE_SHRINK": json.dumps(tag)} if tag is not None else {}}, "streams": []}

    def test_audio_only_output_is_recognised(self) -> None:
        self.assertTrue(qc.video_copied(self.raw({"kbps": 0, "video": "copy"})))

    def test_video_encodes_are_still_checked(self) -> None:
        self.assertFalse(qc.video_copied(self.raw({"kbps": 2000})))
        self.assertFalse(qc.video_copied(self.raw(None)))
        self.assertFalse(qc.video_copied({"format": {"tags": {"BITRATE_SHRINK": "not json"}}}))
        self.assertFalse(qc.video_copied(None))


if __name__ == "__main__":
    unittest.main()
