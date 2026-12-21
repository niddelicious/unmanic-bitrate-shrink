"""Bitrate Shrink renames a converted file's codec tag, and its sidecar files with it."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from typing import Any, Dict, List
from unittest import mock

# Keep skipped.db (and any other profile file) out of the source tree.
os.environ.setdefault("BITRATE_SHRINK_PROFILE", tempfile.mkdtemp(prefix="bitrate-shrink-test-"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "source", "bitrate_shrink"))

import plugin as bs  # noqa: E402


class RenamedPathTest(unittest.TestCase):
    def test_replaces_common_codec_tags(self) -> None:
        cases = {
            "Show - S01E01 - Pilot [WEBDL-1080p][EAC3 5.1][x264]-GRP.mkv": "Show - S01E01 - Pilot [WEBDL-1080p][EAC3 5.1][h265]-GRP.mkv",
            "Show.S01E01.1080p.WEB.H.264-GRP.mkv": "Show.S01E01.1080p.WEB.h265-GRP.mkv",
            "Show.S01E01.1080p.BluRay.AVC.mkv": "Show.S01E01.1080p.BluRay.h265.mkv",
            "Show S01E01 XviD.avi": "Show S01E01 h265.avi",
            "Show.S01E01.MPEG-2.ts": "Show.S01E01.h265.ts",
            "Show.S01E01.VC-1.mkv": "Show.S01E01.h265.mkv",
            "Show.S01E01.h264.mkv": "Show.S01E01.h265.mkv",
        }
        for old, new in cases.items():
            self.assertEqual(bs.renamed_path(f"/tv/Show/Season 01/{old}", "hevc_nvenc"), f"/tv/Show/Season 01/{new}", old)

    def test_x265_for_the_cpu_encoder(self) -> None:
        self.assertEqual(bs.renamed_path("/tv/a [x264].mkv", "libx265"), "/tv/a [x265].mkv")

    def test_hevc_tag_follows_the_encoder(self) -> None:
        self.assertEqual(bs.renamed_path("/tv/a.HEVC.mkv", "libx265"), "/tv/a.x265.mkv")
        self.assertIsNone(bs.renamed_path("/tv/a.h265.mkv", "hevc_nvenc"))  # already right

    def test_no_codec_tag_no_rename(self) -> None:
        self.assertIsNone(bs.renamed_path("/tv/Show - S01E01 - Pilot.mkv", "hevc_nvenc"))

    def test_does_not_touch_words_or_folders(self) -> None:
        self.assertIsNone(bs.renamed_path("/tv/x264 Show/Avocado Avcx264 Divxy.mkv", "hevc_nvenc"))
        self.assertEqual(bs.renamed_path("/tv/x264 Show/a x264.mkv", "hevc_nvenc"), "/tv/x264 Show/a h265.mkv")


class SimpleNameTest(unittest.TestCase):
    def test_release_tags_are_dropped(self) -> None:
        cases = {
            "Last Week Tonight with John Oliver S13E21 REPACK 1080p WEB-DL DD2 0 x265-POOTLED.mkv":
                "Last Week Tonight with John Oliver S13E21 1080p h265.mkv",
            "Show.S01E02.1080p.WEB.H264-GRP.mkv": "Show.S01E02.1080p.h265.mkv",
            "Show.S01E02E03.720p.HDTV.x264-GRP.mkv": "Show.S01E02E03.1080p.h265.mkv",
            "Show - S01E02 - Pilot [WEBDL-1080p][EAC3 5.1][x264]-GRP.mkv": "Show - S01E02 - Pilot 1080p h265.mkv",
            "The Daily Show 2026-12-11 Guest Name 1080p WEB h264-GRP.mkv": "The Daily Show 2026-12-11 1080p h265.mkv",
            "show 3x07 xvid.avi": "show 3x07 1080p h265.avi",
        }
        for old, new in cases.items():
            self.assertEqual(bs.simple_name(f"/tv/S/{old}", "hevc_nvenc", "1080p"), f"/tv/S/{new}", old)

    def test_resolution_from_the_old_name_when_unknown(self) -> None:
        self.assertEqual(bs.simple_name("/tv/Show.S01E02.720p.WEB.H264-GRP.mkv", "libx265", None),
                         "/tv/Show.S01E02.720p.x265.mkv")
        self.assertEqual(bs.simple_name("/tv/Show S01E02 WEB H264.mkv", "hevc_nvenc", None), "/tv/Show S01E02 h265.mkv")

    def test_already_simple_is_left_alone(self) -> None:
        self.assertIsNone(bs.simple_name("/tv/Show S01E02 1080p h265.mkv", "hevc_nvenc", "1080p"))

    def test_no_episode_only_swaps_the_codec_tag(self) -> None:
        self.assertEqual(bs.simple_name("/movies/Film.2019.1080p.x264-GRP.mkv", "hevc_nvenc", "1080p"),
                         "/movies/Film.2019.1080p.h265-GRP.mkv")
        self.assertIsNone(bs.simple_name("/tv/Some Special.mkv", "hevc_nvenc", "1080p"))

    def test_episode_like_words_are_not_episodes(self) -> None:
        self.assertIsNone(bs.EPISODE.search("Mission S01Exit 1x2 2026-1-1"))

    def test_resolution_labels(self) -> None:
        self.assertEqual(bs.resolution_label(3840, 2160), "2160p")
        self.assertEqual(bs.resolution_label(1920, 800), "1080p")
        self.assertEqual(bs.resolution_label(1280, 720), "720p")
        self.assertEqual(bs.resolution_label(720, 576), "576p")
        self.assertEqual(bs.resolution_label(640, 480), "480p")


class SidecarTest(unittest.TestCase):
    def test_pairs_sidecars_only(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            names = ["ep x264.mkv", "ep x264.en.srt", "ep x264.nfo", "ep x264-thumb.jpg",
                     "ep x264-sample.mkv", "ep x2645.nfo", "other.srt"]
            for n in names:
                open(os.path.join(d, n), "w").close()
            pairs = bs.sidecar_renames(os.path.join(d, "ep x264.mkv"), os.path.join(d, "ep h265.mkv"))
            got = sorted((os.path.basename(a), os.path.basename(b)) for a, b in pairs)
            self.assertEqual(got, [("ep x264-thumb.jpg", "ep h265-thumb.jpg"), ("ep x264.en.srt", "ep h265.en.srt"),
                                   ("ep x264.nfo", "ep h265.nfo")])

    def test_never_overwrites(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            for n in ("ep x264.mkv", "ep x264.nfo", "ep h265.nfo"):
                open(os.path.join(d, n), "w").close()
            self.assertEqual(bs.sidecar_renames(os.path.join(d, "ep x264.mkv"), os.path.join(d, "ep h265.mkv")), [])


class PostprocessorRenameTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.join(self.tmp.name, "Show", "Season 01")
        os.makedirs(self.dir)
        self.source = os.path.join(self.dir, "Show - S01E01 [x264].mkv")
        self.cache = os.path.join(self.tmp.name, "cache.mkv")
        with open(self.source, "wb") as f:
            f.write(b"x" * 1000)
        with open(self.cache, "wb") as f:
            f.write(b"x" * 400)
        open(os.path.join(self.dir, "Show - S01E01 [x264].en.srt"), "w").close()
        self.patches = [mock.patch.object(bs, "_state_file", return_value=os.path.join(self.tmp.name, "rejected.json")),
                        mock.patch.object(bs, "_converted_file",
                                          return_value=os.path.join(self.tmp.name, "converted.json"))]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _run(self, cache_size: int = 400, **settings: Any) -> Dict[str, Any]:
        with open(self.cache, "wb") as f:
            f.write(b"x" * cache_size)
        raw: Dict[str, Any] = dict(bs.DEFAULTS)
        raw.update(settings)
        data: Dict[str, Any] = {"source_data": {"abspath": self.source}, "file_in": self.cache,
                                "file_out": self.source, "copy_file": False, "run_default_file_copy": True,
                                "remove_source_file": False}
        with mock.patch.object(bs, "load_config", return_value=bs.Config.from_mapping(raw)):
            return bs.on_postprocessor_file_movement(data)

    def _files(self) -> List[str]:
        return sorted(os.listdir(self.dir))

    def test_saving_file_is_copied_to_the_new_name(self) -> None:
        out = self._run()
        self.assertTrue(out["copy_file"])
        self.assertEqual(out["file_out"], os.path.join(self.dir, "Show - S01E01 h265.mkv"))
        self.assertFalse(out["run_default_file_copy"])
        self.assertTrue(out["remove_source_file"])
        self.assertIn("Show - S01E01 h265.en.srt", self._files())

    def test_kept_original_is_not_renamed(self) -> None:
        out = self._run(cache_size=950)  # saves only 5%
        self.assertFalse(out["copy_file"])
        self.assertFalse(out["remove_source_file"])
        self.assertEqual(self._files(), ["Show - S01E01 [x264].en.srt", "Show - S01E01 [x264].mkv"])

    def test_rename_can_be_turned_off(self) -> None:
        out = self._run(rename_codec_tag=False)
        self.assertFalse(out["copy_file"])
        self.assertTrue(out["run_default_file_copy"])
        self.assertIn("Show - S01E01 [x264].en.srt", self._files())

    def test_existing_target_is_never_overwritten(self) -> None:
        open(os.path.join(self.dir, "Show - S01E01 h265.mkv"), "w").close()
        out = self._run()
        self.assertFalse(out["copy_file"])
        self.assertTrue(out["run_default_file_copy"])


if __name__ == "__main__":
    unittest.main()
