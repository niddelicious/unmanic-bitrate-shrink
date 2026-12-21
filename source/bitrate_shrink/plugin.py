#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bitrate Shrink - Unmanic plugin

Re-encodes video whose VIDEO bitrate is above a per-resolution target (+ leeway)
to HEVC at that target, and only keeps the result if it saves enough space.

Targets (defaults), by frame size:
  * 720p and below : 1200 kbps
  * 1080p          : 2000 kbps (about 1 GB/hour with audio)
  * above 1080p    : 6000 kbps (4K)

Rule (defaults):
  * file test : video bitrate > tier target * 1.30; 4K files are skipped
                (re-encoding can drop HDR / Dolby Vision, and 4K files are few)
  * worker    : HEVC (hevc_nvenc on the GPU, or libx265 on the CPU) at the tier target,
                subtitles / attachments copied untouched
  * audio     : each track keeps its channel layout. Stereo (and mono) above 192 kbps goes to
                AAC 192 kbps, surround above 384 kbps to E-AC3 384 kbps (7.1 is folded to 5.1:
                ffmpeg's E-AC3 encoder stops at 6 channels). Lossless tracks (TrueHD, DTS-HD MA,
                FLAC, PCM, ...) are always re-encoded; anything else is copied.
  * whole file: a file whose video is within the leeway is still queued when the WHOLE file
                is above the ceiling (tier target + 192 kbps stereo / + 384 kbps surround:
                about 1 GB/h stereo, 1.1 GB/h surround at 1080p) and re-encoding its audio
                alone (video copied) would save at least min_saving_percent.
  * post-proc : replace the original only if the new file is <= 80% of its size;
                otherwise keep the original and remember it so it is not retried.
  * VMAF probe: before the full encode, a few 10 s samples are encoded at a ladder of
                bitrates around the tier target (50-125%), scored with VMAF against the
                original, and the cheapest bitrate that passes (mean >= 92, p5 >= 85) is
                used. The choice is kept as a preset per release (show, source codec,
                resolution, frame rate, bit depth) and source bitrate in
                bitrate_presets.json; a file within 10% of a preset's source bitrate
                reuses it, anything further off is probed and becomes a new preset.
                Without an ffmpeg that has libvmaf, the tier target is used as before.
  * hardlinks : files with more than one hardlink (e.g. still seeding in a torrent
                client) are skipped by default. Re-encoding them would be safe (Unmanic
                unlinks the library file and moves the new one in; the seeded copy is
                untouched), but it frees nothing while the torrent keeps the old data, so
                for a while the show takes old + new space. Turn it off to convert anyway.

Also runs standalone as a dry-run report (nothing is changed):
  python3 plugin.py /library/tv
  python3 plugin.py /library/tv --csv /config/bitrate_report.csv

Total Space Saved (also the "Bitrate Shrink" Data Panel in Unmanic):
  python3 plugin.py --space-saved --profile /config/.unmanic/userdata/bitrate_shrink
  python3 plugin.py --backfill-sizes /config/.unmanic/logs/unmanic.log* --profile /config/.unmanic/userdata/bitrate_shrink

Skipped files and why (also in the Data Panel):
  python3 plugin.py --skipped --profile /config/.unmanic/userdata/bitrate_shrink
"""
from __future__ import annotations

import csv
import html
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger("Unmanic.Plugin.bitrate_shrink")

Tier = Literal["720", "1080", "4k"]
Encoder = Literal["hevc_nvenc", "libx265"]
JsonDict = Dict[str, Any]
RunnerData = Dict[str, Any]  # the dict Unmanic passes to (and expects back from) each runner

VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".wmv", ".mpg", ".mpeg", ".webm", ".flv"})
KEEP_CONTAINER: frozenset[str] = frozenset({".mkv", ".mp4", ".m4v"})  # others are written as .mkv
COVER_CODECS: frozenset[str] = frozenset({"mjpeg", "png", "bmp", "gif", "webp"})
AUDIO_BPS_PER_CHANNEL_GUESS: int = 64_000
SEASON_DIR = re.compile(r"^(season[\s._-]*\d+|s\d{1,3}|specials?)$", re.IGNORECASE)
BTBN_URL = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz"
# ffmpeg builds that may already have libvmaf, tried before the plugin's own download.
KNOWN_FFMPEGS: Tuple[str, ...] = ("ffmpeg", "/usr/lib/btbn-ffmpeg/bin/ffmpeg")
MEMORY_FILE = "bitrate_presets.json"
# Every file this flow writes is recorded here, with the settings it was made with.
CONVERTED_FILE = "converted.json"
# ...and tagged, so a conversion is recognised even after Sonarr renames or moves it.
OUTPUT_TAG = "BITRATE_SHRINK"
# Running total of space saved, rewritten from converted.json after every conversion.
SPACE_SAVED_FILE = "space_saved.json"
# Files this flow leaves alone right now, and why (SQLite: the file test runs for every
# library file on every scan, often in parallel).
SKIPPED_FILE = "skipped.db"

# Why a file was left alone. The code is stored; the label is what the panel shows.
SKIP_REASONS: Dict[str, str] = {
    "hardlinked": "Still hardlinked (seeding)",
    "rejected": "Tried before, not 20% smaller",
    "converted": "Already converted by this flow",
    "not_video": "Not a video, or could not be probed",
    "too_short": "Too short (samples, extras)",
    "bitrate_unknown": "Video bitrate unknown",
    "4k": "4K (skipped)",
    "within_target": "Already within target",
    "no_audio_to_reencode": "Over the ceiling, no audio worth re-encoding",
    "audio_saving_too_small": "Over the ceiling, audio re-encode saves too little",
    "no_vmaf_pass": "No bitrate passed VMAF",
    "not_smaller": "New file not 20% smaller (kept the original)",
}

DEFAULTS: Dict[str, Any] = {
    "target_kbps_720": 1200,
    "target_kbps_1080": 2000,
    "target_kbps_4k": 6000,
    "leeway_percent": 30,
    "min_saving_percent": 20,
    "skip_4k": True,
    "min_duration_seconds": 60,
    "encoder": "hevc_nvenc",
    "nvenc_preset": "p5",
    "hw_decode": True,
    "x265_preset": "medium",
    "skip_hardlinked": True,
    "rename_codec_tag": True,
    "vmaf_probe": True,
    "vmaf_min_mean": 92,
    "vmaf_min_p5": 85,
    "probe_samples": 6,
    "probe_seconds": 10,
    "probe_ladder": "50,65,80,100,125",
    "preset_tolerance_percent": 10,
    "max_percent_of_target": 150,
    "vmaf_threads": 0,
    "vmaf_ffmpeg_path": "",
    "download_ffmpeg": True,
    "ffmpeg_download_url": BTBN_URL,
    "audio_reencode": True,
    "audio_kbps_stereo": 192,
    "audio_kbps_surround": 384,
}

# Audio codecs that are always lossless; DTS is lossless only as DTS-HD MA (its profile).
LOSSLESS_AUDIO: frozenset[str] = frozenset({"truehd", "mlp", "flac", "alac", "wavpack", "ape", "tta", "tak"})
# A track measured this little above its target is still copied: MKV BPS tags and VBR
# encoders wobble, and re-encoding a 195 kbps AAC to 192 only loses quality.
AUDIO_COPY_MARGIN: float = 1.10
# ffmpeg's eac3 (and ac3) encoder takes at most 6 channels (5.1).
EAC3_MAX_CHANNELS: int = 6


# --------------------------------------------------------------------------
# Typed configuration and probe results
# --------------------------------------------------------------------------
def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _bool(value: Any) -> bool:
    return str(value).strip().lower() in ("true", "1", "yes", "on")


def parse_ladder(value: Any) -> Tuple[int, ...]:
    """'50,65,80,100,125' -> (50, 65, 80, 100, 125): percentages of the tier target,
    sorted, duplicates and nonsense dropped. Falls back to the default ladder."""
    steps = sorted({int(_num(part)) for part in str(value).replace(";", ",").split(",")} - {0})
    steps = [s for s in steps if 0 < s <= 400]
    return tuple(steps) if steps else (50, 65, 80, 100, 125)


@dataclass(frozen=True)
class Config:
    target_kbps_720: int
    target_kbps_1080: int
    target_kbps_4k: int
    leeway_percent: float
    min_saving_percent: float
    skip_4k: bool
    min_duration_seconds: float
    encoder: Encoder
    nvenc_preset: str
    hw_decode: bool
    x265_preset: str
    skip_hardlinked: bool
    rename_codec_tag: bool
    vmaf_probe: bool
    vmaf_min_mean: float
    vmaf_min_p5: float
    probe_samples: int
    probe_seconds: float
    probe_ladder: Tuple[int, ...]
    preset_tolerance_percent: float
    max_percent_of_target: float
    vmaf_threads: int
    vmaf_ffmpeg_path: str
    download_ffmpeg: bool
    ffmpeg_download_url: str
    audio_reencode: bool = True
    audio_kbps_stereo: int = 192
    audio_kbps_surround: int = 384

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "Config":
        def get(key: str) -> Any:
            value = raw.get(key)
            return DEFAULTS[key] if value in (None, "") else value

        encoder: Encoder = "libx265" if get("encoder") == "libx265" else "hevc_nvenc"
        return cls(
            target_kbps_720=int(_num(get("target_kbps_720"))),
            target_kbps_1080=int(_num(get("target_kbps_1080"))),
            target_kbps_4k=int(_num(get("target_kbps_4k"))),
            leeway_percent=_num(get("leeway_percent")),
            min_saving_percent=_num(get("min_saving_percent")),
            skip_4k=_bool(get("skip_4k")),
            min_duration_seconds=_num(get("min_duration_seconds")),
            encoder=encoder,
            nvenc_preset=str(get("nvenc_preset")),
            hw_decode=_bool(get("hw_decode")),
            x265_preset=str(get("x265_preset")),
            skip_hardlinked=_bool(get("skip_hardlinked")),
            rename_codec_tag=_bool(get("rename_codec_tag")),
            vmaf_probe=_bool(get("vmaf_probe")),
            vmaf_min_mean=min(max(_num(get("vmaf_min_mean")), 0.0), 100.0),
            vmaf_min_p5=min(max(_num(get("vmaf_min_p5")), 0.0), 100.0),
            probe_samples=max(int(_num(get("probe_samples"))), 1),
            probe_seconds=max(_num(get("probe_seconds")), 1.0),
            probe_ladder=parse_ladder(get("probe_ladder")),
            preset_tolerance_percent=min(max(_num(get("preset_tolerance_percent")), 0.0), 100.0),
            max_percent_of_target=max(_num(get("max_percent_of_target")), 100.0),
            vmaf_threads=max(int(_num(get("vmaf_threads"))), 0),
            vmaf_ffmpeg_path=str(raw.get("vmaf_ffmpeg_path") or "").strip(),
            download_ffmpeg=_bool(get("download_ffmpeg")),
            ffmpeg_download_url=str(get("ffmpeg_download_url")).strip(),
            audio_reencode=_bool(get("audio_reencode")),
            audio_kbps_stereo=max(int(_num(get("audio_kbps_stereo"))), 32),
            audio_kbps_surround=max(int(_num(get("audio_kbps_surround"))), 64),
        )

    def target_for(self, tier: Tier) -> int:
        return {"720": self.target_kbps_720, "1080": self.target_kbps_1080, "4k": self.target_kbps_4k}[tier]

    def ceiling_for(self, target_kbps: int) -> int:
        """The absolute most a file of this tier is ever encoded at (3000 kbps for 1080p
        by default), whatever a preset or Quality Check says."""
        return int(target_kbps * self.max_percent_of_target / 100)

    def audio_target_for(self, channels: int) -> int:
        """kbps a re-encoded track of this many channels gets: stereo or surround."""
        return self.audio_kbps_surround if channels > 2 else self.audio_kbps_stereo


@dataclass(frozen=True)
class AudioTrack:
    codec: str
    profile: str
    channels: int        # 0 = unknown
    bps: float           # 0 = unknown (no bitrate in the container)

    @property
    def lossless(self) -> bool:
        codec = self.codec.lower()
        if codec in LOSSLESS_AUDIO or codec.startswith("pcm_"):
            return True
        return codec == "dts" and "MA" in self.profile.upper().replace("-", " ").split()

    @property
    def surround(self) -> bool:
        return self.channels > 2


@dataclass(frozen=True)
class AudioAction:
    """What happens to one audio track: copied (codec "copy") or re-encoded."""
    codec: str           # "copy", "aac" or "eac3"
    kbps: int = 0        # bitrate of the re-encode
    channels: int = 0    # >0: fold down to this many channels
    reason: str = ""

    @property
    def copy(self) -> bool:
        return self.codec == "copy"

    def label(self) -> str:
        if self.copy:
            return "copy"
        return f"{self.codec} {self.kbps}" + (f" {self.channels}ch" if self.channels else "")


def plan_audio_track(track: AudioTrack, cfg: Config) -> AudioAction:
    """Copy a track already at or below its target, re-encode anything above it and
    every lossless track. Unknown bitrates are copied: nothing to judge them by."""
    if not cfg.audio_reencode:
        return AudioAction("copy", reason="audio re-encode off")
    target = cfg.audio_target_for(track.channels)
    codec = "eac3" if track.surround else "aac"
    fold = EAC3_MAX_CHANNELS if codec == "eac3" and track.channels > EAC3_MAX_CHANNELS else 0
    if track.lossless:
        return AudioAction(codec, target, fold, f"lossless {track.codec}")
    if not track.bps:
        return AudioAction("copy", reason=f"{track.codec} bitrate unknown")
    if track.bps <= target * 1000 * AUDIO_COPY_MARGIN:
        return AudioAction("copy", reason=f"{track.codec} {track.bps / 1000:.0f} kbps is within {target} kbps")
    return AudioAction(codec, target, fold, f"{track.codec} {track.bps / 1000:.0f} kbps is above {target} kbps")


def plan_audio(tracks: Sequence[AudioTrack], cfg: Config) -> List[AudioAction]:
    return [plan_audio_track(t, cfg) for t in tracks]


def _track_bps(track: AudioTrack) -> float:
    return track.bps or float(AUDIO_BPS_PER_CHANNEL_GUESS * (track.channels or 2))


def audio_bps_after(tracks: Sequence[AudioTrack], plan: Sequence[AudioAction]) -> float:
    """Audio bitrate of the new file: re-encoded tracks at their target, the rest as now."""
    return sum(_track_bps(t) if a.copy else a.kbps * 1000.0 for t, a in zip(tracks, plan))


@dataclass(frozen=True)
class VideoInfo:
    codec: str
    pix_fmt: str
    width: int
    height: int
    duration: float      # seconds
    size: float          # bytes
    total_bps: float
    audio_bps: float
    video_bps: float
    bitrate_source: str  # where video_bps came from
    fps: float = 0.0     # 0 = unknown
    audio: Tuple[AudioTrack, ...] = ()

    @property
    def surround(self) -> bool:
        return any(t.surround for t in self.audio)

    @property
    def tier(self) -> Tier:
        """Resolution tier by frame size. Width counts too, so cropped
        widescreen (e.g. 1920x800) still lands in the 1080p tier."""
        if self.width > 1920 or self.height > 1080:
            return "4k"
        if self.width > 1280 or self.height > 720:
            return "1080"
        return "720"

    @property
    def tier_label(self) -> str:
        return "4K" if self.tier == "4k" else self.tier + "p"


@dataclass(frozen=True)
class Decision:
    process: bool
    reason: str
    target_kbps: int = 0
    encode_video: bool = True  # False: only the audio is re-encoded, the video is copied
    code: str = ""             # why it is skipped: a key of SKIP_REASONS ("" when processed)


# --------------------------------------------------------------------------
# Settings (Unmanic UI). Falls back to DEFAULTS when run outside Unmanic.
# --------------------------------------------------------------------------
try:
    from unmanic.libs.unplugins.settings import PluginSettings  # type: ignore[import-not-found]

    class Settings(PluginSettings):  # type: ignore[misc]
        settings: Dict[str, Any] = dict(DEFAULTS)

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.form_settings: Dict[str, Dict[str, Any]] = {
                "target_kbps_720": {"label": "Target video bitrate for 720p and below (kbps)"},
                "target_kbps_1080": {"label": "Target video bitrate for 1080p (kbps). 2000 kbps is roughly 1 GB per hour with audio."},
                "target_kbps_4k": {"label": "Target video bitrate for anything above 1080p, e.g. 4K (kbps)"},
                "leeway_percent": {"label": "Leeway above target before a file is processed (%)"},
                "min_saving_percent": {"label": "Keep the new file only if it is at least this much smaller (%)"},
                "skip_4k": {"label": "Skip anything above 1080p (4K): re-encoding can drop HDR / Dolby Vision"},
                "min_duration_seconds": {"label": "Ignore files shorter than this (seconds), e.g. samples and extras"},
                "encoder": {
                    "label": "Encoder",
                    "input_type": "select",
                    "select_options": [
                        {"value": "hevc_nvenc", "label": "hevc_nvenc - NVIDIA GPU (fast)"},
                        {"value": "libx265", "label": "libx265 - CPU (slow, best quality per bit)"},
                    ],
                },
                "nvenc_preset": {
                    "label": "NVENC preset (p1 fastest ... p7 best quality)",
                    "input_type": "select",
                    "select_options": [{"value": f"p{i}", "label": f"p{i}"} for i in range(1, 8)],
                },
                "hw_decode": {"label": "Decode on the GPU too (NVDEC, falls back to CPU when unsupported)"},
                "skip_hardlinked": {"label": "Skip files with more than one hardlink (still seeding): converting them is safe, but uses extra space until the torrent is removed"},
                "rename_codec_tag": {"label": "Rename the converted file to show, episode, resolution and codec (release tags dropped), and its sidecar files (subtitles, .nfo, thumbnails) with it"},
                "x265_preset": {
                    "label": "libx265 preset",
                    "input_type": "select",
                    "select_options": [{"value": p, "label": p} for p in
                                       ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower"]],
                },
                "vmaf_probe": {"label": "Pick the bitrate per show with VMAF on a few samples before encoding (remembered per show)"},
                "vmaf_min_mean": {"label": "VMAF probe: a bitrate passes if the mean VMAF is at least"},
                "vmaf_min_p5": {"label": "VMAF probe: ... and the 5th percentile (worst 5% of frames) is at least"},
                "probe_samples": {"label": "VMAF probe: samples per file"},
                "probe_seconds": {"label": "VMAF probe: length of each sample (seconds)"},
                "preset_tolerance_percent": {"label": "VMAF probe: reuse a show's preset for sources within this much of its source bitrate (%); further off gets a new probe and preset"},
                "max_percent_of_target": {"label": "Ceiling: never encode above this % of the tier target (150% = 3000 kbps for 1080p); Quality Check can't raise past it either"},
                "probe_ladder": {"label": "VMAF probe: bitrates to try, as % of the tier target (comma-separated)"},
                "audio_reencode": {"label": "Re-encode audio above its target (and every lossless track: TrueHD, DTS-HD MA, FLAC, PCM), and queue files whose whole size is above the tier target + audio target even when the video is fine"},
                "audio_kbps_stereo": {"label": "Audio: stereo and mono tracks above this go to AAC at this bitrate (kbps)"},
                "audio_kbps_surround": {"label": "Audio: surround tracks above this go to E-AC3 at this bitrate (kbps), channel layout kept (7.1 folds to 5.1)"},
                "vmaf_threads": {"label": "VMAF probe: CPU threads (0 = all)"},
                "vmaf_ffmpeg_path": {"label": "VMAF probe: ffmpeg with libvmaf (empty = find or download one)"},
                "download_ffmpeg": {"label": "VMAF probe: download a static ffmpeg with libvmaf if none is found"},
                "ffmpeg_download_url": {"label": "VMAF probe: download from (a .tar.xz with bin/ffmpeg inside)"},
            }

    HAVE_UNMANIC = True
except ImportError:  # standalone / dry-run
    HAVE_UNMANIC = False


def load_config(library_id: Optional[int] = None) -> Config:
    if not HAVE_UNMANIC:
        return Config.from_mapping(DEFAULTS)
    settings = Settings(library_id=library_id)
    return Config.from_mapping({key: settings.get_setting(key) for key in DEFAULTS})


# --------------------------------------------------------------------------
# "Already tried, not worth it" memory, so rejected files are not re-queued.
# --------------------------------------------------------------------------
def profile_dir() -> str:
    """Folder for rejected.json, the bitrate memory and a downloaded ffmpeg."""
    base: Optional[str] = os.environ.get("BITRATE_SHRINK_PROFILE") or None  # set by the CLI's --profile
    if not base and HAVE_UNMANIC:
        try:
            base = Settings().get_profile_directory()
        except Exception:
            base = None
    if not base:
        base = os.path.dirname(os.path.abspath(__file__))
    return str(base)


def _state_file() -> str:
    return os.path.join(profile_dir(), "rejected.json")


def _load_rejected() -> Dict[str, int]:
    try:
        with open(_state_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return {str(k): int(v) for k, v in data.items()}
    except (OSError, ValueError, AttributeError):
        return {}


def _remember_rejected(path: str, size: int) -> None:
    data = _load_rejected()
    data[path] = size
    tmp = _state_file() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, _state_file())


def plugin_version() -> str:
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "info.json"), "r", encoding="utf-8") as f:
            return str(json.load(f).get("version", "?"))
    except (OSError, ValueError, AttributeError):
        return "?"


def _converted_file() -> str:
    return os.path.join(profile_dir(), CONVERTED_FILE)


def load_converted() -> Dict[str, JsonDict]:
    """{output path: record} of every file this flow has written."""
    try:
        with open(_converted_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def remember_converted(path: str, record: JsonDict) -> None:
    data = load_converted()
    data[path] = record
    tmp = _converted_file() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, _converted_file())
    write_space_saved(data)


# --------------------------------------------------------------------------
# Total Space Saved: sizes before and after, from converted.json
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Saving:
    """Space saved by a set of conversions. `unknown` counts records without both sizes."""
    files: int = 0
    original_bytes: int = 0
    new_bytes: int = 0
    unknown: int = 0

    @property
    def saved_bytes(self) -> int:
        return self.original_bytes - self.new_bytes

    @property
    def percent(self) -> float:
        return 100.0 * self.saved_bytes / self.original_bytes if self.original_bytes else 0.0

    def add(self, sizes: Optional[Tuple[int, int]]) -> "Saving":
        if sizes is None:
            return Saving(self.files, self.original_bytes, self.new_bytes, self.unknown + 1)
        return Saving(self.files + 1, self.original_bytes + sizes[0], self.new_bytes + sizes[1], self.unknown)

    def as_json(self) -> JsonDict:
        return {"files": self.files, "original_bytes": self.original_bytes, "new_bytes": self.new_bytes,
                "saved_bytes": self.saved_bytes, "saved_percent": round(self.percent, 1),
                "saved_human": human_size(self.saved_bytes), "files_without_sizes": self.unknown}


def _size(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if value > 0 else None


def record_sizes(record: Mapping[str, Any]) -> Optional[Tuple[int, int]]:
    """(original size, new size) of one converted.json record, or None if either is missing."""
    before, after = _size(record.get("source_size")), _size(record.get("size"))
    return (before, after) if before is not None and after is not None else None


def space_saved(records: Mapping[str, Mapping[str, Any]]) -> Saving:
    total = Saving()
    for record in records.values():
        total = total.add(record_sizes(record))
    return total


def space_saved_by_show(records: Mapping[str, Mapping[str, Any]]) -> Dict[str, Saving]:
    shows: Dict[str, Saving] = {}
    for path, record in records.items():
        show = series_name(path)
        shows[show] = shows.get(show, Saving()).add(record_sizes(record))
    return dict(sorted(shows.items(), key=lambda kv: (-kv[1].saved_bytes, kv[0].lower())))


def human_size(n: float) -> str:
    """Bytes in decimal units, the way file managers and drives count: 1.23 GB."""
    sign = "-" if n < 0 else ""
    value = float(abs(n))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1000:
            return f"{sign}{value:.0f} {unit}" if unit == "B" else f"{sign}{value:.1f} {unit}"
        value /= 1000
    return f"{sign}{value:.2f} TB"


def space_saved_summary(records: Mapping[str, Mapping[str, Any]]) -> JsonDict:
    total = space_saved(records)
    summary = total.as_json()
    summary["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    summary["by_show"] = {show: s.as_json() for show, s in space_saved_by_show(records).items()}
    return summary


def write_space_saved(records: Mapping[str, Mapping[str, Any]]) -> None:
    """Rewrite space_saved.json from the records; never fails the caller."""
    path = os.path.join(os.path.dirname(_converted_file()), SPACE_SAVED_FILE)
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(space_saved_summary(records), f, indent=1)
        os.replace(tmp, path)
    except OSError as e:
        logger.warning("Could not write %s: %s", path, e)


def space_saved_text(records: Mapping[str, Mapping[str, Any]]) -> str:
    total = space_saved(records)
    lines = [f"Total Space Saved: {human_size(total.saved_bytes)} over {total.files} files "
             f"({human_size(total.original_bytes)} -> {human_size(total.new_bytes)}, {total.percent:.0f}% smaller)"]
    if total.unknown:
        lines.append(f"  ({total.unknown} converted files have no recorded sizes)")
    for show, s in space_saved_by_show(records).items():
        lines.append(f"  {human_size(s.saved_bytes):>9}  {s.files:3d} files  {show}")
    return "\n".join(lines)


def space_saved_html(records: Mapping[str, Mapping[str, Any]], recent: int = 25,
                     before: str = "", after: str = "") -> str:
    """The Data Panel page: the total, per show, and the latest conversions, with
    optional HTML `before` and `after` them."""
    esc = html.escape
    total = space_saved(records)
    shows = "".join(
        f"<tr><td>{esc(show)}</td><td class=n>{s.files}</td><td class=n>{esc(human_size(s.original_bytes))}</td>"
        f"<td class=n>{esc(human_size(s.new_bytes))}</td><td class=n><b>{esc(human_size(s.saved_bytes))}</b></td>"
        f"<td class=n>{s.percent:.0f}%</td></tr>"
        for show, s in space_saved_by_show(records).items() if s.files)
    latest = sorted(records.items(), key=lambda kv: str(kv[1].get("date", "")), reverse=True)[:recent]
    rows = []
    for path, record in latest:
        sizes = record_sizes(record)
        saved = f"{esc(human_size(sizes[0] - sizes[1]))}" if sizes else "?"
        rows.append(f"<tr><td>{esc(str(record.get('date', '')))}</td><td>{esc(os.path.basename(path))}</td>"
                    f"<td class=n>{esc(human_size(sizes[0])) if sizes else '?'}</td>"
                    f"<td class=n>{esc(human_size(sizes[1])) if sizes else '?'}</td><td class=n>{saved}</td>"
                    f"<td class=n>{esc(str(record.get('kbps', record.get('video_kbps', '?'))))}</td></tr>")
    unknown = (f"<p class=dim>{total.unknown} converted files have no recorded sizes and are not counted.</p>"
               if total.unknown else "")
    return (
        "<!doctype html><html><head><meta charset=utf-8><title>Bitrate Shrink: Total Space Saved</title><style>"
        "body{font-family:system-ui,sans-serif;margin:1.5rem;color:#ddd;background:#1e1e1e}"
        "h1{font-size:1.1rem;font-weight:500;margin:0;color:#aaa}.big{font-size:2.6rem;font-weight:700;margin:.2rem 0}"
        "table{border-collapse:collapse;margin:.5rem 0 1.5rem;font-size:.9rem}"
        "td,th{padding:.25rem .7rem;border-bottom:1px solid #333;text-align:left}.n{text-align:right}"
        "h2{font-size:1rem;margin-top:1.5rem}.dim{color:#888}"
        ".bar{background:#333;height:.6rem;border-radius:.3rem;max-width:30rem;margin:.4rem 0}"
        ".bar div{background:#4caf50;height:100%;width:0;border-radius:.3rem}"
        "details{margin:.3rem 0}summary{cursor:pointer}h1+h1,div+h1,p+h1{margin-top:1.5rem}</style></head><body>"
        f"{before}<h1>Bitrate Shrink: Total Space Saved</h1><div class=big>{esc(human_size(total.saved_bytes))}</div>"
        f"<div class=dim>{total.files} files, {esc(human_size(total.original_bytes))} &rarr; "
        f"{esc(human_size(total.new_bytes))} ({total.percent:.0f}% smaller)</div>{unknown}"
        "<h2>By show</h2><table><tr><th>Show</th><th class=n>Files</th><th class=n>Before</th><th class=n>After</th>"
        f"<th class=n>Saved</th><th class=n></th></tr>{shows}</table>"
        f"<h2>Latest {len(rows)} conversions</h2><table><tr><th>Date</th><th>File</th><th class=n>Before</th>"
        f"<th class=n>After</th><th class=n>Saved</th><th class=n>kbps</th></tr>{''.join(rows)}</table>"
        f"{after}</body></html>")


# --------------------------------------------------------------------------
# Skipped files and why (issue #21)
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Skipped:
    path: str
    code: str
    message: str
    size: int
    date: str


class SkipLog:
    """{path: why it is skipped} in a small SQLite file. A file that is later queued or
    converted is removed, so the list shows what is skipped now. Never fails the caller:
    a locked or broken database only loses that one update."""

    def __init__(self, path: str) -> None:
        self.path = path

    def _connect(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10)
        db.execute("CREATE TABLE IF NOT EXISTS skipped (path TEXT PRIMARY KEY, code TEXT NOT NULL, "
                   "message TEXT NOT NULL, size INTEGER NOT NULL DEFAULT 0, date TEXT NOT NULL)")
        return db

    def record(self, path: str, code: str, message: str, size: int = 0) -> None:
        if code not in SKIP_REASONS:
            logger.warning("Unknown skip reason %r for '%s'", code, path)
            return
        try:
            with closing_db(self._connect()) as db:
                same = db.execute("SELECT 1 FROM skipped WHERE path = ? AND code = ? AND message = ? AND size = ?",
                                  (path, code, message, size)).fetchone()
                if same:  # every library scan re-tests every file: don't rewrite what is known
                    return
                db.execute("INSERT INTO skipped (path, code, message, size, date) VALUES (?, ?, ?, ?, ?) "
                           "ON CONFLICT(path) DO UPDATE SET code = excluded.code, message = excluded.message, "
                           "size = excluded.size, date = excluded.date",
                           (path, code, message, size, time.strftime("%Y-%m-%d %H:%M:%S")))
        except (sqlite3.Error, OSError) as e:
            logger.warning("Could not record skip of '%s': %s", path, e)

    def forget(self, path: str) -> None:
        try:
            with closing_db(self._connect()) as db:
                db.execute("DELETE FROM skipped WHERE path = ?", (path,))
        except (sqlite3.Error, OSError) as e:
            logger.warning("Could not forget skip of '%s': %s", path, e)

    def counts(self) -> List[Tuple[str, int]]:
        """(code, files) per reason, most files first."""
        if not os.path.exists(self.path):
            return []
        try:
            with closing_db(self._connect()) as db:
                rows = db.execute("SELECT code, COUNT(*) FROM skipped GROUP BY code ORDER BY COUNT(*) DESC, code")
                return [(str(code), int(n)) for code, n in rows]
        except (sqlite3.Error, OSError) as e:
            logger.warning("Could not read %s: %s", self.path, e)
            return []

    def items(self, code: str, limit: int = 50) -> List[Skipped]:
        """The latest `limit` files skipped for this reason."""
        if not os.path.exists(self.path):
            return []
        try:
            with closing_db(self._connect()) as db:
                rows = db.execute("SELECT path, code, message, size, date FROM skipped WHERE code = ? "
                                  "ORDER BY date DESC, path LIMIT ?", (code, limit))
                return [Skipped(str(p), str(c), str(m), int(sz), str(d)) for p, c, m, sz, d in rows]
        except (sqlite3.Error, OSError) as e:
            logger.warning("Could not read %s: %s", self.path, e)
            return []


class closing_db:
    """`with` for a connection that commits on success and always closes
    (sqlite3's own context manager commits but leaves it open)."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    def __enter__(self) -> sqlite3.Connection:
        return self.db

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            if exc_type is None:
                self.db.commit()
        finally:
            self.db.close()


def skip_log() -> SkipLog:
    return SkipLog(os.path.join(profile_dir(), SKIPPED_FILE))


def short_path(path: str) -> str:
    """'<show>/<file>' (or '<folder>/<file>') for lists."""
    return f"{series_name(path)}/{os.path.basename(path)}"


def skipped_text(log: SkipLog, limit: int = 50) -> str:
    counts = log.counts()
    if not counts:
        return "Skipped: nothing recorded yet."
    lines = [f"Skipped: {sum(n for _, n in counts)} files"]
    for code, n in counts:
        lines.append(f"  {n:6d}  {SKIP_REASONS.get(code, code)}")
        for item in log.items(code, limit):
            lines.append(f"            {short_path(item.path)}  ({item.message})")
    return "\n".join(lines)


def skipped_html(log: SkipLog, limit: int = 50) -> str:
    esc = html.escape
    counts = log.counts()
    if not counts:
        return "<h2>Skipped</h2><p class=dim>Nothing recorded yet. Files show up here as library scans test them.</p>"
    summary = "".join(f"<tr><td>{esc(SKIP_REASONS.get(code, code))}</td><td class=n>{n}</td></tr>"
                      for code, n in counts)
    sections = []
    for code, n in counts:
        rows = "".join(
            f"<tr><td>{esc(short_path(i.path))}</td><td>{esc(i.message)}</td>"
            f"<td class=n>{esc(human_size(i.size)) if i.size else ''}</td><td>{esc(i.date)}</td></tr>"
            for i in log.items(code, limit))
        more = f" (latest {limit})" if n > limit else ""
        sections.append(f"<details><summary>{esc(SKIP_REASONS.get(code, code))}: {n} files{more}</summary>"
                        f"<table><tr><th>File</th><th>Why</th><th class=n>Size</th><th>When</th></tr>{rows}</table>"
                        "</details>")
    return (f"<h2>Skipped: {sum(n for _, n in counts)} files</h2><table><tr><th>Reason</th>"
            f"<th class=n>Files</th></tr>{summary}</table>{''.join(sections)}")


# --------------------------------------------------------------------------
# Progress: Unmanic's own queue and history (issue #20)
# --------------------------------------------------------------------------
PROGRESS_SCRIPT = """
<script>
(function () {
  function count(url) {
    return fetch(url, {method: "POST", headers: {"Content-Type": "application/json"},
                       body: JSON.stringify({start: 0, length: 1})})
      .then(function (r) { if (!r.ok) { throw new Error(r.status); } return r.json(); });
  }
  function set(id, text) { document.getElementById(id).textContent = text; }
  function refresh() {
    Promise.all([count("/unmanic/api/v2/pending/tasks"), count("/unmanic/api/v2/history/tasks")])
      .then(function (res) {
        var queued = res[0].recordsTotal || 0, done = res[1].recordsTotal || 0;
        var ok = res[1].successCount || 0, failed = res[1].failedCount || 0;
        var pct = done + queued ? Math.round(100 * done / (done + queued)) : 100;
        set("bs-queued", queued); set("bs-done", done); set("bs-ok", ok); set("bs-failed", failed);
        set("bs-pct", pct + "%");
        document.getElementById("bs-bar").style.width = pct + "%";
        document.getElementById("bs-counts").hidden = false;
        document.getElementById("bs-unavailable").hidden = true;
      })
      .catch(function () {
        document.getElementById("bs-counts").hidden = true;
        document.getElementById("bs-unavailable").hidden = false;
      });
  }
  refresh();
  setInterval(refresh, 30000);
})();
</script>
"""


def progress_html(converted_files: int) -> str:
    """Queued and completed tasks, read by the page from Unmanic's v2 API (same origin),
    so the plugin needs no HTTP client or credentials. Fails to a short note."""
    return (
        "<h1>Progress</h1>"
        "<div id=bs-counts hidden><div class=big id=bs-pct>…</div>"
        "<div class=bar><div id=bs-bar></div></div>"
        "<div class=dim>Queued <b id=bs-queued>…</b> · completed <b id=bs-done>…</b> "
        "(<span id=bs-ok>…</span> succeeded, <span id=bs-failed>…</span> failed) · "
        f"converted by Bitrate Shrink <b>{converted_files}</b> files</div>"
        "<p class=dim>Completed counts the task history Unmanic still keeps.</p></div>"
        "<p id=bs-unavailable class=dim>Task counts unavailable "
        f"(Unmanic's API did not answer). Converted by Bitrate Shrink: {converted_files} files.</p>"
        + PROGRESS_SCRIPT)


def panel_html(records: Mapping[str, Mapping[str, Any]], log: SkipLog) -> str:
    """The whole Data Panel: progress, Total Space Saved, then the skipped files."""
    return space_saved_html(records, before=progress_html(space_saved(records).files),
                            after=skipped_html(log))


def render_frontend_panel(data: RunnerData, **kwargs: Any) -> RunnerData:
    """Unmanic Data Panel (Data Panels menu): progress, Total Space Saved and skipped files."""
    data["content_type"] = "text/html"
    data["content"] = panel_html(load_converted(), skip_log())
    return data


# Lines the post-processor logs: "Replacing '<source>': 1234 MB -> 567 MB"
REPLACING_LINE = re.compile(r"Replacing '(?P<source>.+?)': (?P<before>\d+) MB -> (?P<after>\d+) MB")


def sizes_from_log(lines: Sequence[str]) -> Dict[str, Tuple[int, int]]:
    """{source path: (bytes before, bytes after)} from Unmanic log lines, accurate to 1 MB."""
    found: Dict[str, Tuple[int, int]] = {}
    for line in lines:
        m = REPLACING_LINE.search(line)
        if m:
            found[m.group("source")] = (int(m.group("before")) * 1_000_000, int(m.group("after")) * 1_000_000)
    return found


def _episode_key(path: str) -> Optional[Tuple[str, str]]:
    m = EPISODE.search(os.path.basename(path))
    return (os.path.dirname(path), re.sub(r"[ ._-]", "", m.group(0)).upper()) if m else None


def backfill_sizes(records: Mapping[str, JsonDict], logged: Mapping[str, Tuple[int, int]],
                   size_of: Callable[[str], Optional[int]]) -> Tuple[Dict[str, JsonDict], List[str]]:
    """Fill in missing sizes: the new size from the file itself, the original size from a
    logged 'Replacing' line for the same source (or the same folder and episode, for records
    without a source). Never changes a size that is already recorded. Returns the records and
    the output paths that changed."""
    by_episode: Dict[Tuple[str, str], Tuple[int, int]] = {}
    for logged_source, logged_sizes in logged.items():
        logged_key = _episode_key(logged_source)
        if logged_key:
            by_episode[logged_key] = logged_sizes
    out: Dict[str, JsonDict] = {}
    changed: List[str] = []
    for path, record in records.items():
        new = dict(record)
        if _size(new.get("size")) is None:
            current = size_of(path)
            if current:
                new["size"] = current
        if _size(new.get("source_size")) is None:
            source = new.get("source")
            key = _episode_key(path)
            sizes = logged.get(source) if isinstance(source, str) else None
            if sizes is None and key is not None:
                sizes = by_episode.get(key)
            if sizes is not None:
                new["source_size"] = sizes[0]
                new["source_size_estimated"] = True
                if _size(new.get("size")) is None:
                    new["size"] = sizes[1]
        if new != record:
            changed.append(path)
        out[path] = new
    return out, changed


def _file_size(path: str) -> Optional[int]:
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def run_backfill(log_paths: Sequence[str]) -> List[str]:
    """CLI: fill missing sizes in converted.json from the files and the given Unmanic logs."""
    lines: List[str] = []
    for log_path in log_paths:
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                lines.extend(f)
        except OSError as e:
            print(f"Skipping {log_path}: {e}")
    records = load_converted()
    updated, changed = backfill_sizes(records, sizes_from_log(lines), _file_size)
    if changed:
        tmp = _converted_file() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(updated, f, indent=1, sort_keys=True)
        os.replace(tmp, _converted_file())
    write_space_saved(updated)
    for path in changed:
        print(f"Filled sizes: {path}")
    print(space_saved_text(updated))
    return changed


def output_tag(raw: Optional[JsonDict]) -> Optional[JsonDict]:
    """The settings a file was converted with, from its BITRATE_SHRINK tag, or None
    if this flow did not write it."""
    tags = ((raw or {}).get("format") or {}).get("tags") or {}
    for key, value in tags.items() if isinstance(tags, dict) else []:
        if str(key).upper() == OUTPUT_TAG:
            try:
                parsed = json.loads(str(value))
            except ValueError:
                return {"tag": str(value)}
            return parsed if isinstance(parsed, dict) else {"tag": str(value)}
    return None


def converted_reason(path: str, size: int, raw: Optional[JsonDict]) -> Optional[str]:
    """Why a file is an output of this flow (so it must not be converted again), or None."""
    record = load_converted().get(path)
    if record is not None and record.get("size") == size:
        return f"Already converted by this flow at {record.get('kbps', record.get('video_kbps', '?'))} kbps"
    tag = output_tag(raw)
    if tag is not None:
        return f"Already converted by this flow at {tag.get('kbps', '?')} kbps (tagged)"
    return None


# --------------------------------------------------------------------------
# Probing and the bitrate rule
# --------------------------------------------------------------------------
def probe(path: str) -> Optional[JsonDict]:
    cmd = ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", path]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    try:
        parsed = json.loads(res.stdout.decode("utf-8", "replace"))
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _stream_bps(stream: JsonDict) -> float:
    """Bitrate of one stream: bit_rate, or the MKV statistics tag BPS."""
    bps = _num(stream.get("bit_rate"))
    if bps:
        return bps
    tags: JsonDict = stream.get("tags") or {}
    for key in ("BPS", "BPS-eng", "bps"):
        if key in tags:
            return _num(tags[key])
    return 0.0


def analyse(info: Optional[JsonDict]) -> Optional[VideoInfo]:
    """Describe the file, or None if it is not a usable video."""
    if not info:
        return None
    streams: List[JsonDict] = info.get("streams") or []
    fmt: JsonDict = info.get("format") or {}
    video = [s for s in streams if s.get("codec_type") == "video"
             and s.get("codec_name") not in COVER_CODECS
             and not (s.get("disposition") or {}).get("attached_pic")]
    if not video:
        return None
    v = video[0]
    duration = _num(fmt.get("duration")) or _num(v.get("duration"))
    size = _num(fmt.get("size"))
    total_bps = _num(fmt.get("bit_rate")) or ((size * 8 / duration) if duration else 0.0)

    audio_bps = 0.0
    audio_estimated = False
    tracks: List[AudioTrack] = []
    for a in (s for s in streams if s.get("codec_type") == "audio"):
        bps = _stream_bps(a)
        if total_bps and bps > total_bps * 1.02:
            bps = 0.0  # impossible: a stale stats tag copied from an earlier source
        tracks.append(AudioTrack(codec=str(a.get("codec_name") or ""), profile=str(a.get("profile") or ""),
                                 channels=int(_num(a.get("channels"))), bps=bps))
        if not bps:  # no bitrate in the container: guess per channel
            bps = float(AUDIO_BPS_PER_CHANNEL_GUESS * (int(_num(a.get("channels"))) or 2))
            audio_estimated = True
        audio_bps += bps

    video_bps = _stream_bps(v)
    source = "stream"
    stale = bool(video_bps and total_bps and video_bps > total_bps * 1.02)
    if stale:  # impossible: a stream tag copied from an earlier source (stale MKV BPS)
        video_bps = 0.0
    if not video_bps:
        video_bps = max(total_bps - audio_bps, 0.0)
        source = ("stale stream tag, " if stale else "") + "total-minus-audio" + \
            (" (audio estimated)" if audio_estimated else "")

    return VideoInfo(
        codec=str(v.get("codec_name") or ""),
        pix_fmt=str(v.get("pix_fmt") or ""),
        width=int(_num(v.get("width"))),
        height=int(_num(v.get("height"))),
        duration=duration,
        size=size,
        total_bps=total_bps,
        audio_bps=audio_bps,
        video_bps=video_bps,
        bitrate_source=source,
        fps=frame_rate(v),
        audio=tuple(tracks),
    )


def link_count(path: str) -> int:
    """Number of hardlinks to the file's data (1 = no other links)."""
    try:
        return os.stat(path).st_nlink
    except OSError:
        return 1


def hardlink_reason(path: str, cfg: Config) -> Optional[str]:
    """A reason to leave the file alone, if it shares its data with another link.

    A hardlinked file shares its data with a torrent client's copy. Converting it is
    safe (Unmanic removes the library link and moves the new file in, so the seeded
    data is never written to), but no space is freed until the torrent goes, and
    meanwhile the new file takes extra space."""
    if not cfg.skip_hardlinked:
        return None
    links = link_count(path)
    return f"file has {links} hardlinks (probably still seeding)" if links > 1 else None


def decide(info: Optional[VideoInfo], cfg: Config) -> Decision:
    if info is None:
        return Decision(False, "not a video file or could not be probed", code="not_video")
    if info.duration < cfg.min_duration_seconds:
        return Decision(False, f"shorter than {cfg.min_duration_seconds:g}s", code="too_short")
    if info.video_bps <= 0:
        return Decision(False, "video bitrate unknown", code="bitrate_unknown")
    if info.tier == "4k" and cfg.skip_4k:
        return Decision(False, f"{info.width}x{info.height} is 4K, and 4K is skipped", code="4k")
    target = cfg.target_for(info.tier)
    threshold = target * 1000 * (1 + cfg.leeway_percent / 100)
    summary = f"video {info.video_bps / 1000:.0f} kbps"
    if info.video_bps > threshold:
        return Decision(True, f"{summary} is above {threshold / 1000:.0f} kbps ({info.tier_label} tier)", target)
    within = f"{summary} is within {threshold / 1000:.0f} kbps ({info.tier_label} tier)"

    # The video is fine; the whole file may still be too big because of its audio.
    ceiling = file_ceiling_kbps(info, cfg, target)
    total = info.total_bps / 1000
    if not cfg.audio_reencode or total <= ceiling:
        return Decision(False, f"{within}, whole file {total:.0f} kbps is within {ceiling} kbps", target,
                        code="within_target")
    plan = plan_audio(info.audio, cfg)
    if all(a.copy for a in plan):
        return Decision(False, f"{within}, whole file {total:.0f} kbps is above {ceiling} kbps "
                               "but no audio track is worth re-encoding", target, code="no_audio_to_reencode")
    saving = 100 * (1 - estimated_new_bps(info, 0, plan) / info.total_bps)
    if saving < cfg.min_saving_percent:
        return Decision(False, f"{within}, whole file {total:.0f} kbps is above {ceiling} kbps "
                               f"but re-encoding the audio saves only ~{saving:.0f}%", target,
                        code="audio_saving_too_small")
    return Decision(True, f"{within}, but the whole file {total:.0f} kbps is above {ceiling} kbps: "
                          f"re-encoding the audio saves ~{saving:.0f}%", target, encode_video=False)


def file_ceiling_kbps(info: VideoInfo, cfg: Config, target_kbps: int) -> int:
    """Most a whole file should take: the tier target plus one re-encoded track, so
    2192 kbps (~1 GB/h) for stereo and 2384 kbps (~1.1 GB/h) for surround at 1080p."""
    if not info.audio:
        return target_kbps
    return target_kbps + cfg.audio_target_for(max(t.channels for t in info.audio))


def estimated_new_bps(info: VideoInfo, video_kbps: int, plan: Sequence[AudioAction]) -> float:
    """Whole-file bitrate after the job: the video at `video_kbps` (0 = copied), the audio
    as planned, and everything else (subtitles, container overhead) as now."""
    other = max(info.total_bps - info.video_bps - info.audio_bps, 0.0)
    video = video_kbps * 1000.0 if video_kbps else info.video_bps
    return video + audio_bps_after(info.audio, plan) + other


def estimated_new_size(info: VideoInfo, target_kbps: int, cfg: Optional[Config] = None) -> float:
    plan = plan_audio(info.audio, cfg) if cfg is not None else [AudioAction("copy")] * len(info.audio)
    audio = audio_bps_after(info.audio, plan) if info.audio else info.audio_bps
    video = target_kbps * 1000.0 if target_kbps else info.video_bps
    return (video + audio) * info.duration / 8


# --------------------------------------------------------------------------
# ffmpeg command
# --------------------------------------------------------------------------
def output_extension(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    return ext if ext in KEEP_CONTAINER else ".mkv"


def _decode_args(cfg: Config) -> List[str]:
    return ["-hwaccel", "cuda"] if cfg.encoder == "hevc_nvenc" and cfg.hw_decode else []


def video_codec_args(cfg: Config, target_kbps: int) -> List[str]:
    """Encoder and rate control for the first video stream; shared by the full
    encode and the VMAF probe samples, so the probe measures what gets encoded."""
    rate = ["-b:v:0", f"{target_kbps}k",
            "-maxrate:v:0", f"{int(target_kbps * 1.5)}k",
            "-bufsize:v:0", f"{target_kbps * 2}k"]
    if cfg.encoder == "libx265":
        return ["-c:v:0", "libx265", "-preset", cfg.x265_preset, *rate, "-x265-params", "log-level=error"]
    return ["-c:v:0", "hevc_nvenc", "-preset", cfg.nvenc_preset, "-tune", "hq",
            "-rc", "vbr", "-spatial_aq", "1", *rate]


# mkvmerge's statistics tags describe the source stream; `-c copy` of the metadata
# would carry them onto the re-encoded video, where they would be wrong (a 2 Mbps
# encode still claiming 9.7 Mbps). Clear them on the new video stream.
STATS_TAGS: Tuple[str, ...] = ("BPS", "DURATION", "NUMBER_OF_FRAMES", "NUMBER_OF_BYTES", "_STATISTICS_TAGS",
                               "_STATISTICS_WRITING_APP", "_STATISTICS_WRITING_DATE_UTC")


def clear_stats_args() -> List[str]:
    args: List[str] = []
    for key in STATS_TAGS:
        for name in (key, f"{key}-eng"):
            args += ["-metadata:s:v:0", f"{name}="]
    return args


def audio_codec_args(plan: Sequence[AudioAction]) -> List[str]:
    """Per-track encoder args for the re-encoded audio tracks (the rest stay `-c copy`),
    with the source's stale statistics tags cleared on them."""
    args: List[str] = []
    for i, action in enumerate(plan):
        if action.copy:
            continue
        args += [f"-c:a:{i}", action.codec, f"-b:a:{i}", f"{action.kbps}k"]
        if action.channels:
            args += [f"-ac:a:{i}", str(action.channels)]
        for key in STATS_TAGS:
            for name in (key, f"{key}-eng"):
                args += [f"-metadata:s:a:{i}", f"{name}="]
    return args


def build_command(file_in: str, file_out: str, cfg: Config, target_kbps: int,
                  tag: Optional[str] = None, audio: Sequence[AudioAction] = ()) -> List[str]:
    """The full job. `target_kbps` 0 copies the video (an audio-only job); `audio` holds
    one action per audio track of the input, in order (empty = copy them all)."""
    ext = os.path.splitext(file_out)[1].lower()
    cmd: List[str] = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "info", "-stats", "-y"]
    if target_kbps:
        cmd += _decode_args(cfg)
    cmd += ["-i", file_in, "-map", "0:v:0", "-map", "0:a?", "-map", "0:s?"]
    if ext == ".mkv":
        cmd += ["-map", "0:t?"]
    cmd += ["-c", "copy"]
    if target_kbps:
        cmd += video_codec_args(cfg, target_kbps)
        cmd += clear_stats_args()
    cmd += audio_codec_args(audio)

    if ext in (".mp4", ".m4v") and target_kbps:
        cmd += ["-tag:v:0", "hvc1", "-movflags", "+faststart+use_metadata_tags"]
    elif ext in (".mp4", ".m4v"):
        cmd += ["-movflags", "+faststart+use_metadata_tags"]
    if tag:
        cmd += ["-metadata", f"{OUTPUT_TAG}={tag}"]
    cmd += ["-max_muxing_queue_size", "4096", file_out]
    return cmd


# --------------------------------------------------------------------------
# VMAF probe: pick the cheapest bitrate that still looks like the original
# --------------------------------------------------------------------------
def sample_starts(duration: float, count: int, length: float) -> List[float]:
    """Start times of `count` samples of `length` seconds, spread evenly over the
    middle 90% of the file (intros and credits are not typical content). Fewer
    when the file is too short; one from the start if shorter than a sample."""
    if duration <= 0 or count <= 0:
        return []
    if duration <= length:
        return [0.0]
    lead = duration * 0.05
    span = duration * 0.90
    count = max(min(count, int(span // length)), 1)
    slot = span / count
    starts = [lead + slot * i + max(slot - length, 0.0) / 2 for i in range(count)]
    return [round(min(s, duration - length), 3) for s in starts]


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile (like numpy's default) of a non-empty list."""
    if not values:
        raise ValueError("percentile of an empty list")
    ordered = sorted(values)
    rank = (len(ordered) - 1) * min(max(pct, 0.0), 100.0) / 100
    low, high = math.floor(rank), math.ceil(rank)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


@dataclass(frozen=True)
class Score:
    passed: bool
    mean: float
    p5: float
    frames: int


def judge(scores: Sequence[float], cfg: Config) -> Score:
    """Pass/fail for pooled per-frame VMAF scores. Nothing measured is a fail."""
    if not scores:
        return Score(False, 0.0, 0.0, 0)
    mean = sum(scores) / len(scores)
    p5 = percentile(scores, 5)
    return Score(mean >= cfg.vmaf_min_mean and p5 >= cfg.vmaf_min_p5, mean, p5, len(scores))


def parse_vmaf_log(text: str) -> List[float]:
    """Per-frame VMAF scores from a libvmaf JSON log."""
    try:
        data = json.loads(text)
    except ValueError:
        return []
    frames = data.get("frames") if isinstance(data, dict) else None
    scores: List[float] = []
    for frame in frames if isinstance(frames, list) else []:
        metrics = frame.get("metrics") if isinstance(frame, dict) else None
        if isinstance(metrics, dict) and "vmaf" in metrics:
            scores.append(min(max(_num(metrics["vmaf"]), 0.0), 100.0))
    return scores


def ladder(cfg: Config, info: VideoInfo, target_kbps: int) -> List[int]:
    """Bitrates to try, ascending: the ladder's percentages of the tier target,
    keeping only those that still save `min_saving_percent` on the video stream."""
    cap = min(info.video_bps / 1000 * (1 - cfg.min_saving_percent / 100), cfg.ceiling_for(target_kbps))
    rungs = sorted({int(round(target_kbps * pct / 100)) for pct in cfg.probe_ladder})
    return [k for k in rungs if 0 < k <= cap]


def cheapest_passing(rungs: Sequence[int], passes: Callable[[int], bool]) -> Optional[int]:
    """Binary search for the lowest bitrate that passes, assuming a higher bitrate
    never looks worse. Probes about log2(len + 1) rungs. None if none passes."""
    lo, hi = 0, len(rungs) - 1
    best: Optional[int] = None
    while lo <= hi:
        mid = (lo + hi) // 2
        if passes(rungs[mid]):
            best = rungs[mid]
            hi = mid - 1
        else:
            lo = mid + 1
    return best


def _filter_path(path: str) -> str:
    """Escape a path for use as an option value inside an ffmpeg filter graph."""
    return path.replace("\\", "/").replace(":", "\\\\:").replace("'", "\\\\'")


def sample_encode_command(file_in: str, sample_out: str, cfg: Config, kbps: int, start: float) -> List[str]:
    """Encode one sample of the first video stream, as the full encode would."""
    return ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *_decode_args(cfg),
            "-ss", f"{start:.3f}", "-t", f"{cfg.probe_seconds:.3f}", "-i", file_in,
            "-map", "0:v:0", "-an", "-sn", "-dn", *video_codec_args(cfg, kbps), sample_out]


def vmaf_command(ffmpeg: str, reference: str, start: float, length: float, distorted: str,
                 width: int, height: int, log_path: str, threads: int) -> List[str]:
    """Score an encoded sample (starting at 0) against the same stretch of the original."""
    n_threads = threads or (os.cpu_count() or 4)
    # Frames are paired by index, not timestamp: containers round timestamps
    # differently (MKV to 1 ms), and pairing by time then shifts one input by a
    # frame now and then, which wrecks the score on noisy or moving content.
    graph = (f"[0:v:0]settb=1,setpts=N,scale={width}:{height}:flags=bicubic,format=yuv420p[dis];"
             f"[1:v:0]settb=1,setpts=N,format=yuv420p[ref];"
             f"[dis][ref]libvmaf=model=version=vmaf_v0.6.1:n_threads={n_threads}:shortest=1"
             f":log_fmt=json:log_path={_filter_path(log_path)}")
    return [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-i", distorted, "-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", reference,
            "-lavfi", graph, "-an", "-sn", "-dn", "-f", "null", "-"]


def _run(cmd: List[str], timeout: float) -> Tuple[bool, str]:
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    return res.returncode == 0, res.stderr.decode("utf-8", "replace").strip()[-400:]


def score_bitrate(ffmpeg: str, file_in: str, info: VideoInfo, cfg: Config, kbps: int, work_dir: str,
                  log: Optional[List[str]] = None) -> Score:
    """Encode every sample at `kbps`, score it against the original, and judge the
    pooled frames. A sample that fails to encode or score is left out.

    The samples go to a folder of their own under `work_dir`, created here: Unmanic
    creates a task's cache folder only when it runs the task's first command, which
    is after this probe, so `work_dir` may not exist yet."""
    scores: List[float] = []
    os.makedirs(work_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="vmaf-probe-", dir=work_dir) as tmp:
        for i, start in enumerate(sample_starts(info.duration, cfg.probe_samples, cfg.probe_seconds)):
            scores.extend(_score_sample(ffmpeg, file_in, info, cfg, kbps, i, start, tmp, log))
    score = judge(scores, cfg)
    _log(log, f"{kbps} kbps: VMAF mean {score.mean:.2f}, p5 {score.p5:.2f} over {score.frames} frames "
              f"-> {'pass' if score.passed else 'fail'}")
    return score


def _score_sample(ffmpeg: str, file_in: str, info: VideoInfo, cfg: Config, kbps: int, i: int, start: float,
                  tmp: str, log: Optional[List[str]]) -> List[float]:
    """Per-frame VMAF of one probe sample, or [] if it could not be encoded or scored."""
    sample = os.path.join(tmp, f"probe-{kbps}-{i}.mkv")
    log_path = os.path.join(tmp, f"probe-{kbps}-{i}.json")
    ok, err = _run(sample_encode_command(file_in, sample, cfg, kbps, start), 900)
    if ok:
        ok, err = _run(vmaf_command(ffmpeg, file_in, start, cfg.probe_seconds, sample, info.width,
                                    info.height, log_path, cfg.vmaf_threads), 1800)
    if not ok:
        _log(log, f"sample {i + 1} at {kbps} kbps failed: {err}")
        return []
    try:
        with open(log_path, "r", encoding="utf-8") as f:
            return parse_vmaf_log(f.read())
    except OSError:
        return []


def _log(log: Optional[List[str]], message: str) -> None:
    logger.info(message)
    if log is not None:
        log.append(f"bitrate_shrink: {message}\n")


# ---- ffmpeg with libvmaf ---------------------------------------------------
_ffmpeg_cache: Dict[str, bool] = {}


def has_libvmaf(ffmpeg: str) -> bool:
    if ffmpeg not in _ffmpeg_cache:
        ok = False
        try:
            res = subprocess.run([ffmpeg, "-hide_banner", "-filters"], stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, timeout=30)
            ok = res.returncode == 0 and re.search(rb"^\s*\S+\s+libvmaf\s", res.stdout, re.MULTILINE) is not None
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        _ffmpeg_cache[ffmpeg] = ok
    return _ffmpeg_cache[ffmpeg]


def download_ffmpeg(url: str, dest: str) -> None:
    """Fetch a static ffmpeg build (.tar.xz) and extract only its bin/ffmpeg to `dest`."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with tempfile.TemporaryDirectory(dir=os.path.dirname(dest)) as tmp:
        archive = os.path.join(tmp, "ffmpeg.tar.xz")
        with urllib.request.urlopen(url, timeout=120) as resp, open(archive, "wb") as out:
            shutil.copyfileobj(resp, out)
        with tarfile.open(archive, "r:xz") as tar:
            member = next((m for m in tar.getmembers() if m.isfile() and m.name.endswith("/bin/ffmpeg")), None)
            source = tar.extractfile(member) if member is not None else None
            if source is None:
                raise RuntimeError("no bin/ffmpeg in the archive")
            partial = dest + ".part"
            with source, open(partial, "wb") as out:
                shutil.copyfileobj(source, out)
        os.chmod(partial, 0o755)
        os.replace(partial, dest)


def ffmpeg_candidates(base: str) -> List[str]:
    """Known ffmpegs, then this plugin's download, then Quality Check's (a sibling
    profile folder), so the 65 MB build is fetched only once."""
    return [*KNOWN_FFMPEGS,
            os.path.join(base, "ffmpeg-vmaf", "ffmpeg"),
            os.path.join(os.path.dirname(base.rstrip(os.sep)), "quality_check", "ffmpeg-vmaf", "ffmpeg")]


def find_ffmpeg(cfg: Config, base: str, log: Optional[List[str]] = None) -> Optional[str]:
    """An ffmpeg with the libvmaf filter, or None. Downloads one if allowed."""
    if cfg.vmaf_ffmpeg_path:
        return cfg.vmaf_ffmpeg_path if has_libvmaf(cfg.vmaf_ffmpeg_path) else None
    for candidate in ffmpeg_candidates(base):
        if (os.path.sep not in candidate or os.path.exists(candidate)) and has_libvmaf(candidate):
            return candidate
    if not cfg.download_ffmpeg or not cfg.ffmpeg_download_url:
        return None
    local = os.path.join(base, "ffmpeg-vmaf", "ffmpeg")
    _log(log, f"no ffmpeg with libvmaf found, downloading {cfg.ffmpeg_download_url}")
    try:
        download_ffmpeg(cfg.ffmpeg_download_url, local)
    except Exception as e:  # network, disk, archive layout
        _log(log, f"download failed: {e}")
        return None
    _ffmpeg_cache.pop(local, None)
    return local if has_libvmaf(local) else None


# ---- per-show memory (JSON) ------------------------------------------------
def series_name(path: str) -> str:
    """Show name from a Sonarr-style path ('<Show>/Season 01/<episode>' gives
    '<Show>'); anything else, such as a movie folder, is named after its folder."""
    parent = os.path.dirname(os.path.abspath(path))
    if SEASON_DIR.match(os.path.basename(parent)):
        parent = os.path.dirname(parent)
    return os.path.basename(parent) or parent


def frame_rate(stream: JsonDict) -> float:
    """Frames per second from ffprobe's avg_frame_rate (or r_frame_rate), e.g. '24000/1001'."""
    for key in ("avg_frame_rate", "r_frame_rate"):
        num, _, den = str(stream.get(key) or "").partition("/")
        fps = _num(num) / _num(den) if _num(den) else _num(num)
        if 0 < fps < 1000:
            return fps
    return 0.0


def release_group(path: str, info: VideoInfo, cfg: Config) -> str:
    """What must match exactly for a preset to be reused: the show, the source's video
    codec, resolution tier, frame rate and bit depth, and our encoder. The source
    bitrate is matched with a tolerance instead (see Memory.find). Audio is left out:
    it is copied, and has no say in the video bitrate."""
    fps = f"{round(info.fps)}fps" if info.fps else "?fps"
    depth = "10bit" if re.search(r"p1[02]", info.pix_fmt) else "8bit"
    return f"{series_name(path)}|{info.codec}|{info.tier}|{fps}|{depth}|{cfg.encoder}"


@dataclass(frozen=True)
class Preset:
    source_kbps: int  # the source video bitrate it was probed on; reused within the tolerance
    kbps: int         # chosen bitrate; 0 = no bitrate on the ladder passed: leave such files alone
    min_mean: float   # the VMAF limits it was chosen with; other limits mean probe again
    min_p5: float
    target_kbps: int  # the tier target at the time; a changed target means probe again
    episodes: int


class Memory:
    """Presets per release group, in a small JSON file:
    {group: [preset, ...]}, one preset per distinct source bitrate. Written atomically;
    a lost update between two workers only costs one extra probe."""

    def __init__(self, path: str) -> None:
        self.path = path

    def _load(self) -> Dict[str, List[JsonDict]]:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): [p for p in v if isinstance(p, dict)] for k, v in data.items() if isinstance(v, list)}

    def _save(self, data: Dict[str, List[JsonDict]]) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = f"{self.path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, sort_keys=True)
        os.replace(tmp, self.path)

    @staticmethod
    def _preset(raw: JsonDict) -> Optional[Preset]:
        try:
            return Preset(int(raw["source_kbps"]), int(raw["kbps"]), float(raw["min_mean"]), float(raw["min_p5"]),
                          int(raw["target_kbps"]), int(raw.get("episodes", 0)))
        except (KeyError, TypeError, ValueError):
            return None

    def presets(self, group: str) -> List[Preset]:
        return [p for p in (self._preset(raw) for raw in self._load().get(group, [])) if p is not None]

    def find(self, group: str, source_kbps: float, cfg: Config, target_kbps: int) -> Optional[Preset]:
        """The preset whose source bitrate is closest to this file's, if it is within
        the tolerance and was chosen with the current VMAF limits and tier target."""
        usable = [p for p in self.presets(group)
                  if (p.min_mean, p.min_p5, p.target_kbps) == (cfg.vmaf_min_mean, cfg.vmaf_min_p5, target_kbps)
                  and p.source_kbps > 0
                  and abs(source_kbps - p.source_kbps) <= p.source_kbps * cfg.preset_tolerance_percent / 100]
        return min(usable, key=lambda p: abs(source_kbps - p.source_kbps), default=None)

    def used(self, group: str, preset: Preset) -> None:
        """Count one more episode for an existing preset."""
        data = self._load()
        for raw in data.get(group, []):
            if self._preset(raw) == preset:
                raw["episodes"] = preset.episodes + 1
                raw["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                break
        self._save(data)

    def add(self, group: str, source_kbps: int, kbps: int, cfg: Config, target_kbps: int,
            score: Optional[Score]) -> None:
        """Add a newly probed preset next to the existing ones. Nothing is ever replaced:
        presets made with other VMAF limits or another target are only ignored by find(),
        so they count again if those settings come back."""
        data = self._load()
        kept = list(data.get(group, []))
        kept.append({"source_kbps": source_kbps, "kbps": kbps, "min_mean": cfg.vmaf_min_mean,
                     "min_p5": cfg.vmaf_min_p5, "target_kbps": target_kbps, "episodes": 1,
                     "vmaf_mean": round(score.mean, 2) if score else None,
                     "vmaf_p5": round(score.p5, 2) if score else None,
                     "updated": time.strftime("%Y-%m-%dT%H:%M:%S")})
        data[group] = sorted(kept, key=lambda raw: int(_num(raw.get("source_kbps"))))
        self._save(data)


@dataclass(frozen=True)
class Choice:
    kbps: int     # 0 = skip the file: no bitrate on the ladder passed
    reason: str


def choose_bitrate(path: str, info: VideoInfo, cfg: Config, target_kbps: int, work_dir: str,
                   log: Optional[List[str]] = None, base: Optional[str] = None,
                   source_file: Optional[str] = None) -> Choice:
    """The bitrate to encode at: a remembered preset for this kind of release, else
    probed with VMAF (and remembered), else (probe off or no libvmaf) the tier target.
    `path` is the library path (it names the show); `source_file` the file to sample."""
    if not cfg.vmaf_probe:
        return Choice(target_kbps, "VMAF probe off, tier target")
    base = base or profile_dir()
    memory = Memory(os.path.join(base, MEMORY_FILE))
    group = release_group(path, info, cfg)
    source_kbps = int(info.video_bps / 1000)
    known = memory.find(group, source_kbps, cfg, target_kbps)
    if known is not None:
        memory.used(group, known)
        what = f"preset for '{group}' at ~{known.source_kbps} kbps source (this one {source_kbps})"
        ceiling = cfg.ceiling_for(target_kbps)
        if known.kbps > ceiling:
            return Choice(ceiling, f"{what}: {known.kbps} kbps capped at the {ceiling} kbps ceiling")
        if known.kbps:
            return Choice(known.kbps, what)
        return Choice(0, f"{what}: no bitrate on the ladder passed VMAF")

    rungs = ladder(cfg, info, target_kbps)
    if not rungs:
        return Choice(target_kbps, "no ladder bitrate saves enough, tier target")
    ffmpeg = find_ffmpeg(cfg, base, log)
    if ffmpeg is None:
        return Choice(target_kbps, "no ffmpeg with libvmaf, tier target")

    _log(log, f"new release '{group}' at {source_kbps} kbps: probing {', '.join(str(k) for k in rungs)} kbps")
    results: Dict[int, Score] = {}

    def passes(kbps: int) -> bool:
        results[kbps] = score_bitrate(ffmpeg, source_file or path, info, cfg, kbps, work_dir, log)
        return results[kbps].passed

    best = cheapest_passing(rungs, passes)
    if all(s.frames == 0 for s in results.values()):
        # Nothing could be scored (e.g. the GPU encoder failed): don't remember that.
        return Choice(target_kbps, "VMAF probe could not score any sample, tier target")
    memory.add(group, source_kbps, best or 0, cfg, target_kbps, results.get(best) if best else None)
    if best is None:
        return Choice(0, f"no bitrate up to {rungs[-1]} kbps passed VMAF")
    return Choice(best, f"VMAF probe picked {best} kbps")


# --------------------------------------------------------------------------
# Unmanic runners
# --------------------------------------------------------------------------
def on_library_management_file_test(data: RunnerData, **kwargs: Any) -> RunnerData:
    path: str = data["path"]
    if os.path.splitext(path)[1].lower() not in VIDEO_EXTENSIONS:
        return data
    cfg = load_config(data.get("library_id"))
    issues: List[Dict[str, str]] = data.setdefault("issues", [])

    try:
        size_now = os.path.getsize(path)
    except OSError:
        return data
    skips = skip_log()
    linked = hardlink_reason(path, cfg)
    if linked:
        data["add_file_to_pending_tasks"] = False
        issues.append({"id": "bitrate_shrink", "message": f"{linked}: '{path}'"})
        skips.record(path, "hardlinked", linked, size_now)
        return data
    if _load_rejected().get(path) == size_now:
        data["add_file_to_pending_tasks"] = False
        why = "Already tried; the HEVC version did not save enough space"
        issues.append({"id": "bitrate_shrink", "message": f"{why}: '{path}'"})
        skips.record(path, "rejected", why, size_now)
        return data

    shared: JsonDict = data.setdefault("shared_info", {})
    raw: Optional[JsonDict] = shared.get("ffprobe") or probe(path)
    if raw and "ffprobe" not in shared:
        shared["ffprobe"] = raw

    done = converted_reason(path, size_now, raw)
    if done:
        data["add_file_to_pending_tasks"] = False
        issues.append({"id": "bitrate_shrink", "message": f"{done}: '{path}'"})
        skips.record(path, "converted", done, size_now)
        return data

    decision = decide(analyse(raw), cfg)
    data["add_file_to_pending_tasks"] = decision.process
    if decision.process:
        logger.info("Queued '%s': %s", path, decision.reason)
        skips.forget(path)
    else:
        issues.append({"id": "bitrate_shrink", "message": f"{decision.reason}: '{path}'"})
        skips.record(path, decision.code or "not_video", decision.reason, size_now)
    return data


def on_worker_process(data: RunnerData, **kwargs: Any) -> RunnerData:
    data["exec_command"] = []
    data["repeat"] = False
    log: List[str] = data.setdefault("worker_log", [])
    cfg = load_config(data.get("library_id"))
    file_in: str = data["file_in"]

    original_path: str = data.get("original_file_path") or file_in
    linked = hardlink_reason(original_path, cfg)
    if linked:  # it may have been linked again since the file test
        log.append(f"bitrate_shrink: skipping, {linked}")
        skip_log().record(original_path, "hardlinked", linked, _file_size(original_path) or 0)
        return data

    raw = probe(file_in)
    if output_tag(raw) is not None:
        log.append("bitrate_shrink: skipping, already converted by this flow (tagged)\n")
        return data
    info = analyse(raw)
    decision = decide(info, cfg)
    if info is None or not decision.process:
        log.append(f"bitrate_shrink: skipping, {decision.reason}")
        skip_log().record(original_path, decision.code or "not_video", decision.reason,
                          _file_size(original_path) or 0)
        return data

    plan = plan_audio(info.audio, cfg)
    audio_note = "; audio " + ", ".join(f"#{i + 1} {a.label()} ({a.reason})" for i, a in enumerate(plan)) \
        if plan else ""
    data["file_out"] = os.path.splitext(data["file_out"])[0] + output_extension(original_path)
    fields: JsonDict = {"plugin": f"bitrate_shrink {plugin_version()}"}

    if decision.encode_video:
        work_dir = os.path.dirname(os.path.abspath(data["file_out"]))
        choice = choose_bitrate(original_path, info, cfg, decision.target_kbps, work_dir, log, source_file=file_in)
        if not choice.kbps:
            log.append(f"bitrate_shrink: skipping, {choice.reason}\n")
            skip_log().record(original_path, "no_vmaf_pass", choice.reason, _file_size(original_path) or 0)
            return data
        kbps, why = choice.kbps, choice.reason
        fields.update({"kbps": kbps, "max_kbps": cfg.ceiling_for(decision.target_kbps), "encoder": cfg.encoder})
        doing = f"encoding with {cfg.encoder} at {kbps} kbps"
    else:
        kbps, why = 0, "video copied"
        fields.update({"kbps": 0, "video": "copy"})
        doing = "copying the video, re-encoding the audio"
    fields.update({"source_kbps": int(info.video_bps / 1000), "group": release_group(original_path, info, cfg),
                   "why": why})
    if any(not a.copy for a in plan):
        fields["audio"] = [a.label() for a in plan]
    tag = json.dumps(fields, separators=(",", ":"))
    data["exec_command"] = build_command(file_in, data["file_out"], cfg, kbps, tag, plan)
    logger.info("Job for '%s': %s; %s; %s%s", original_path, decision.reason, why, doing, audio_note)
    log.append(f"bitrate_shrink: {decision.reason}; {why}; {doing}{audio_note}\n")
    return data


def on_postprocessor_file_movement(data: RunnerData, **kwargs: Any) -> RunnerData:
    cfg = load_config(data.get("library_id"))
    source: Optional[str] = (data.get("source_data") or {}).get("abspath")
    new_file: Optional[str] = data.get("file_in")
    if not source or not new_file or not os.path.exists(source) or not os.path.exists(new_file):
        return data

    linked = hardlink_reason(source, cfg)
    if linked:  # it may have been linked again since the worker ran
        logger.warning("Keeping original '%s': %s", source, linked)
        data["run_default_file_copy"] = False
        data["copy_file"] = False
        data["remove_source_file"] = False
        return data

    old_size = os.path.getsize(source)
    new_size = os.path.getsize(new_file)
    if new_size > old_size * (1 - cfg.min_saving_percent / 100):
        logger.info("Keeping original '%s': new file is %d%% of original", source, 100 * new_size / old_size)
        data["run_default_file_copy"] = False
        data["copy_file"] = False
        data["remove_source_file"] = False
        _remember_rejected(source, old_size)
        skip_log().record(source, "not_smaller", f"new file is {100 * new_size / old_size:.0f}% of the original",
                          old_size)
        return data

    logger.info("Replacing '%s': %.0f MB -> %.0f MB", source, old_size / 1e6, new_size / 1e6)
    destination: str = data.get("file_out") or source
    renamed = None
    new_raw = probe(new_file)
    new_info = analyse(new_raw)
    if cfg.rename_codec_tag:
        resolution = resolution_label(new_info.width, new_info.height) if new_info else None
        copied = (output_tag(new_raw) or {}).get("video") == "copy"
        codec = copied_codec_tag(new_info.codec if new_info else "") if copied else codec_tag(cfg.encoder)
        renamed = simple_name(destination, cfg.encoder, resolution, codec) if codec else None
    if renamed and not os.path.exists(renamed):
        # Copy the new file to its new name ourselves, skip Unmanic's own copy to the
        # old name, and let Unmanic remove the original (only this link of it).
        logger.info("Renaming '%s' -> '%s'", os.path.basename(destination), os.path.basename(renamed))
        data["copy_file"] = True
        data["file_out"] = renamed
        data["run_default_file_copy"] = False
        data["remove_source_file"] = True
        for old, new in sidecar_renames(source, renamed):
            try:
                os.rename(old, new)
            except OSError as e:
                logger.warning("Could not rename '%s': %s", old, e)
    output = data["file_out"] if data.get("copy_file") and not data.get("run_default_file_copy") else destination
    record: JsonDict = {"video_kbps": int(new_info.video_bps / 1000) if new_info else 0}
    record.update(output_tag(new_raw) or {})
    record.update({"size": new_size, "source": source, "source_size": old_size,
                   "date": time.strftime("%Y-%m-%d %H:%M:%S")})
    skips = skip_log()
    skips.forget(source)
    skips.forget(output)
    try:
        remember_converted(output, record)
        logger.info("Saved %s; %s", human_size(old_size - new_size),
                    space_saved_text(load_converted()).splitlines()[0])
    except OSError as e:
        logger.warning("Could not record '%s' as converted: %s", output, e)
    return data


# --------------------------------------------------------------------------
# Renaming: show, episode, resolution and the new codec
# --------------------------------------------------------------------------
# A video codec tag as release names write it, standing alone between separators.
CODEC_TAG = re.compile(r"(?<![A-Za-z0-9])(?:[xh]\.?26[45]|hevc|avc|xvid|divx|mpeg-?2|vc-?1)(?![A-Za-z0-9])",
                       re.IGNORECASE)


def codec_tag(encoder: Encoder) -> str:
    """The tag Sonarr's {MediaInfo VideoCodec} would write for our output: x265 for
    libx265 (its encoder name is in the stream), h265 for anything else such as NVENC."""
    return "x265" if encoder == "libx265" else "h265"


# Tags for a video stream that was copied, not re-encoded (an audio-only job).
COPIED_CODEC_TAGS: Dict[str, str] = {"hevc": "h265", "h264": "h264", "av1": "av1"}


def copied_codec_tag(codec: str) -> Optional[str]:
    """The name tag for a copied video codec, or None (then the file is not renamed)."""
    return COPIED_CODEC_TAGS.get(codec.lower())


def renamed_path(path: str, encoder: Encoder, codec: Optional[str] = None) -> Optional[str]:
    """The path with every video codec tag in the file name replaced by the new
    codec's, or None if the name has no codec tag (nothing is invented) or is
    already right."""
    folder, name = os.path.split(path)
    stem, ext = os.path.splitext(name)
    new_stem = CODEC_TAG.sub(codec or codec_tag(encoder), stem)
    if new_stem == stem:
        return None
    return os.path.join(folder, new_stem + ext)


# The episode in a file name: S01E02 (or S01E02-E03), 1x02, or an air date.
EPISODE = re.compile(r"(?<![A-Za-z0-9])(?:S\d{1,3}[ ._-]?E\d{1,4}(?:[ ._-]?E\d{1,4})*|\d{1,2}x\d{2,3}"
                     r"|(?:19|20)\d{2}[ ._-]\d{2}[ ._-]\d{2})(?![A-Za-z0-9])", re.IGNORECASE)
RESOLUTION = re.compile(r"(?<![A-Za-z0-9])(\d{3,4})[pi](?![A-Za-z0-9])", re.IGNORECASE)


def resolution_label(width: int, height: int) -> str:
    """'2160p', '1080p', '720p', '576p' or '480p' for a frame size. Width counts too,
    so cropped widescreen (1920x800) is still 1080p."""
    if width > 1920 or height > 1080:
        return "2160p"
    if width > 1280 or height > 720:
        return "1080p"
    if width > 1024 or height > 576:
        return "720p"
    if height > 480:
        return "576p"
    return "480p"


def simple_name(path: str, encoder: Encoder, resolution: Optional[str],
                codec: Optional[str] = None) -> Optional[str]:
    """The file's new name: show and episode (and a Sonarr-style ' - Title'), then
    resolution and codec; release, source, audio and group tags are dropped.
    'Show.S01E02.1080p.WEB.H264-GRP.mkv' -> 'Show.S01E02.1080p.h265.mkv'.

    `resolution` is the new file's; when unknown it is taken from the old name, or
    left out. `codec` overrides the encoder's tag (a copied video keeps its own).
    A name without an episode only gets its codec tag swapped (`renamed_path`).
    None when the name is already right."""
    folder, name = os.path.split(path)
    stem, ext = os.path.splitext(name)
    match = EPISODE.search(stem)
    if not match:
        return renamed_path(path, encoder, codec)
    keep = stem[:match.end()]
    rest = stem[match.end():]
    if rest.startswith(" - ") and "[" in rest:  # Sonarr: 'Show - S01E02 - Title [WEBDL-1080p][x264]'
        title = rest[:rest.index("[")].rstrip(" -")
        keep += title
    sep = "." if " " not in keep and "." in keep else " "
    if resolution is None:
        found = RESOLUTION.search(stem[match.end():])
        resolution = f"{found.group(1)}p" if found else None
    parts = [keep.rstrip(" ._-")] + ([resolution] if resolution else []) + [codec or codec_tag(encoder)]
    new_name = sep.join(parts) + ext
    return None if new_name == name else os.path.join(folder, new_name)


def sidecar_renames(source: str, renamed: str) -> List[Tuple[str, str]]:
    """Files next to the original that belong to it ('<stem>.en.srt', '<stem>.nfo',
    '<stem>-thumb.jpg'), paired with their names after the rename."""
    folder = os.path.dirname(source)
    old_stem = os.path.splitext(os.path.basename(source))[0]
    new_stem = os.path.splitext(os.path.basename(renamed))[0]
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    pairs: List[Tuple[str, str]] = []
    for name in names:
        rest = name[len(old_stem):]
        if not name.startswith(old_stem) or not rest[:1] in (".", "-") or name == os.path.basename(source):
            continue
        if os.path.splitext(name)[1].lower() in VIDEO_EXTENSIONS:
            continue  # another video (e.g. a '-sample.mkv') is not a sidecar
        new = os.path.join(folder, new_stem + rest)
        if not os.path.exists(new):
            pairs.append((os.path.join(folder, name), new))
    return pairs


# --------------------------------------------------------------------------
# Standalone dry-run report
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Candidate:
    path: str
    info: VideoInfo
    target_kbps: int
    estimated_size: float
    links: int

    @property
    def saving(self) -> float:
        return self.info.size - self.estimated_size

    @property
    def seeding(self) -> bool:
        return self.links > 1


def dry_run(root: str, csv_path: Optional[str] = None) -> List[Candidate]:
    cfg = Config.from_mapping(DEFAULTS)
    found: List[Candidate] = []
    scanned = 0
    for dirpath, _dirs, files in os.walk(root):
        for name in sorted(files):
            if os.path.splitext(name)[1].lower() not in VIDEO_EXTENSIONS:
                continue
            path = os.path.join(dirpath, name)
            scanned += 1
            info = analyse(probe(path))
            decision = decide(info, cfg)
            if info is None or not decision.process:
                continue
            est = estimated_new_size(info, decision.target_kbps if decision.encode_video else 0, cfg)
            if est > info.size * (1 - cfg.min_saving_percent / 100):
                continue
            c = Candidate(path, info, decision.target_kbps, est, link_count(path))
            found.append(c)
            print(f"{info.size / 1e9:7.2f} GB -> ~{est / 1e9:5.2f} GB  "
                  f"video {info.video_bps / 1000:5.0f} -> {c.target_kbps:4d} kbps  "
                  f"{info.codec:<5} {info.tier_label:>5}  {'SEEDING ' if c.seeding else ''}{path}", flush=True)

    ready = [c for c in found if not c.seeding]
    seeding = [c for c in found if c.seeding]
    print(f"\nScanned {scanned} video files. {len(found)} are worth re-encoding.")
    for label, group in (("Ready now", ready), ("Still hardlinked/seeding (skipped until unlinked)", seeding)):
        size = sum(c.info.size for c in group)
        saved = sum(c.saving for c in group)
        print(f"  {label}: {len(group)} files, {size / 1e9:.1f} GB -> ~{(size - saved) / 1e9:.1f} GB, "
              f"saving about {saved / 1e9:.1f} GB")

    if csv_path:
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["path", "size_gb", "est_new_gb", "saving_gb", "video_kbps", "target_kbps", "audio_kbps",
                        "codec", "width", "height", "tier", "bitrate_source", "hardlinks"])
            for c in sorted(found, key=lambda c: c.saving, reverse=True):
                i = c.info
                w.writerow([c.path, round(i.size / 1e9, 2), round(c.estimated_size / 1e9, 2), round(c.saving / 1e9, 2),
                            int(i.video_bps / 1000), c.target_kbps, int(i.audio_bps / 1000),
                            i.codec, i.width, i.height, i.tier, i.bitrate_source, c.links])
        print(f"Report written to {csv_path}")
    return found


def _parse_args(argv: List[str]) -> Tuple[str, Optional[str]]:
    if len(argv) < 2:
        print(__doc__)
        sys.exit(1)
    csv_out = argv[argv.index("--csv") + 1] if "--csv" in argv else None
    return argv[1], csv_out


def _take_profile(argv: List[str]) -> List[str]:
    """Remove '--profile DIR' from argv and use DIR for converted.json and space_saved.json."""
    if "--profile" in argv:
        i = argv.index("--profile")
        if i + 1 >= len(argv):
            print("--profile needs a folder, e.g. /config/.unmanic/userdata/bitrate_shrink")
            sys.exit(1)
        os.environ["BITRATE_SHRINK_PROFILE"] = argv[i + 1]
        argv = argv[:i] + argv[i + 2:]
    return argv


if __name__ == "__main__":
    sys.argv = _take_profile(sys.argv)
    if len(sys.argv) > 1 and sys.argv[1] == "--space-saved":
        print(space_saved_text(load_converted()))
    elif len(sys.argv) > 1 and sys.argv[1] == "--skipped":
        print(skipped_text(skip_log()))
    elif len(sys.argv) > 1 and sys.argv[1] == "--backfill-sizes":
        run_backfill(sys.argv[2:])
    else:
        root_dir, csv_file = _parse_args(sys.argv)
        dry_run(root_dir, csv_file)
