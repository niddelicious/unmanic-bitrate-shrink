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
                audio / subtitles / attachments copied untouched
  * post-proc : replace the original only if the new file is <= 80% of its size;
                otherwise keep the original and remember it so it is not retried.
  * hardlinks : files with more than one hardlink (e.g. still seeding in a torrent
                client) are skipped at every stage, so seeded data is never rewritten.

Also runs standalone as a dry-run report (nothing is changed):
  python3 plugin.py /library/tv
  python3 plugin.py /library/tv --csv /config/bitrate_report.csv
"""
from __future__ import annotations

import csv
import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Mapping, Optional, Tuple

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
}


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
        )

    def target_for(self, tier: Tier) -> int:
        return {"720": self.target_kbps_720, "1080": self.target_kbps_1080, "4k": self.target_kbps_4k}[tier]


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
                "skip_hardlinked": {"label": "Skip files with more than one hardlink (e.g. still seeding in a torrent client)"},
                "x265_preset": {
                    "label": "libx265 preset",
                    "input_type": "select",
                    "select_options": [{"value": p, "label": p} for p in
                                       ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower"]],
                },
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
def _state_file() -> str:
    base: Optional[str] = None
    if HAVE_UNMANIC:
        try:
            base = Settings().get_profile_directory()
        except Exception:
            base = None
    if not base:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "rejected.json")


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
    for a in (s for s in streams if s.get("codec_type") == "audio"):
        bps = _stream_bps(a)
        if not bps:  # no bitrate in the container: guess per channel
            bps = float(AUDIO_BPS_PER_CHANNEL_GUESS * (int(_num(a.get("channels"))) or 2))
            audio_estimated = True
        audio_bps += bps

    video_bps = _stream_bps(v)
    source = "stream"
    if not video_bps:
        video_bps = max(total_bps - audio_bps, 0.0)
        source = "total-minus-audio" + (" (audio estimated)" if audio_estimated else "")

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
    )


def link_count(path: str) -> int:
    """Number of hardlinks to the file's data (1 = no other links)."""
    try:
        return os.stat(path).st_nlink
    except OSError:
        return 1


def hardlink_reason(path: str, cfg: Config) -> Optional[str]:
    """A reason to leave the file alone, if it shares its data with another link.

    A hardlinked file is the same data a torrent client may be seeding: re-encoding
    it could rewrite the seeded data, and frees no space until the other link goes."""
    if not cfg.skip_hardlinked:
        return None
    links = link_count(path)
    return f"file has {links} hardlinks (probably still seeding)" if links > 1 else None


def decide(info: Optional[VideoInfo], cfg: Config) -> Decision:
    if info is None:
        return Decision(False, "not a video file or could not be probed")
    if info.duration < cfg.min_duration_seconds:
        return Decision(False, f"shorter than {cfg.min_duration_seconds:g}s")
    if info.video_bps <= 0:
        return Decision(False, "video bitrate unknown")
    if info.tier == "4k" and cfg.skip_4k:
        return Decision(False, f"{info.width}x{info.height} is 4K, and 4K is skipped")
    target = cfg.target_for(info.tier)
    threshold = target * 1000 * (1 + cfg.leeway_percent / 100)
    summary = f"video {info.video_bps / 1000:.0f} kbps"
    if info.video_bps <= threshold:
        return Decision(False, f"{summary} is within {threshold / 1000:.0f} kbps ({info.tier_label} tier)", target)
    return Decision(True, f"{summary} is above {threshold / 1000:.0f} kbps ({info.tier_label} tier)", target)


def estimated_new_size(info: VideoInfo, target_kbps: int) -> float:
    return (target_kbps * 1000 + info.audio_bps) * info.duration / 8


# --------------------------------------------------------------------------
# ffmpeg command
# --------------------------------------------------------------------------
def output_extension(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    return ext if ext in KEEP_CONTAINER else ".mkv"


def build_command(file_in: str, file_out: str, cfg: Config, target_kbps: int) -> List[str]:
    ext = os.path.splitext(file_out)[1].lower()
    rate = ["-b:v:0", f"{target_kbps}k",
            "-maxrate:v:0", f"{int(target_kbps * 1.5)}k",
            "-bufsize:v:0", f"{target_kbps * 2}k"]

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

    if ext in (".mp4", ".m4v"):
        cmd += ["-tag:v:0", "hvc1", "-movflags", "+faststart"]
    cmd += ["-max_muxing_queue_size", "4096", file_out]
    return cmd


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
    linked = hardlink_reason(path, cfg)
    if linked:
        data["add_file_to_pending_tasks"] = False
        issues.append({"id": "bitrate_shrink", "message": f"{linked}: '{path}'"})
        return data
    if _load_rejected().get(path) == size_now:
        data["add_file_to_pending_tasks"] = False
        issues.append({"id": "bitrate_shrink",
                       "message": f"Already tried; the HEVC version did not save enough space: '{path}'"})
        return data

    shared: JsonDict = data.setdefault("shared_info", {})
    raw: Optional[JsonDict] = shared.get("ffprobe") or probe(path)
    if raw and "ffprobe" not in shared:
        shared["ffprobe"] = raw

    decision = decide(analyse(raw), cfg)
    data["add_file_to_pending_tasks"] = decision.process
    if decision.process:
        logger.info("Queued '%s': %s", path, decision.reason)
    else:
        issues.append({"id": "bitrate_shrink", "message": f"{decision.reason}: '{path}'"})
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
        return data

    decision = decide(analyse(probe(file_in)), cfg)
    if not decision.process:
        log.append(f"bitrate_shrink: skipping, {decision.reason}")
        return data

    data["file_out"] = os.path.splitext(data["file_out"])[0] + output_extension(original_path)
    data["exec_command"] = build_command(file_in, data["file_out"], cfg, decision.target_kbps)
    log.append(f"bitrate_shrink: {decision.reason}, encoding with {cfg.encoder} at {decision.target_kbps} kbps")
    return data


def on_postprocessor_file_movement(data: RunnerData, **kwargs: Any) -> RunnerData:
    cfg = load_config(data.get("library_id"))
    source: Optional[str] = (data.get("source_data") or {}).get("abspath")
    new_file: Optional[str] = data.get("file_in")
    if not source or not new_file or not os.path.exists(source) or not os.path.exists(new_file):
        return data

    linked = hardlink_reason(source, cfg)
    if linked:  # last line of defence: never write over data a torrent client shares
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
    else:
        logger.info("Replacing '%s': %.0f MB -> %.0f MB", source, old_size / 1e6, new_size / 1e6)
    return data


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
            est = estimated_new_size(info, decision.target_kbps)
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


if __name__ == "__main__":
    root_dir, csv_file = _parse_args(sys.argv)
    dry_run(root_dir, csv_file)
