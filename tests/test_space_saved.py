"""Total Space Saved: sizes before and after each conversion, totals, the Data Panel and the backfill."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from typing import Any, Dict, Optional
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "source", "bitrate_shrink"))

import plugin as bs  # noqa: E402

GB = 1_000_000_000
LWT = "/mnt/cloud/tv/Last Week Tonight with John Oliver (2014)/Season 12"
DEV = "/mnt/cloud/tv/Devs (2020)/Season 01"


def rec(before: Any, after: Any, date: str = "2026-12-14 10:00:00", **extra: Any) -> Dict[str, Any]:
    r: Dict[str, Any] = {"kbps": 1300, "date": date}
    if before is not None:
        r["source_size"] = before
    if after is not None:
        r["size"] = after
    r.update(extra)
    return r


RECORDS: Dict[str, Dict[str, Any]] = {
    f"{LWT}/LWT.S12E01.1080p.h265.mkv": rec(3 * GB, 1 * GB),
    f"{LWT}/LWT.S12E02.1080p.h265.mkv": rec(2 * GB, 1 * GB),
    f"{DEV}/Devs.S01E01.1080p.h265.mkv": rec(4 * GB, 2 * GB, date="2026-12-14 12:00:00"),
    f"{DEV}/Devs.S01E02.1080p.h265.mkv": rec(None, 2 * GB),
}


class RecordSizesTest(unittest.TestCase):
    def test_both_sizes(self) -> None:
        self.assertEqual(bs.record_sizes(rec(3 * GB, GB)), (3 * GB, GB))
        self.assertEqual(bs.record_sizes(rec(3.0 * GB, 1.0 * GB)), (3 * GB, GB))

    def test_missing_or_bad_sizes_are_not_counted(self) -> None:
        self.assertIsNone(bs.record_sizes(rec(None, GB)))
        self.assertIsNone(bs.record_sizes(rec(GB, None)))
        self.assertIsNone(bs.record_sizes(rec("3000", GB)))
        self.assertIsNone(bs.record_sizes(rec(True, GB)))
        self.assertIsNone(bs.record_sizes(rec(0, GB)))
        self.assertIsNone(bs.record_sizes(rec(-5, GB)))


class TotalTest(unittest.TestCase):
    def test_total_counts_only_files_with_sizes(self) -> None:
        total = bs.space_saved(RECORDS)
        self.assertEqual((total.files, total.unknown), (3, 1))
        self.assertEqual(total.original_bytes, 9 * GB)
        self.assertEqual(total.new_bytes, 4 * GB)
        self.assertEqual(total.saved_bytes, 5 * GB)
        self.assertAlmostEqual(total.percent, 55.6, places=1)

    def test_empty_history_is_zero_not_an_error(self) -> None:
        total = bs.space_saved({})
        self.assertEqual((total.files, total.saved_bytes, total.unknown), (0, 0, 0))
        self.assertEqual(total.percent, 0.0)

    def test_by_show_biggest_saving_first(self) -> None:
        shows = bs.space_saved_by_show(RECORDS)
        self.assertEqual(list(shows), ["Last Week Tonight with John Oliver (2014)", "Devs (2020)"])
        self.assertEqual(shows["Last Week Tonight with John Oliver (2014)"].saved_bytes, 3 * GB)
        self.assertEqual(shows["Devs (2020)"].saved_bytes, 2 * GB)
        self.assertEqual(shows["Devs (2020)"].unknown, 1)

    def test_human_size(self) -> None:
        self.assertEqual(bs.human_size(512), "512 B")
        self.assertEqual(bs.human_size(1_500_000), "1.5 MB")
        self.assertEqual(bs.human_size(5 * GB), "5.0 GB")
        self.assertEqual(bs.human_size(2_340 * GB), "2.34 TB")
        self.assertEqual(bs.human_size(-GB), "-1.0 GB")

    def test_text_summary(self) -> None:
        text = bs.space_saved_text(RECORDS)
        self.assertTrue(text.startswith("Total Space Saved: 5.0 GB over 3 files"))
        self.assertIn("1 converted files have no recorded sizes", text)
        self.assertNotIn("have no recorded sizes", bs.space_saved_text({k: v for k, v in RECORDS.items()
                                                                        if "S01E02" not in k}))


class PanelTest(unittest.TestCase):
    def test_panel_shows_total_shows_and_latest_first(self) -> None:
        page = bs.space_saved_html(RECORDS)
        self.assertIn("<div class=big>5.0 GB</div>", page)
        self.assertIn("Last Week Tonight with John Oliver (2014)", page)
        self.assertLess(page.index("Devs.S01E01"), page.index("LWT.S12E01"))
        self.assertIn("1 converted files have no recorded sizes", page)

    def test_panel_escapes_names(self) -> None:
        page = bs.space_saved_html({"/tv/<b onload=x>Show/Season 01/a.S01E01.mkv": rec(2 * GB, GB)})
        self.assertNotIn("<b onload", page)
        self.assertIn("&lt;b onload=x&gt;Show", page)

    def test_panel_limits_latest_rows(self) -> None:
        many = {f"/tv/Show/Season 01/Show.S01E{i:02d}.mkv": rec(2 * GB, GB) for i in range(1, 40)}
        page = bs.space_saved_html(many, recent=10)
        self.assertIn("Latest 10 conversions", page)
        self.assertIn("<div class=big>39.0 GB</div>", page)

    def test_runner_fills_unmanic_data(self) -> None:
        with mock.patch.object(bs, "load_converted", return_value=RECORDS):
            data = bs.render_frontend_panel({"content_type": "text/plain", "content": "", "path": "/"})
        self.assertEqual(data["content_type"], "text/html")
        self.assertIn("Total Space Saved", data["content"])


class SummaryFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.converted = os.path.join(self.tmp.name, "converted.json")
        self.patch = mock.patch.object(bs, "_converted_file", return_value=self.converted)
        self.patch.start()

    def tearDown(self) -> None:
        self.patch.stop()
        self.tmp.cleanup()

    def summary(self) -> Dict[str, Any]:
        with open(os.path.join(self.tmp.name, bs.SPACE_SAVED_FILE), encoding="utf-8") as f:
            data: Dict[str, Any] = json.load(f)
        return data

    def test_every_conversion_updates_the_running_total(self) -> None:
        bs.remember_converted("/tv/A/Season 01/A.S01E01.mkv", rec(3 * GB, GB))
        self.assertEqual(self.summary()["saved_bytes"], 2 * GB)
        bs.remember_converted("/tv/A/Season 01/A.S01E02.mkv", rec(2 * GB, GB))
        summary = self.summary()
        self.assertEqual((summary["files"], summary["saved_bytes"]), (2, 3 * GB))
        self.assertEqual(summary["by_show"]["A"]["saved_human"], "3.0 GB")

    def test_a_record_without_sizes_does_not_change_the_total(self) -> None:
        bs.remember_converted("/tv/A/Season 01/A.S01E01.mkv", rec(3 * GB, GB))
        bs.remember_converted("/tv/A/Season 01/A.S01E02.mkv", rec(None, None))
        summary = self.summary()
        self.assertEqual((summary["saved_bytes"], summary["files_without_sizes"]), (2 * GB, 1))

    def test_unwritable_summary_does_not_fail_the_conversion(self) -> None:
        os.mkdir(os.path.join(self.tmp.name, bs.SPACE_SAVED_FILE + ".tmp"))  # open() for writing fails
        bs.remember_converted("/tv/A/Season 01/A.S01E01.mkv", rec(3 * GB, GB))
        self.assertIn("/tv/A/Season 01/A.S01E01.mkv", bs.load_converted())


class BackfillTest(unittest.TestCase):
    LOG = [
        "2026-12-14 09:00:01 INFO Unmanic.Plugin.bitrate_shrink - Replacing "
        f"'{LWT}/Last.Week.Tonight.S12E01.1080p.WEB.h264-GRP.mkv': 3012 MB -> 1104 MB",
        f"2026-12-14 09:30:00 INFO Unmanic.Plugin.bitrate_shrink - Replacing '{DEV}/Devs.S01E02.WEB.mkv': 4000 MB -> 1900 MB",
        "2026-12-14 09:40:00 INFO Unmanic.Plugin.bitrate_shrink - Keeping original '/tv/x.mkv': new file is 90% of original",
    ]

    def test_reads_replacing_lines_only(self) -> None:
        found = bs.sizes_from_log(self.LOG)
        self.assertEqual(len(found), 2)
        self.assertEqual(found[f"{DEV}/Devs.S01E02.WEB.mkv"], (4000 * 1_000_000, 1900 * 1_000_000))

    def test_fills_by_source_or_by_folder_and_episode(self) -> None:
        records: Dict[str, Dict[str, Any]] = {
            f"{LWT}/Last Week Tonight.S12E01.1080p.h265.mkv": {"kbps": 1300},  # seeded: no source, no sizes
            f"{DEV}/Devs.S01E02.1080p.h265.mkv": {"kbps": 1500, "source": f"{DEV}/Devs.S01E02.WEB.mkv"},
        }
        sizes: Dict[str, Optional[int]] = {f"{LWT}/Last Week Tonight.S12E01.1080p.h265.mkv": 1_103_500_000}
        out, changed = bs.backfill_sizes(records, bs.sizes_from_log(self.LOG), sizes.get)
        self.assertEqual(len(changed), 2)
        lwt = out[f"{LWT}/Last Week Tonight.S12E01.1080p.h265.mkv"]
        self.assertEqual((lwt["source_size"], lwt["size"]), (3_012_000_000, 1_103_500_000))  # real size wins
        self.assertTrue(lwt["source_size_estimated"])
        dev = out[f"{DEV}/Devs.S01E02.1080p.h265.mkv"]
        self.assertEqual((dev["source_size"], dev["size"]), (4_000_000_000, 1_900_000_000))  # file gone: log size

    def test_never_overwrites_recorded_sizes(self) -> None:
        records = {f"{DEV}/Devs.S01E02.1080p.h265.mkv": rec(5 * GB, 2 * GB, source=f"{DEV}/Devs.S01E02.WEB.mkv")}
        out, changed = bs.backfill_sizes(records, bs.sizes_from_log(self.LOG), lambda _p: 123)
        self.assertEqual(changed, [])
        self.assertEqual(out, records)

    def test_no_match_leaves_the_record_alone(self) -> None:
        records: Dict[str, Dict[str, Any]] = {"/tv/Other/Season 01/Other.S01E05.mkv": {"kbps": 900}}
        out, changed = bs.backfill_sizes(records, bs.sizes_from_log(self.LOG), lambda _p: None)
        self.assertEqual(changed, [])
        self.assertNotIn("source_size", out["/tv/Other/Season 01/Other.S01E05.mkv"])

    def test_same_episode_in_another_folder_does_not_match(self) -> None:
        records: Dict[str, Dict[str, Any]] = {"/tv/Other/Season 12/Other.S12E01.mkv": {"kbps": 900}}
        _out, changed = bs.backfill_sizes(records, bs.sizes_from_log(self.LOG), lambda _p: None)
        self.assertEqual(changed, [])


class ProfileArgTest(unittest.TestCase):
    def test_profile_is_taken_out_of_argv(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            argv = bs._take_profile(["plugin.py", "--space-saved", "--profile", "/data/bs"])
            self.assertEqual(argv, ["plugin.py", "--space-saved"])
            self.assertEqual(os.environ["BITRATE_SHRINK_PROFILE"], "/data/bs")
            self.assertEqual(bs.profile_dir(), "/data/bs")

    def test_no_profile_leaves_argv(self) -> None:
        self.assertEqual(bs._take_profile(["plugin.py", "/tv"]), ["plugin.py", "/tv"])

    def test_profile_without_folder_exits(self) -> None:
        with self.assertRaises(SystemExit):
            bs._take_profile(["plugin.py", "--profile"])


if __name__ == "__main__":
    unittest.main()
