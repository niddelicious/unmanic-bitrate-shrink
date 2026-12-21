"""Skipped files and why (#21), and the progress block of the Data Panel (#20)."""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from typing import Any, Dict
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("BITRATE_SHRINK_PROFILE", tempfile.mkdtemp(prefix="bitrate-shrink-test-"))
sys.path.insert(0, os.path.join(HERE, "..", "source", "bitrate_shrink"))

import plugin as bs  # noqa: E402


def config(**overrides: Any) -> bs.Config:
    raw: Dict[str, Any] = dict(bs.DEFAULTS)
    raw.update(overrides)
    return bs.Config.from_mapping(raw)


def media(video_kbps: float, width: int = 1920, height: int = 1080, duration: float = 3600.0) -> bs.VideoInfo:
    return bs.VideoInfo(codec="h264", pix_fmt="yuv420p", width=width, height=height, duration=duration,
                        size=video_kbps * 1000 * duration / 8, total_bps=video_kbps * 1000, audio_bps=0.0,
                        video_bps=video_kbps * 1000, bitrate_source="test")


class Tmp(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.log = bs.SkipLog(os.path.join(self.tmp.name, "skipped.db"))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _file(self, name: str, size: int) -> str:
        path = os.path.join(self.tmp.name, name)
        with open(path, "wb") as f:
            f.write(b"x" * size)
        return path


class DecisionCodeTest(unittest.TestCase):
    def test_every_skip_has_a_known_code(self) -> None:
        cases = {
            "not_video": bs.decide(None, config()),
            "too_short": bs.decide(media(9000, duration=30), config()),
            "bitrate_unknown": bs.decide(media(0), config()),
            "4k": bs.decide(media(40000, 3840, 2160), config()),
            "within_target": bs.decide(media(2000), config()),
        }
        for code, decision in cases.items():
            self.assertFalse(decision.process)
            self.assertEqual(decision.code, code)
            self.assertIn(code, bs.SKIP_REASONS)

    def test_queued_files_have_no_code(self) -> None:
        decision = bs.decide(media(5000), config())
        self.assertTrue(decision.process)
        self.assertEqual(decision.code, "")


class SkipLogTest(Tmp):
    def test_records_counts_and_lists(self) -> None:
        self.log.record("/tv/A/Season 01/a1.mkv", "within_target", "fine", 100)
        self.log.record("/tv/A/Season 01/a2.mkv", "within_target", "fine", 100)
        self.log.record("/tv/B/b1.mkv", "hardlinked", "2 links", 100)
        self.assertEqual(self.log.counts(), [("within_target", 2), ("hardlinked", 1)])
        self.assertEqual({i.path for i in self.log.items("within_target")},
                         {"/tv/A/Season 01/a1.mkv", "/tv/A/Season 01/a2.mkv"})
        self.assertEqual(len(self.log.items("within_target", limit=1)), 1)

    def test_one_row_per_file_with_the_latest_reason(self) -> None:
        self.log.record("/tv/a.mkv", "hardlinked", "2 links", 100)
        self.log.record("/tv/a.mkv", "within_target", "fine", 100)
        self.assertEqual(self.log.counts(), [("within_target", 1)])

    def test_an_unchanged_skip_keeps_its_first_date(self) -> None:
        self.log.record("/tv/a.mkv", "within_target", "fine", 100)
        first = self.log.items("within_target")[0].date
        with mock.patch("time.strftime", return_value="2999-01-01 00:00:00"):
            self.log.record("/tv/a.mkv", "within_target", "fine", 100)
            self.assertEqual(self.log.items("within_target")[0].date, first)
            self.log.record("/tv/a.mkv", "within_target", "fine", 200)  # changed: rewritten
            self.assertEqual(self.log.items("within_target")[0].date, "2999-01-01 00:00:00")

    def test_forget_removes_a_file(self) -> None:
        self.log.record("/tv/a.mkv", "within_target", "fine", 100)
        self.log.forget("/tv/a.mkv")
        self.assertEqual(self.log.counts(), [])
        self.log.forget("/tv/never-recorded.mkv")  # no error

    def test_unknown_code_is_not_recorded(self) -> None:
        self.log.record("/tv/a.mkv", "made_up", "?", 100)
        self.assertEqual(self.log.counts(), [])

    def test_missing_database_reads_empty_without_creating_it(self) -> None:
        self.assertEqual(self.log.counts(), [])
        self.assertEqual(self.log.items("within_target"), [])
        self.assertFalse(os.path.exists(self.log.path))

    def test_a_broken_database_never_raises(self) -> None:
        with open(self.log.path, "w", encoding="utf-8") as f:
            f.write("not a database")
        self.log.record("/tv/a.mkv", "within_target", "fine", 100)
        self.log.forget("/tv/a.mkv")
        self.assertEqual(self.log.counts(), [])
        self.assertEqual(self.log.items("within_target"), [])

    def test_unwritable_location_never_raises(self) -> None:
        blocker = self._file("blocker", 1)
        log = bs.SkipLog(os.path.join(blocker, "skipped.db"))  # a file where a folder should be
        log.record("/tv/a.mkv", "within_target", "fine", 100)
        self.assertEqual(log.counts(), [])

    def test_connections_are_closed(self) -> None:
        self.log.record("/tv/a.mkv", "within_target", "fine", 100)
        db = sqlite3.connect(self.log.path, timeout=0)  # would fail on a held write lock
        db.execute("DELETE FROM skipped")
        db.commit()
        db.close()


class RunnerTest(Tmp):
    def run_file_test(self, path: str, **patches: Any) -> Dict[str, Any]:
        data: Dict[str, Any] = {"path": path}
        with mock.patch.object(bs, "skip_log", return_value=self.log), \
                mock.patch.object(bs, "_state_file", return_value=os.path.join(self.tmp.name, "rejected.json")), \
                mock.patch.object(bs, "_converted_file", return_value=os.path.join(self.tmp.name, "converted.json")), \
                mock.patch.object(bs, "load_config", return_value=config(skip_hardlinked=False)), \
                mock.patch.object(bs, "probe", return_value={"format": {}, "streams": []}), \
                mock.patch.multiple(bs, **patches):
            return bs.on_library_management_file_test(data)

    def test_file_test_records_the_reason(self) -> None:
        path = self._file("Show S01E01.mkv", 100)
        out = self.run_file_test(path, decide=mock.Mock(return_value=bs.Decision(False, "fine", 2000,
                                                                                    code="within_target")))
        self.assertFalse(out["add_file_to_pending_tasks"])
        [item] = self.log.items("within_target")
        self.assertEqual((item.path, item.message, item.size), (path, "fine", 100))

    def test_file_test_forgets_a_queued_file(self) -> None:
        path = self._file("Show S01E02.mkv", 100)
        self.log.record(path, "hardlinked", "2 links", 100)
        out = self.run_file_test(path, decide=mock.Mock(return_value=bs.Decision(True, "big", 2000)))
        self.assertTrue(out["add_file_to_pending_tasks"])
        self.assertEqual(self.log.counts(), [])

    def test_hardlinked_files_are_recorded(self) -> None:
        path = self._file("Show S01E03.mkv", 100)
        os.link(path, path + ".seed")
        data: Dict[str, Any] = {"path": path}
        with mock.patch.object(bs, "skip_log", return_value=self.log), \
                mock.patch.object(bs, "load_config", return_value=config(skip_hardlinked=True)):
            bs.on_library_management_file_test(data)
        self.assertEqual(self.log.counts(), [("hardlinked", 1)])

    def test_a_skip_log_failure_never_fails_the_file_test(self) -> None:
        path = self._file("Show S01E04.mkv", 100)
        broken = bs.SkipLog(os.path.join(self._file("blocker", 1), "skipped.db"))
        data: Dict[str, Any] = {"path": path}
        with mock.patch.object(bs, "skip_log", return_value=broken), \
                mock.patch.object(bs, "_state_file", return_value=os.path.join(self.tmp.name, "rejected.json")), \
                mock.patch.object(bs, "_converted_file", return_value=os.path.join(self.tmp.name, "converted.json")), \
                mock.patch.object(bs, "load_config", return_value=config(skip_hardlinked=False)), \
                mock.patch.object(bs, "probe", return_value={"format": {}, "streams": []}):
            out = bs.on_library_management_file_test(data)
        self.assertFalse(out["add_file_to_pending_tasks"])

    def test_postprocessor_records_not_smaller_and_forgets_on_convert(self) -> None:
        source = self._file("Show S01E05 x264.mkv", 1000)
        cache = self._file("cache.mkv", 990)
        data: Dict[str, Any] = {"source_data": {"abspath": source}, "file_in": cache, "file_out": source,
                                "copy_file": False, "run_default_file_copy": True, "remove_source_file": False}
        with mock.patch.object(bs, "skip_log", return_value=self.log), \
                mock.patch.object(bs, "_state_file", return_value=os.path.join(self.tmp.name, "rejected.json")), \
                mock.patch.object(bs, "load_config", return_value=config(skip_hardlinked=False)):
            bs.on_postprocessor_file_movement(data)
        self.assertEqual(self.log.counts(), [("not_smaller", 1)])

        with open(cache, "wb") as f:
            f.write(b"x" * 400)
        with mock.patch.object(bs, "skip_log", return_value=self.log), \
                mock.patch.object(bs, "_converted_file", return_value=os.path.join(self.tmp.name, "converted.json")), \
                mock.patch.object(bs, "probe", return_value=None), \
                mock.patch.object(bs, "load_config", return_value=config(skip_hardlinked=False, rename_codec_tag=False)):
            bs.on_postprocessor_file_movement(dict(data))
        self.assertEqual(self.log.counts(), [])


class PanelTest(Tmp):
    def test_skipped_section_lists_counts_and_items(self) -> None:
        self.log.record("/tv/Show/Season 01/a.mkv", "within_target", "video 1900 kbps", 1_500_000_000)
        page = bs.panel_html({}, self.log)
        self.assertIn("Skipped: 1 files", page)
        self.assertIn(bs.SKIP_REASONS["within_target"], page)
        self.assertIn("Show/a.mkv", page)
        self.assertIn("1.5 GB", page)

    def test_skipped_html_is_escaped(self) -> None:
        self.log.record("/tv/<b>Show</b>/a.mkv", "within_target", "<script>x</script>", 0)
        page = bs.skipped_html(self.log)
        self.assertNotIn("<script>x", page)
        self.assertNotIn("<b>Show", page)
        self.assertIn("&lt;script&gt;", page)

    def test_nothing_skipped_yet(self) -> None:
        self.assertIn("Nothing recorded yet", bs.skipped_html(self.log))

    def test_progress_block_reads_unmanic_api_and_has_a_fallback(self) -> None:
        page = bs.panel_html({"/tv/a.mkv": {"size": 1, "source_size": 2}}, self.log)
        self.assertIn("/unmanic/api/v2/pending/tasks", page)
        self.assertIn("/unmanic/api/v2/history/tasks", page)
        self.assertIn("Task counts unavailable", page)
        self.assertIn("converted by Bitrate Shrink <b>1</b> files", page)
        self.assertLess(page.index("Progress"), page.index("Total Space Saved</h1>"))
        self.assertLess(page.index("Total Space Saved</h1>"), page.index("Skipped"))

    def test_panel_runner_sets_html(self) -> None:
        data: Dict[str, Any] = {}
        with mock.patch.object(bs, "skip_log", return_value=self.log), \
                mock.patch.object(bs, "load_converted", return_value={}):
            out = bs.render_frontend_panel(data)
        self.assertEqual(out["content_type"], "text/html")
        self.assertIn("Progress", out["content"])

    def test_text_report(self) -> None:
        self.assertIn("nothing recorded", bs.skipped_text(self.log))
        self.log.record("/tv/Show/a.mkv", "4k", "4K is skipped", 0)
        text = bs.skipped_text(self.log)
        self.assertIn("Skipped: 1 files", text)
        self.assertIn("Show/a.mkv", text)


if __name__ == "__main__":
    unittest.main()
