"""Outputs of the flow are recorded (converted.json) and tagged, and never converted again."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
# Keep skipped.db (and any other profile file) out of the source tree.
os.environ.setdefault("BITRATE_SHRINK_PROFILE", tempfile.mkdtemp(prefix="bitrate-shrink-test-"))
sys.path.insert(0, os.path.join(HERE, "..", "source", "bitrate_shrink"))
sys.path.insert(0, os.path.join(HERE, "..", "source"))

import plugin as bs  # noqa: E402
from quality_check import plugin as qc  # noqa: E402

TAG = json.dumps({"plugin": "bitrate_shrink 0.9.0", "kbps": 2000, "encoder": "hevc_nvenc"})


def raw_with_tags(tags: Optional[Dict[str, str]]) -> Dict[str, Any]:
    fmt: Dict[str, Any] = {"duration": "2400"}
    if tags is not None:
        fmt["tags"] = tags
    return {"format": fmt, "streams": []}


def config(**overrides: Any) -> bs.Config:
    raw: Dict[str, Any] = dict(bs.DEFAULTS)
    raw.update(overrides)
    return bs.Config.from_mapping(raw)


class StateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(bs, "_converted_file",
                                       return_value=os.path.join(self.tmp.name, "converted.json"))
        self.patch.start()

    def tearDown(self) -> None:
        self.patch.stop()
        self.tmp.cleanup()


class OutputTagTest(unittest.TestCase):
    def test_reads_the_tag_whatever_its_case(self) -> None:
        self.assertEqual(bs.output_tag(raw_with_tags({"BITRATE_SHRINK": TAG}))["kbps"], 2000)  # type: ignore[index]
        self.assertEqual(bs.output_tag(raw_with_tags({"bitrate_shrink": TAG}))["kbps"], 2000)  # type: ignore[index]

    def test_a_tag_that_is_not_json_still_counts(self) -> None:
        self.assertEqual(bs.output_tag(raw_with_tags({"BITRATE_SHRINK": "old"})), {"tag": "old"})

    def test_untagged_files(self) -> None:
        self.assertIsNone(bs.output_tag(raw_with_tags({"ENCODER": "libebml", "TITLE": "x"})))
        self.assertIsNone(bs.output_tag(raw_with_tags(None)))
        self.assertIsNone(bs.output_tag(None))

    def test_bitrate_shrink_command_carries_the_tag(self) -> None:
        cmd = bs.build_command("/in.mkv", "/out.mkv", config(), 2000, TAG)
        self.assertIn(f"BITRATE_SHRINK={TAG}", cmd)
        self.assertEqual(cmd[cmd.index(f"BITRATE_SHRINK={TAG}") - 1], "-metadata")
        self.assertNotIn("-metadata", bs.build_command("/in.mkv", "/out.mkv", config(), 2000))

    def test_mp4_keeps_custom_tags(self) -> None:
        cmd = bs.build_command("/in.mp4", "/out.mp4", config(), 2000, TAG)
        self.assertIn("+faststart+use_metadata_tags", cmd)

    def test_quality_check_retry_is_tagged_too(self) -> None:
        raw: Dict[str, Any] = dict(qc.DEFAULTS)
        cmd = qc.build_command("/in.mkv", "/out.mkv", qc.Config.from_mapping(raw), 2500)
        tag = next(a for a in cmd if a.startswith("BITRATE_SHRINK="))
        self.assertEqual(json.loads(tag.split("=", 1)[1])["kbps"], 2500)


class ConvertedReasonTest(StateTest):
    def test_recorded_output_with_same_size(self) -> None:
        bs.remember_converted("/tv/a.mkv", {"kbps": 2000, "size": 700})
        reason = bs.converted_reason("/tv/a.mkv", 700, raw_with_tags(None))
        self.assertIsNotNone(reason)
        self.assertIn("2000 kbps", reason or "")

    def test_replaced_file_at_the_same_path_is_not_skipped(self) -> None:
        bs.remember_converted("/tv/a.mkv", {"kbps": 2000, "size": 700})
        self.assertIsNone(bs.converted_reason("/tv/a.mkv", 1500, raw_with_tags(None)))

    def test_tagged_file_is_skipped_even_after_a_rename(self) -> None:
        self.assertIsNotNone(bs.converted_reason("/tv/renamed.mkv", 700, raw_with_tags({"BITRATE_SHRINK": TAG})))

    def test_other_files_are_not_skipped(self) -> None:
        bs.remember_converted("/tv/a.mkv", {"kbps": 2000, "size": 700})
        self.assertIsNone(bs.converted_reason("/tv/b.mkv", 700, raw_with_tags(None)))

    def test_records_keep_earlier_entries(self) -> None:
        bs.remember_converted("/tv/a.mkv", {"size": 1})
        bs.remember_converted("/tv/b.mkv", {"size": 2})
        self.assertEqual(sorted(bs.load_converted()), ["/tv/a.mkv", "/tv/b.mkv"])

    def test_corrupt_file_reads_as_empty(self) -> None:
        with open(bs._converted_file(), "w", encoding="utf-8") as f:
            f.write("{nope")
        self.assertEqual(bs.load_converted(), {})


class RunnerTest(StateTest):
    def _file(self, name: str, size: int) -> str:
        path = os.path.join(self.tmp.name, name)
        with open(path, "wb") as f:
            f.write(b"x" * size)
        return path

    def test_file_test_skips_a_recorded_output(self) -> None:
        path = self._file("Show S01E01 1080p h265.mkv", 700)
        bs.remember_converted(path, {"kbps": 2000, "size": 700})
        data: Dict[str, Any] = {"path": path}
        with mock.patch.object(bs, "load_config", return_value=config(skip_hardlinked=False)), \
                mock.patch.object(bs, "probe", return_value=raw_with_tags(None)), \
                mock.patch.object(bs, "decide") as decide:
            out = bs.on_library_management_file_test(data)
        self.assertFalse(out["add_file_to_pending_tasks"])
        self.assertIn("Already converted", out["issues"][0]["message"])
        decide.assert_not_called()

    def test_file_test_still_decides_other_files(self) -> None:
        path = self._file("Show S01E02 1080p WEB h264.mkv", 1500)
        data: Dict[str, Any] = {"path": path}
        with mock.patch.object(bs, "load_config", return_value=config(skip_hardlinked=False)), \
                mock.patch.object(bs, "probe", return_value=raw_with_tags(None)), \
                mock.patch.object(bs, "decide", return_value=bs.Decision(True, "big", 2000)):
            out = bs.on_library_management_file_test(data)
        self.assertTrue(out["add_file_to_pending_tasks"])

    def test_worker_skips_a_tagged_file(self) -> None:
        path = self._file("a.mkv", 700)
        data: Dict[str, Any] = {"file_in": path, "file_out": os.path.join(self.tmp.name, "out.mkv")}
        with mock.patch.object(bs, "load_config", return_value=config(skip_hardlinked=False)), \
                mock.patch.object(bs, "probe", return_value=raw_with_tags({"BITRATE_SHRINK": TAG})):
            out = bs.on_worker_process(data)
        self.assertEqual(out["exec_command"], [])
        self.assertIn("already converted", "".join(out["worker_log"]))

    def test_postprocessor_records_the_output_with_its_settings(self) -> None:
        source = self._file("Show S01E03 WEB x264-GRP.mkv", 1000)
        cache = self._file("cache.mkv", 400)
        data: Dict[str, Any] = {"source_data": {"abspath": source}, "file_in": cache, "file_out": source,
                                "copy_file": False, "run_default_file_copy": True, "remove_source_file": False}
        with mock.patch.object(bs, "load_config", return_value=config(skip_hardlinked=False)), \
                mock.patch.object(bs, "probe", return_value=raw_with_tags({"BITRATE_SHRINK": TAG})), \
                mock.patch.object(bs, "_state_file", return_value=os.path.join(self.tmp.name, "rejected.json")):
            out = bs.on_postprocessor_file_movement(data)
        record = bs.load_converted()[out["file_out"]]
        self.assertEqual(os.path.basename(out["file_out"]), "Show S01E03 h265.mkv")
        self.assertEqual((record["kbps"], record["size"], record["source"], record["source_size"]),
                         (2000, 400, source, 1000))
        self.assertEqual(record["encoder"], "hevc_nvenc")

    def test_kept_original_is_not_recorded(self) -> None:
        source = self._file("Show S01E04 x264.mkv", 1000)
        cache = self._file("cache.mkv", 990)
        data: Dict[str, Any] = {"source_data": {"abspath": source}, "file_in": cache, "file_out": source,
                                "copy_file": False, "run_default_file_copy": True, "remove_source_file": False}
        with mock.patch.object(bs, "load_config", return_value=config(skip_hardlinked=False)), \
                mock.patch.object(bs, "probe", return_value=raw_with_tags(None)), \
                mock.patch.object(bs, "_state_file", return_value=os.path.join(self.tmp.name, "rejected.json")):
            bs.on_postprocessor_file_movement(data)
        self.assertEqual(bs.load_converted(), {})


if __name__ == "__main__":
    unittest.main()


class StaleStatsTest(unittest.TestCase):
    @staticmethod
    def _raw(bps_tag: str, total: str) -> Dict[str, Any]:
        return {"format": {"duration": "2400", "size": "700000000", "bit_rate": total},
                "streams": [{"codec_type": "video", "codec_name": "hevc", "width": 1920, "height": 1080,
                             "avg_frame_rate": "30000/1001", "tags": {"BPS": bps_tag}},
                            {"codec_type": "audio", "codec_name": "eac3", "channels": 2, "bit_rate": "224000"}]}

    def test_impossible_stream_tag_is_ignored(self) -> None:
        info = bs.analyse(self._raw("9780000", "2350000"))
        assert info is not None
        self.assertAlmostEqual(info.video_bps, 2350000 - 224000)
        self.assertTrue(info.bitrate_source.startswith("stale stream tag"))

    def test_plausible_stream_tag_is_trusted(self) -> None:
        info = bs.analyse(self._raw("2100000", "2350000"))
        assert info is not None
        self.assertEqual(info.video_bps, 2100000)
        self.assertEqual(info.bitrate_source, "stream")

    def test_new_encodes_clear_the_statistics_tags(self) -> None:
        for cmd in (bs.build_command("/in.mkv", "/out.mkv", config(), 2000),
                    qc.build_command("/in.mkv", "/out.mkv", qc.Config.from_mapping(dict(qc.DEFAULTS)), 2500)):
            cleared = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-metadata:s:v:0"]
            self.assertIn("BPS=", cleared)
            self.assertIn("BPS-eng=", cleared)
            self.assertIn("NUMBER_OF_BYTES-eng=", cleared)
            self.assertNotIn("-metadata:s:a:0", cmd)  # audio keeps its (still true) statistics
