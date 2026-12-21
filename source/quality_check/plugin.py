#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Quality Check (sampled VMAF) - Unmanic plugin

An optional final check after Bitrate Shrink. Bitrate Shrink already picks its
bitrate with VMAF on samples before encoding; this plugin scores the finished
file against the original (on samples of the full encode) to catch the rare
episode that looks worse than its probe did.

Rule (defaults):
  * samples   : 8 clips of 10 s, spread over the file (skipping the first and last
                5%, where intros and credits are), scored frame by frame.
  * pass      : mean VMAF >= 92 and 5th percentile >= 85 over all sampled frames.
  * fail      : re-encode once from the original at a higher bitrate (+25%) and
                check again. If that fails too, the original is kept. Either way
                Bitrate Shrink's preset for that release is raised to the higher
                bitrate, so its next episodes are encoded there from the start.
  * spot checks: there is one memory of bitrates, Bitrate Shrink's presets. This
                plugin only counts passes per release (same grouping: show, codec,
                resolution, frame rate, bit depth, source bitrate within 10%), in
                SQLite. After 3 comfortable passes in a row a release is checked
                only every 5th episode; any fail starts the count over.

VMAF needs an ffmpeg built with libvmaf. The ffmpeg in the josh5/unmanic image
(jellyfin-ffmpeg) has none, so by default the plugin downloads a static build
(BtbN, GPL) into its profile folder on first use.

Also runs standalone, to score one pair of files (nothing is changed):
  python3 plugin.py ORIGINAL ENCODED [--ffmpeg PATH]
"""
from __future__ import annotations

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
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterator, List, Literal, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger("Unmanic.Plugin.quality_check")

Encoder = Literal["hevc_nvenc", "libx265"]
Action = Literal["measure", "skip"]
JsonDict = Dict[str, Any]
RunnerData = Dict[str, Any]  # the dict Unmanic passes to (and expects back from) each runner

PLUGIN_ID = "quality_check"
STATE_FILE = "quality_check_state.json"  # per task, in the task's cache directory
COVER_CODECS: FrozenSet[str] = frozenset({"mjpeg", "png", "bmp", "gif", "webp"})
AUDIO_BPS_PER_CHANNEL_GUESS = 64_000
SEASON_DIR = re.compile(r"^(season[\s._-]*\d+|s\d{1,3}|specials?)$", re.IGNORECASE)
BTBN_URL = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz"
# ffmpeg builds that may already have libvmaf, tried in this order before downloading.
KNOWN_FFMPEGS: Tuple[str, ...] = ("ffmpeg", "/usr/lib/btbn-ffmpeg/bin/ffmpeg")

DEFAULTS: Dict[str, Any] = {
    "min_vmaf_mean": 92,
    "min_vmaf_p5": 85,
    "sample_count": 8,
    "sample_seconds": 10,
    "comfort_margin": 2,
    "trusted_after": 3,
    "spot_check_every": 5,
    "retry_step_percent": 25,
    "min_saving_percent": 20,
    "preset_tolerance_percent": 10,
    "encoder": "hevc_nvenc",
    "nvenc_preset": "p5",
    "hw_decode": True,
    "x265_preset": "medium",
    "vmaf_threads": 0,
    "align_frames": 2,
    "ffmpeg_path": "",
    "download_ffmpeg": True,
    "ffmpeg_download_url": BTBN_URL,
}


# --------------------------------------------------------------------------
# Typed configuration
# --------------------------------------------------------------------------
def _num(value: Any) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return 0.0
    return result if math.isfinite(result) else 0.0


def _bool(value: Any) -> bool:
    return str(value).strip().lower() in ("true", "1", "yes", "on")


@dataclass(frozen=True)
class Config:
    min_vmaf_mean: float
    min_vmaf_p5: float
    sample_count: int
    sample_seconds: float
    comfort_margin: float
    trusted_after: int
    spot_check_every: int
    retry_step_percent: float
    min_saving_percent: float
    preset_tolerance_percent: float
    encoder: Encoder
    nvenc_preset: str
    hw_decode: bool
    x265_preset: str
    vmaf_threads: int
    align_frames: int
    ffmpeg_path: str
    download_ffmpeg: bool
    ffmpeg_download_url: str

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "Config":
        def get(key: str) -> Any:
            value = raw.get(key)
            return DEFAULTS[key] if value in (None, "") else value

        encoder: Encoder = "libx265" if get("encoder") == "libx265" else "hevc_nvenc"
        return cls(
            min_vmaf_mean=min(max(_num(get("min_vmaf_mean")), 0.0), 100.0),
            min_vmaf_p5=min(max(_num(get("min_vmaf_p5")), 0.0), 100.0),
            sample_count=max(int(_num(get("sample_count"))), 1),
            sample_seconds=max(_num(get("sample_seconds")), 1.0),
            comfort_margin=max(_num(get("comfort_margin")), 0.0),
            trusted_after=max(int(_num(get("trusted_after"))), 1),
            spot_check_every=max(int(_num(get("spot_check_every"))), 1),
            retry_step_percent=max(_num(get("retry_step_percent")), 1.0),
            min_saving_percent=min(max(_num(get("min_saving_percent")), 0.0), 99.0),
            preset_tolerance_percent=min(max(_num(get("preset_tolerance_percent")), 0.0), 100.0),
            encoder=encoder,
            nvenc_preset=str(get("nvenc_preset")),
            hw_decode=_bool(get("hw_decode")),
            x265_preset=str(get("x265_preset")),
            vmaf_threads=max(int(_num(get("vmaf_threads"))), 0),
            align_frames=min(max(int(_num(get("align_frames"))), 0), 5),
            ffmpeg_path=str(raw.get("ffmpeg_path") or "").strip(),
            download_ffmpeg=_bool(get("download_ffmpeg")),
            ffmpeg_download_url=str(get("ffmpeg_download_url")).strip(),
        )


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
                "min_vmaf_mean": {"label": "Pass if the mean VMAF of the samples is at least (92-95 looks the same on a TV; higher also demands film grain and noise be kept)"},
                "min_vmaf_p5": {"label": "... and the 5th percentile (the worst 5% of frames) is at least"},
                "sample_count": {"label": "Number of samples per file (6-10 is plenty)"},
                "sample_seconds": {"label": "Length of each sample (seconds)"},
                "comfort_margin": {"label": "A pass is 'comfortable' when both scores beat the limits by this much; only comfortable passes build trust in a series"},
                "trusted_after": {"label": "Trust a series after this many comfortable passes in a row"},
                "spot_check_every": {"label": "In a trusted series, check every Nth episode"},
                "retry_step_percent": {"label": "On a fail, re-encode once at this much higher bitrate (%)"},
                "min_saving_percent": {"label": "Don't retry if the higher bitrate would save less than this compared with the original (%)"},
                "preset_tolerance_percent": {"label": "Treat sources within this much of each other's bitrate as the same release (%; use the same as Bitrate Shrink)"},
                "encoder": {
                    "label": "Encoder for the retry (use the same as Bitrate Shrink)",
                    "input_type": "select",
                    "select_options": [
                        {"value": "hevc_nvenc", "label": "hevc_nvenc - NVIDIA GPU (fast)"},
                        {"value": "libx265", "label": "libx265 - CPU (slow, best quality per bit)"},
                    ],
                },
                "nvenc_preset": {
                    "label": "NVENC preset for the retry",
                    "input_type": "select",
                    "select_options": [{"value": f"p{i}", "label": f"p{i}"} for i in range(1, 8)],
                },
                "hw_decode": {"label": "Decode on the GPU for the retry (NVDEC)"},
                "x265_preset": {
                    "label": "libx265 preset for the retry",
                    "input_type": "select",
                    "select_options": [{"value": p, "label": p} for p in
                                       ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower"]],
                },
                "vmaf_threads": {"label": "CPU threads for VMAF (0 = all)"},
                "align_frames": {"label": "Frames to search either way when a sample scores low (0 = off)"},
                "ffmpeg_path": {"label": "ffmpeg with libvmaf (leave empty to find or download one)"},
                "download_ffmpeg": {"label": "Download a static ffmpeg with libvmaf if none is found"},
                "ffmpeg_download_url": {"label": "Where to download it from (a .tar.xz with bin/ffmpeg inside)"},
            }

    HAVE_UNMANIC = True
except ImportError:  # standalone / tests
    HAVE_UNMANIC = False


def load_config(library_id: Optional[int] = None) -> Config:
    if not HAVE_UNMANIC:
        return Config.from_mapping(DEFAULTS)
    settings = Settings(library_id=library_id)
    return Config.from_mapping({key: settings.get_setting(key) for key in DEFAULTS})


def profile_dir() -> str:
    """Folder for the history database and the downloaded ffmpeg."""
    base: Optional[str] = None
    if HAVE_UNMANIC:
        try:
            base = Settings().get_profile_directory()
        except Exception:
            base = None
    if not base:
        base = os.path.dirname(os.path.abspath(__file__))
    return str(base)


# --------------------------------------------------------------------------
# Probing
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class MediaInfo:
    codec: str
    width: int
    height: int
    duration: float   # seconds
    video_bps: float  # stream bitrate, or total minus audio
    pix_fmt: str = ""
    fps: float = 0.0  # 0 = unknown

    @property
    def tier(self) -> str:
        if self.width > 1920 or self.height > 1080:
            return "4k"
        if self.width > 1280 or self.height > 720:
            return "1080"
        return "720"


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
    bps = _num(stream.get("bit_rate"))
    if bps:
        return bps
    tags: JsonDict = stream.get("tags") or {}
    for key in ("BPS", "BPS-eng", "bps"):
        if key in tags:
            return _num(tags[key])
    return 0.0


def analyse(info: Optional[JsonDict], trust_tags: bool = True) -> Optional[MediaInfo]:
    """Describe the first real video stream, or None if there is none.

    Pass trust_tags=False for a file ffmpeg just wrote: ffmpeg copies the source's
    MKV statistics tags (BPS) onto the re-encoded stream, so they are stale there."""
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
    video_bps = _stream_bps(v) if trust_tags else _num(v.get("bit_rate"))
    if not video_bps:
        audio_bps = sum(_stream_bps(a) or float(AUDIO_BPS_PER_CHANNEL_GUESS * (int(_num(a.get("channels"))) or 2))
                        for a in streams if a.get("codec_type") == "audio")
        video_bps = max(total_bps - audio_bps, 0.0)
    return MediaInfo(codec=str(v.get("codec_name") or ""), width=int(_num(v.get("width"))),
                     height=int(_num(v.get("height"))), duration=duration, video_bps=video_bps,
                     pix_fmt=str(v.get("pix_fmt") or ""), fps=frame_rate(v))


def frame_rate(stream: JsonDict) -> float:
    """Frames per second from ffprobe's avg_frame_rate (or r_frame_rate), e.g. '24000/1001'."""
    for key in ("avg_frame_rate", "r_frame_rate"):
        num, _, den = str(stream.get(key) or "").partition("/")
        fps = _num(num) / _num(den) if _num(den) else _num(num)
        if 0 < fps < 1000:
            return fps
    return 0.0


# --------------------------------------------------------------------------
# Samples and scoring
# --------------------------------------------------------------------------
def sample_starts(duration: float, count: int, length: float) -> List[float]:
    """Start times of `count` samples of `length` seconds, spread evenly over the
    middle 90% of the file (intros and credits are not typical content).

    Fewer samples are returned when the file is too short to hold them all apart;
    a file shorter than one sample gives one sample from the start."""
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
    low = math.floor(rank)
    high = math.ceil(rank)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


@dataclass(frozen=True)
class Verdict:
    passed: bool
    comfortable: bool
    mean: float
    p5: float
    frames: int

    def summary(self) -> str:
        word = "PASS" if self.passed else "FAIL"
        return f"{word}: VMAF mean {self.mean:.2f}, p5 {self.p5:.2f} over {self.frames} frames"


def judge(scores: Sequence[float], cfg: Config) -> Verdict:
    """Pass/fail for the pooled per-frame VMAF scores of all samples.
    No scores at all is a fail: a check that measured nothing proves nothing."""
    if not scores:
        return Verdict(False, False, 0.0, 0.0, 0)
    mean = sum(scores) / len(scores)
    p5 = percentile(scores, 5)
    passed = mean >= cfg.min_vmaf_mean and p5 >= cfg.min_vmaf_p5
    comfortable = passed and mean >= cfg.min_vmaf_mean + cfg.comfort_margin \
        and p5 >= cfg.min_vmaf_p5 + cfg.comfort_margin
    return Verdict(passed, comfortable, mean, p5, len(scores))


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
            score = _num(metrics["vmaf"])
            scores.append(min(max(score, 0.0), 100.0))
    return scores


def _filter_path(path: str) -> str:
    """Escape a path for use as an option value inside an ffmpeg filter graph."""
    return path.replace("\\", "/").replace(":", "\\\\:").replace("'", "\\\\'")


def vmaf_command(ffmpeg: str, reference: str, distorted: str, start: float, length: float,
                 width: int, height: int, log_path: str, threads: int, offset: int = 0) -> List[str]:
    """ffmpeg command scoring one sample. Both inputs are seeked to the same time,
    timestamps reset, and the distorted video scaled to the reference size.

    `offset` shifts the pairing by whole frames: at +k the distorted frame i is
    compared with reference frame i+k, at -k with reference frame i-k."""
    n_threads = threads or (os.cpu_count() or 4)
    # Frames are paired by index, not timestamp: containers round timestamps
    # differently (MKV to 1 ms), and pairing by time then shifts one input by a
    # frame now and then, which wrecks the score on noisy or moving content.
    dis_trim = f"trim=start_frame={-offset},setpts=N," if offset < 0 else ""
    ref_trim = f"trim=start_frame={offset},setpts=N," if offset > 0 else ""
    graph = (f"[0:v:0]settb=1,setpts=N,{dis_trim}scale={width}:{height}:flags=bicubic,format=yuv420p[dis];"
             f"[1:v:0]settb=1,setpts=N,{ref_trim}format=yuv420p[ref];"
             f"[dis][ref]libvmaf=model=version=vmaf_v0.6.1:n_threads={n_threads}:shortest=1"
             f":log_fmt=json:log_path={_filter_path(log_path)}")
    seek = ["-ss", f"{start:.3f}", "-t", f"{length:.3f}"]
    return [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
            *seek, "-i", distorted, *seek, "-i", reference,
            "-lavfi", graph, "-an", "-sn", "-dn", "-f", "null", "-"]


def align_offsets(frames: int) -> List[int]:
    """Frame offsets to try, nearest first: 1, -1, 2, -2, ..."""
    return [sign * k for k in range(1, frames + 1) for sign in (1, -1)]


def _mean(scores: List[float]) -> float:
    return sum(scores) / len(scores) if scores else 0.0


def measure(ffmpeg: str, reference: str, distorted: str, ref_info: MediaInfo, cfg: Config,
            log: Optional[List[str]] = None) -> List[float]:
    """Pooled per-frame VMAF scores of all samples. A sample that fails to score is
    logged and left out; if all fail the list is empty (and `judge` fails it).

    Each file is seeked on its own, so a sample can land one frame apart in the
    two files (the encode's timestamps can drift a millisecond or two from the
    source's over an hour). A one-frame shift scores like a terrible encode, so a
    sample that scores below the limit is scored again shifted up to
    `align_frames` frames either way, and the best pairing counts."""
    scores: List[float] = []
    starts = sample_starts(ref_info.duration, cfg.sample_count, cfg.sample_seconds)
    with tempfile.TemporaryDirectory(prefix="quality_check-") as tmp:
        for i, start in enumerate(starts):
            began = time.time()
            sample, err = _score_sample(ffmpeg, reference, distorted, start, ref_info, cfg, 0,
                                        os.path.join(tmp, f"vmaf-{i}.json"))
            if err:
                _log(log, f"sample {i + 1} at {start:.0f}s failed: {err}")
                continue
            best = 0
            if sample and _mean(sample) < cfg.min_vmaf_mean:
                for offset in align_offsets(cfg.align_frames):
                    shifted, _ = _score_sample(ffmpeg, reference, distorted, start, ref_info, cfg, offset,
                                               os.path.join(tmp, f"vmaf-{i}-{offset}.json"))
                    if shifted and _mean(shifted) > _mean(sample):
                        sample, best = shifted, offset
                if best:
                    _log(log, f"sample {i + 1} at {start:.0f}s lined up {best:+d} frame(s)")
            if sample:
                _log(log, f"sample {i + 1} at {start:.0f}s: mean {_mean(sample):.2f}, "
                          f"min {min(sample):.2f} ({len(sample)} frames, {time.time() - began:.0f}s)")
            scores.extend(sample)
    return scores


def _score_sample(ffmpeg: str, reference: str, distorted: str, start: float, ref_info: MediaInfo,
                  cfg: Config, offset: int, log_path: str) -> Tuple[List[float], str]:
    """Per-frame VMAF of one sample at a frame offset, and an error message if it failed."""
    cmd = vmaf_command(ffmpeg, reference, distorted, start, cfg.sample_seconds,
                       ref_info.width, ref_info.height, log_path, cfg.vmaf_threads, offset)
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800)
    except (OSError, subprocess.TimeoutExpired) as e:
        return [], str(e)
    if res.returncode != 0:
        return [], res.stderr.decode("utf-8", "replace").strip()[-400:] or f"exit {res.returncode}"
    try:
        with open(log_path, "r", encoding="utf-8") as f:
            return parse_vmaf_log(f.read()), ""
    except OSError:
        return [], ""


def _log(log: Optional[List[str]], message: str) -> None:
    logger.info(message)
    if log is not None:
        log.append(f"quality_check: {message}\n")


# --------------------------------------------------------------------------
# Finding (or downloading) an ffmpeg with libvmaf
# --------------------------------------------------------------------------
_ffmpeg_cache: Dict[str, bool] = {}


def has_libvmaf(ffmpeg: str) -> bool:
    if ffmpeg not in _ffmpeg_cache:
        try:
            res = subprocess.run([ffmpeg, "-hide_banner", "-filters"], stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, timeout=30)
            _ffmpeg_cache[ffmpeg] = res.returncode == 0 and \
                re.search(rb"^\s*\S+\s+libvmaf\s", res.stdout, re.MULTILINE) is not None
        except (OSError, subprocess.TimeoutExpired):
            _ffmpeg_cache[ffmpeg] = False
    return _ffmpeg_cache[ffmpeg]


def downloaded_ffmpeg_path(base: str) -> str:
    return os.path.join(base, "ffmpeg-vmaf", "ffmpeg")


def download_ffmpeg(url: str, dest: str) -> None:
    """Fetch a static ffmpeg build (.tar.xz) and extract only its bin/ffmpeg to `dest`."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with tempfile.TemporaryDirectory(dir=os.path.dirname(dest)) as tmp:
        archive = os.path.join(tmp, "ffmpeg.tar.xz")
        with urllib.request.urlopen(url, timeout=120) as resp, open(archive, "wb") as out:
            shutil.copyfileobj(resp, out)
        with tarfile.open(archive, "r:xz") as tar:
            member = next((m for m in tar.getmembers() if m.isfile() and m.name.endswith("/bin/ffmpeg")), None)
            if member is None:
                raise RuntimeError("no bin/ffmpeg in the archive")
            source = tar.extractfile(member)
            if source is None:
                raise RuntimeError("could not read bin/ffmpeg from the archive")
            partial = dest + ".part"
            with source, open(partial, "wb") as out:
                shutil.copyfileobj(source, out)
        os.chmod(partial, 0o755)
        os.replace(partial, dest)


def find_ffmpeg(cfg: Config, base: str, log: Optional[List[str]] = None) -> Optional[str]:
    """An ffmpeg that has the libvmaf filter: the configured one, a known one,
    an earlier download, or (if allowed) a fresh download. None if there is none."""
    if cfg.ffmpeg_path:
        return cfg.ffmpeg_path if has_libvmaf(cfg.ffmpeg_path) else None
    local = downloaded_ffmpeg_path(base)
    for candidate in (*KNOWN_FFMPEGS, local):
        if (os.path.sep not in candidate or os.path.exists(candidate)) and has_libvmaf(candidate):
            return candidate
    if not cfg.download_ffmpeg or not cfg.ffmpeg_download_url:
        return None
    _log(log, f"no ffmpeg with libvmaf found, downloading {cfg.ffmpeg_download_url}")
    try:
        download_ffmpeg(cfg.ffmpeg_download_url, local)
    except Exception as e:  # network, disk, archive layout
        _log(log, f"download failed: {e}")
        return None
    _ffmpeg_cache.pop(local, None)
    return local if has_libvmaf(local) else None


# --------------------------------------------------------------------------
# Per-series history (SQLite)
# --------------------------------------------------------------------------
def series_name(path: str) -> str:
    """Show name from a Sonarr-style path: '<Show>/Season 01/<episode>' gives
    '<Show>'. Anything else (e.g. a movie folder) is named after its folder."""
    parent = os.path.dirname(os.path.abspath(path))
    if SEASON_DIR.match(os.path.basename(parent)):
        parent = os.path.dirname(parent)
    return os.path.basename(parent) or parent


def release_group(path: str, source: MediaInfo, encoder: str) -> str:
    """The same grouping as Bitrate Shrink's presets: show, source video codec,
    resolution tier, frame rate and bit depth, and the encoder."""
    fps = f"{round(source.fps)}fps" if source.fps else "?fps"
    depth = "10bit" if re.search(r"p1[02]", source.pix_fmt) else "8bit"
    return f"{series_name(path)}|{source.codec}|{source.tier}|{fps}|{depth}|{encoder}"


def closest_anchor(anchors: Sequence[int], source_kbps: float, tolerance_percent: float) -> Optional[int]:
    """The anchor (a source bitrate a preset was made for) closest to this source,
    if within the tolerance; None means this is a new kind of release."""
    usable = [a for a in anchors if a > 0 and abs(source_kbps - a) <= a * tolerance_percent / 100]
    return min(usable, key=lambda a: abs(source_kbps - a), default=None)


def presets_path(base: str) -> str:
    """Bitrate Shrink's preset file: its profile folder sits next to ours."""
    return os.path.join(os.path.dirname(base.rstrip(os.sep)), "bitrate_shrink", "bitrate_presets.json")


def raise_preset(path: str, group: str, source_kbps: float, kbps: int, tolerance_percent: float,
                 min_mean: Optional[float] = None, used_kbps: int = 0) -> Optional[int]:
    """Raise Bitrate Shrink's preset for this release to `kbps`, so its next episodes
    are encoded at the bitrate that is known to be needed. Returns the preset's old
    bitrate, or None if there is no matching preset (e.g. Bitrate Shrink's probe is off)
    or it is already at least that high. Other presets are left alone.
    A release can have presets from an earlier VMAF bar next to the live one, so among
    those within tolerance the one made with `min_mean`, then the one at `used_kbps`
    (what this file was encoded at), is preferred over merely the closest."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    presets = data.get(group) if isinstance(data, dict) else None
    if not isinstance(presets, list):
        return None
    near = [p for p in presets if isinstance(p, dict) and _num(p.get("source_kbps")) > 0
            and abs(source_kbps - _num(p.get("source_kbps"))) <= _num(p.get("source_kbps")) * tolerance_percent / 100]
    if min_mean is not None and any(_num(p.get("min_mean")) == min_mean for p in near):
        near = [p for p in near if _num(p.get("min_mean")) == min_mean]
    if used_kbps > 0 and any(int(_num(p.get("kbps"))) == used_kbps for p in near):
        near = [p for p in near if int(_num(p.get("kbps"))) == used_kbps]
    preset = min(near, key=lambda p: abs(source_kbps - _num(p.get("source_kbps"))), default=None)
    if preset is None:
        return None
    old = int(_num(preset.get("kbps")))
    if old <= 0 or old >= kbps:
        return None
    preset["kbps"] = kbps
    preset["raised_by_quality_check"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, path)
    return old


@dataclass(frozen=True)
class SeriesEntry:
    key: str
    bitrate_kbps: int     # bitrate this plugin last re-encoded at (log only)
    comfortable_in_row: int
    since_check: int      # episodes skipped since the last measurement
    passes: int
    fails: int


@dataclass(frozen=True)
class Plan:
    action: Action
    reason: str


def plan_check(entry: Optional[SeriesEntry], cfg: Config) -> Plan:
    """Measure this episode, or trust the series and skip it."""
    if entry is None:
        return Plan("measure", "first episode of this release")
    if entry.comfortable_in_row < cfg.trusted_after:
        return Plan("measure", f"release not trusted yet ({entry.comfortable_in_row}/{cfg.trusted_after} comfortable passes)")
    if entry.since_check + 1 >= cfg.spot_check_every:
        return Plan("measure", f"spot check (every {cfg.spot_check_every}th episode of a trusted release)")
    return Plan("skip", f"trusted release, next spot check in {cfg.spot_check_every - entry.since_check - 1} episode(s)")


def _tag_kbps(raw: Optional[JsonDict], field: str) -> int:
    tags = ((raw or {}).get("format") or {}).get("tags") or {}
    for key, value in tags.items() if isinstance(tags, dict) else []:
        if str(key).upper() == "BITRATE_SHRINK":
            try:
                parsed = json.loads(str(value))
            except ValueError:
                return 0
            kbps = parsed.get(field) if isinstance(parsed, dict) else None
            return int(kbps) if isinstance(kbps, (int, float)) and not isinstance(kbps, bool) and kbps > 0 else 0
    return 0


def video_copied(raw: Optional[JsonDict]) -> bool:
    """True when Bitrate Shrink only re-encoded the audio and copied the video
    (its tag says "video": "copy"): there is no new video to measure."""
    tags = ((raw or {}).get("format") or {}).get("tags") or {}
    for key, value in tags.items() if isinstance(tags, dict) else []:
        if str(key).upper() == "BITRATE_SHRINK":
            try:
                parsed = json.loads(str(value))
            except ValueError:
                return False
            return isinstance(parsed, dict) and parsed.get("video") == "copy"
    return False


def encoded_at_kbps(raw: Optional[JsonDict]) -> int:
    """The bitrate the encoding plugin asked for, from its BITRATE_SHRINK tag, or 0.
    NVENC's VBR lands above it (2500 kbps asked came out at ~2620), so the retry is
    based on this, not on the measured bitrate."""
    return _tag_kbps(raw, "kbps")


def ceiling_kbps(raw: Optional[JsonDict]) -> int:
    """Bitrate Shrink's absolute ceiling for this file (its tag's max_kbps), or 0 if unknown."""
    return _tag_kbps(raw, "max_kbps")


def capped_retry_kbps(retry: int, asked_kbps: int, ceiling: int) -> int:
    """The retry bitrate held to the ceiling; 0 if the ceiling leaves no room above
    what was already tried."""
    if retry <= 0 or ceiling <= 0:
        return retry
    capped = min(retry, ceiling)
    return capped if capped > asked_kbps else 0


def retry_kbps(encoded_kbps: float, source_kbps: float, cfg: Config) -> int:
    """Higher bitrate for the one retry, or 0 if it would no longer save enough
    against the original's video bitrate. `encoded_kbps` is the bitrate the failed
    encode was asked for (measured only when that is unknown)."""
    kbps = int(math.ceil(encoded_kbps * (1 + cfg.retry_step_percent / 100)))
    if kbps <= 0 or source_kbps <= 0 or kbps > source_kbps * (1 - cfg.min_saving_percent / 100):
        return 0
    return kbps


class History:
    """Results per series and per check. One short transaction per call, so several
    Unmanic workers can share the file."""

    def __init__(self, path: str) -> None:
        self.path = path
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS series (
                    key TEXT PRIMARY KEY,
                    bitrate_kbps INTEGER NOT NULL DEFAULT 0,
                    comfortable_in_row INTEGER NOT NULL DEFAULT 0,
                    since_check INTEGER NOT NULL DEFAULT 0,
                    passes INTEGER NOT NULL DEFAULT 0,
                    fails INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS checks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL,
                    series_key TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    encoded_kbps INTEGER NOT NULL,
                    vmaf_mean REAL,
                    vmaf_p5 REAL,
                    frames INTEGER NOT NULL,
                    passed INTEGER NOT NULL,
                    checked_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS checks_by_series ON checks(series_key);
            """)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """One transaction: committed on success, rolled back on error, always closed
        (sqlite3's own context manager commits but leaves the connection open)."""
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=30)
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _row(row: Optional[Tuple[Any, ...]]) -> Optional[SeriesEntry]:
        if row is None:
            return None
        return SeriesEntry(str(row[0]), int(row[1]), int(row[2]), int(row[3]), int(row[4]), int(row[5]))

    def get(self, key: str) -> Optional[SeriesEntry]:
        with self._connect() as db:
            row = db.execute("SELECT key, bitrate_kbps, comfortable_in_row, since_check, passes, fails "
                             "FROM series WHERE key = ?", (key,)).fetchone()
        return self._row(row)

    def _upsert(self, db: sqlite3.Connection, entry: SeriesEntry) -> None:
        db.execute("INSERT INTO series (key, bitrate_kbps, comfortable_in_row, since_check, passes, fails, updated_at) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
                   "bitrate_kbps = excluded.bitrate_kbps, comfortable_in_row = excluded.comfortable_in_row, "
                   "since_check = excluded.since_check, passes = excluded.passes, fails = excluded.fails, "
                   "updated_at = excluded.updated_at",
                   (entry.key, entry.bitrate_kbps, entry.comfortable_in_row, entry.since_check,
                    entry.passes, entry.fails, time.time()))

    def record_skip(self, key: str) -> None:
        entry = self.get(key)
        if entry is None:
            return
        with self._connect() as db:
            self._upsert(db, SeriesEntry(key, entry.bitrate_kbps, entry.comfortable_in_row,
                                         entry.since_check + 1, entry.passes, entry.fails))

    def record_check(self, key: str, path: str, stage: str, encoded_kbps: int, verdict: Verdict,
                     raised_kbps: int = 0) -> SeriesEntry:
        """Store one measurement and update the release's pass counts. `raised_kbps`
        is the bitrate this plugin re-encoded at, if any (kept for the log; the
        bitrate memory itself is Bitrate Shrink's preset file)."""
        old = self.get(key) or SeriesEntry(key, 0, 0, 0, 0, 0)
        bitrate = raised_kbps if raised_kbps > 0 else old.bitrate_kbps
        new = SeriesEntry(
            key=key,
            bitrate_kbps=bitrate,
            comfortable_in_row=old.comfortable_in_row + 1 if verdict.comfortable else 0,
            since_check=0,
            passes=old.passes + (1 if verdict.passed else 0),
            fails=old.fails + (0 if verdict.passed else 1),
        )
        with self._connect() as db:
            db.execute("INSERT INTO checks (path, series_key, stage, encoded_kbps, vmaf_mean, vmaf_p5, frames, "
                       "passed, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (path, key, stage, encoded_kbps, verdict.mean, verdict.p5, verdict.frames,
                        int(verdict.passed), time.time()))
            self._upsert(db, new)
        return new

    def trust_key(self, group: str, source_kbps: float, tolerance_percent: float) -> str:
        """Trust is kept per release, like Bitrate Shrink's presets: '<group>|<anchor kbps>',
        reusing an existing anchor within the tolerance, else a new one."""
        with self._connect() as db:
            keys = [str(r[0]) for r in db.execute("SELECT key FROM series WHERE substr(key, 1, ?) = ?",
                                                  (len(group) + 1, group + "|")).fetchall()]
        anchors = [int(_num(k[len(group) + 1:])) for k in keys]
        anchor = closest_anchor(anchors, source_kbps, tolerance_percent)
        return f"{group}|{anchor if anchor is not None else int(source_kbps)}"

    def iter_checks(self, key: str) -> Iterator[Tuple[str, str, float, float, bool]]:
        with self._connect() as db:
            rows = db.execute("SELECT path, stage, vmaf_mean, vmaf_p5, passed FROM checks "
                              "WHERE series_key = ? ORDER BY id", (key,)).fetchall()
        for row in rows:
            yield str(row[0]), str(row[1]), float(row[2] or 0), float(row[3] or 0), bool(row[4])


def history_path(base: str) -> str:
    return os.path.join(base, "history.sqlite")


# --------------------------------------------------------------------------
# Per-task state, kept in the task's cache directory
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class TaskState:
    stage: str          # "retry": this plugin re-encoded the file, measure it now; "final": done
    kbps: int           # bitrate of that re-encode
    measure: bool       # always True for a retry (kept for the state file's format)
    keep_original: bool = False


def read_state(directory: str) -> Optional[TaskState]:
    try:
        with open(os.path.join(directory, STATE_FILE), "r", encoding="utf-8") as f:
            raw = json.load(f)
        return TaskState(str(raw["stage"]), int(raw["kbps"]), bool(raw["measure"]), bool(raw.get("keep_original")))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def write_state(directory: str, state: TaskState) -> None:
    with open(os.path.join(directory, STATE_FILE), "w", encoding="utf-8") as f:
        json.dump({"stage": state.stage, "kbps": state.kbps, "measure": state.measure,
                   "keep_original": state.keep_original}, f)


# --------------------------------------------------------------------------
# Re-encode command (same shape as Bitrate Shrink's)
# --------------------------------------------------------------------------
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


def build_command(file_in: str, file_out: str, cfg: Config, kbps: int) -> List[str]:
    ext = os.path.splitext(file_out)[1].lower()
    rate = ["-b:v:0", f"{kbps}k", "-maxrate:v:0", f"{int(kbps * 1.5)}k", "-bufsize:v:0", f"{kbps * 2}k"]
    cmd: List[str] = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "info", "-stats", "-y"]
    if cfg.encoder == "hevc_nvenc" and cfg.hw_decode:
        cmd += ["-hwaccel", "cuda"]
    cmd += ["-i", file_in, "-map", "0:v:0", "-map", "0:a?", "-map", "0:s?"]
    if ext == ".mkv":
        cmd += ["-map", "0:t?"]
    cmd += ["-c", "copy"]
    if cfg.encoder == "libx265":
        cmd += ["-c:v:0", "libx265", "-preset", cfg.x265_preset, *rate, "-x265-params", "log-level=error"]
    else:
        cmd += ["-c:v:0", "hevc_nvenc", "-preset", cfg.nvenc_preset, "-tune", "hq",
                "-rc", "vbr", "-spatial_aq", "1", *rate]
    cmd += clear_stats_args()
    if ext in (".mp4", ".m4v"):
        cmd += ["-tag:v:0", "hvc1", "-movflags", "+faststart+use_metadata_tags"]
    # Bitrate Shrink's tag: marks the file as an output of this flow, so it is never converted again.
    tag = json.dumps({"plugin": "quality_check retry", "kbps": kbps, "encoder": cfg.encoder}, separators=(",", ":"))
    cmd += ["-metadata", f"BITRATE_SHRINK={tag}"]
    cmd += ["-max_muxing_queue_size", "4096", file_out]
    return cmd


# --------------------------------------------------------------------------
# Unmanic runners
# --------------------------------------------------------------------------
def _keep_original(data: RunnerData, directory: str, original: str, log: List[str], why: str) -> RunnerData:
    """Make the original the task's result, and tell the post-processor not to copy
    anything over it. A size-based plugin such as Bitrate Shrink then sees no saving
    and remembers the file, so it is not queued again."""
    write_state(directory, TaskState("final", 0, False, keep_original=True))
    _log(log, f"keeping the original: {why}")
    data["file_in"] = original
    return data


def on_worker_process(data: RunnerData, **kwargs: Any) -> RunnerData:
    data["exec_command"] = []
    data["repeat"] = False
    log: List[str] = data.setdefault("worker_log", [])
    file_in: str = data["file_in"]
    original: str = data.get("original_file_path") or file_in
    directory = os.path.dirname(os.path.abspath(data.get("file_out") or file_in))

    if os.path.abspath(file_in) == os.path.abspath(original):
        _log(log, "nothing was re-encoded before this plugin, nothing to check")
        return data

    state = read_state(directory)
    if state is not None and state.stage == "final":
        return data
    cfg = load_config(data.get("library_id"))
    source = analyse(probe(original))
    encoded_raw = probe(file_in)
    if state is None and video_copied(encoded_raw):
        _log(log, "the video was copied (only the audio was re-encoded), nothing to check")
        return data
    encoded = analyse(encoded_raw, trust_tags=False)
    if source is None or encoded is None:
        _log(log, "could not probe the original or the new file, skipping the check")
        return data

    base = profile_dir()
    history = History(history_path(base))
    group = release_group(original, source, cfg.encoder)
    key = history.trust_key(group, source.video_bps / 1000, cfg.preset_tolerance_percent)
    entry = history.get(key)
    encoded_kbps = int(encoded.video_bps / 1000)

    if state is None:  # first pass: the encoding plugin's result
        plan = plan_check(entry, cfg)
        if plan.action == "skip":
            history.record_skip(key)
            _log(log, f"not measured: {plan.reason}")
            return data
        _log(log, f"measuring ({plan.reason})")
        return _check(data, cfg, history, key, original, file_in, source, encoded_kbps, directory, log,
                      stage="first", raised_kbps=0, asked_kbps=encoded_at_kbps(encoded_raw),
                      ceiling=ceiling_kbps(encoded_raw))

    # Second pass: this plugin re-encoded the file at a higher bitrate (the retry).
    return _check(data, cfg, history, key, original, file_in, source, encoded_kbps, directory, log,
                  stage=state.stage, raised_kbps=state.kbps)


def _reencode(data: RunnerData, original: str, cfg: Config, kbps: int) -> RunnerData:
    data["file_out"] = os.path.splitext(data["file_out"])[0] + os.path.splitext(data["file_in"])[1]
    data["exec_command"] = build_command(original, data["file_out"], cfg, kbps)
    data["repeat"] = True
    return data


def _check(data: RunnerData, cfg: Config, history: History, key: str, original: str, file_in: str,
           source: MediaInfo, encoded_kbps: int, directory: str, log: List[str],
           stage: str, raised_kbps: int, asked_kbps: int = 0, ceiling: int = 0) -> RunnerData:
    ffmpeg = find_ffmpeg(cfg, profile_dir(), log)
    if ffmpeg is None:
        # Without libvmaf nothing can be judged; don't block the encoding plugin.
        _log(log, "no ffmpeg with libvmaf available (set one in the plugin settings), check skipped")
        return data

    verdict = judge(measure(ffmpeg, original, file_in, source, cfg, log), cfg)
    history.record_check(key, original, stage, encoded_kbps, verdict, raised_kbps)
    _log(log, f"{verdict.summary()} (limits: mean {cfg.min_vmaf_mean:g}, p5 {cfg.min_vmaf_p5:g}; "
              f"video {encoded_kbps} kbps)")
    if verdict.passed:
        return data
    if verdict.frames == 0:
        return _keep_original(data, directory, original, log, "no sample could be scored")
    if stage == "retry":
        return _keep_original(data, directory, original, log, "the retry at a higher bitrate failed too")

    kbps = retry_kbps(asked_kbps or raised_kbps or encoded_kbps, source.video_bps / 1000, cfg)
    if not kbps:
        return _keep_original(data, directory, original, log,
                              f"a higher bitrate would save less than {cfg.min_saving_percent:g}%")
    kbps = capped_retry_kbps(kbps, asked_kbps, ceiling)
    if not kbps:
        return _keep_original(data, directory, original, log,
                              f"already at Bitrate Shrink's {ceiling} kbps ceiling")
    _log(log, f"retrying once at {kbps} kbps")
    group = key.rsplit("|", 1)[0]
    old = raise_preset(presets_path(profile_dir()), group, source.video_bps / 1000, kbps, cfg.preset_tolerance_percent,
                       min_mean=cfg.min_vmaf_mean, used_kbps=asked_kbps)
    if old is not None:
        _log(log, f"raised Bitrate Shrink's preset for '{group}' from {old} to {kbps} kbps for the next episodes")
    write_state(directory, TaskState("retry", kbps, True))
    return _reencode(data, original, cfg, kbps)


def on_postprocessor_file_movement(data: RunnerData, **kwargs: Any) -> RunnerData:
    cache_file: Optional[str] = data.get("file_in")
    if not cache_file:
        return data
    state = read_state(os.path.dirname(os.path.abspath(cache_file)))
    if state is not None and state.keep_original:
        source = (data.get("source_data") or {}).get("abspath")
        logger.info("Keeping original '%s': it failed the quality check", source)
        data["run_default_file_copy"] = False
        data["copy_file"] = False
        data["remove_source_file"] = False
    return data


# --------------------------------------------------------------------------
# Standalone: score one pair of files
# --------------------------------------------------------------------------
def _main(argv: List[str]) -> int:
    args = list(argv[1:])
    ffmpeg_override = ""
    if "--ffmpeg" in args:
        i = args.index("--ffmpeg")
        ffmpeg_override = args[i + 1] if i + 1 < len(args) else ""
        del args[i:i + 2]
    if len(args) != 2:
        print(__doc__)
        return 2
    raw = dict(DEFAULTS)
    raw["ffmpeg_path"] = ffmpeg_override
    cfg = Config.from_mapping(raw)
    reference, distorted = args
    ref = analyse(probe(reference))
    if ref is None:
        print(f"could not probe {reference}")
        return 2
    ffmpeg = find_ffmpeg(cfg, profile_dir())
    if ffmpeg is None:
        print("no ffmpeg with libvmaf found")
        return 2
    lines: List[str] = []
    verdict = judge(measure(ffmpeg, reference, distorted, ref, cfg, lines), cfg)
    print("".join(lines), end="")
    print(verdict.summary())
    return 0 if verdict.passed else 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    sys.exit(_main(sys.argv))
