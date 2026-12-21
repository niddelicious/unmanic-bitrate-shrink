### Bitrate Shrink

Shrinks over-sized video to HEVC at a target bitrate per resolution tier.

| Tier | Frame size | Default target |
| --- | --- | --- |
| 720p | up to 1280x720 | 1200 kbps |
| 1080p | up to 1920x1080 | 2000 kbps (about 1 GB per hour) |
| 4K | anything larger | skipped (6000 kbps if enabled) |

Width counts as well as height, so cropped widescreen (e.g. 1920x800) uses the 1080p tier.

In order:

1. **File test:** queues a file only when its *video* bitrate is above its tier's target plus the leeway (default 30%). 4K files are skipped unless you turn that off, because re-encoding can lose HDR / Dolby Vision and the savings are small.
   - **Whole-file ceiling:** a file whose video is fine is still queued when the *whole file* is above the tier target plus one audio track (2192 kbps, ~1 GB/h, for stereo; 2384 kbps, ~1.1 GB/h, for surround at 1080p) and re-encoding only its audio would save at least 20%. That job copies the video and re-encodes the audio.
2. **Pick the bitrate (before encoding).** If this kind of release already has a **preset**, it is used straight away. Otherwise a **VMAF probe** runs: 6 samples of 10 s are encoded at 50, 65, 80, 100 and 125% of the tier target (1000-2500 kbps for 1080p) and scored against the original, and the cheapest bitrate that passes (mean >= 92 and 5th percentile >= 85) wins. It tries about 3 of them, 1-2 minutes. If none passes, the file is left alone.
3. **Presets:** each probe result is saved in `bitrate_presets.json` for its show + source codec + resolution + frame rate + bit depth + encoder, with the source's video bitrate. A later episode whose source bitrate is within **10%** (a setting) of a preset reuses it without probing. Anything else (another codec, resolution, frame rate or bit depth, or a source bitrate further off, say a 3.5 Mbps WEB-DL next to an 8 Mbps one) gets probed and **added** as a new preset next to the others. A show can have many presets, and none is replaced. Only Quality Check may *raise* one, when a full encode fails its check.
   - **Ceiling:** nothing is ever encoded above **150% of the tier target** (3000 kbps for 1080p, a setting). A preset above it (e.g. one Quality Check raised) is capped, and Quality Check can't raise past it.
4. **Worker:** one full encode of the first video stream to HEVC at that bitrate (`hevc_nvenc` by default, or `libx265`). Subtitles and attachments are copied. MKV and MP4 keep their container; anything else becomes MKV.
   - **Audio** keeps its channel layout: stereo above 192 kbps → **AAC 192**, surround above 384 kbps → **E-AC3 384** (7.1 folds to 5.1). Lossless tracks (TrueHD, DTS-HD MA, FLAC, PCM) are always re-encoded; tracks at (or within 10% of) their target are copied. Turn "audio re-encode" off to copy all audio as before.
5. **Post-processor:** the new file replaces the original only if it is at least 20% smaller. Otherwise the original stays and the file is remembered so it isn't queued again.
   - **Rename:** the file becomes show, episode, resolution and codec, with release tags dropped: `Show.S01E02.1080p.WEB.H264-GRP.mkv` → `Show.S01E02.1080p.h265.mkv` (`x265` for libx265). A Sonarr-style ` - Title` after the episode is kept; a name with no episode only gets its codec tag swapped. Sidecar files with the same name (`.en.srt`, `.nfo`, `-thumb.jpg`) follow, and nothing is ever overwritten. Sonarr picks up the new name at its next rescan of the show. Turn off the rename setting to keep names.
6. **Hardlinks:** files that are still seeding (more than one hardlink) are skipped by default. Converting them would be **safe**: Unmanic removes the library's link and moves the new file in, so the torrent's copy is never touched. But it frees no space until the torrent is removed, and until then the show takes the old *and* the new file. Turn the setting off to convert them anyway (e.g. when qbit_manage cleans up torrents whose library link is gone).
7. **Never twice:** every output is recorded in `converted.json` with the settings it was made with (bitrate, encoder, preset group, source, sizes, date) and tagged inside the file (`BITRATE_SHRINK`). A file in that list at the same size, or with the tag, is never queued again, even after Sonarr renames or moves it.

8. **Total Space Saved:** every record keeps the size before and after, and the running total is shown in Unmanic under **Data Panels → Bitrate Shrink** (total, per show and the latest conversions). It is also written to `space_saved.json` next to `converted.json` after each conversion, and logged with each replaced file. Older records without sizes can be filled in from Unmanic's log (sizes to the nearest MB) and the files themselves; recorded sizes are never changed:

```
python3 /config/.unmanic/plugins/bitrate_shrink/plugin.py --backfill-sizes /config/.unmanic/logs/unmanic.log* --profile /config/.unmanic/userdata/bitrate_shrink
python3 /config/.unmanic/plugins/bitrate_shrink/plugin.py --space-saved --profile /config/.unmanic/userdata/bitrate_shrink
```

9. **Progress:** the panel starts with Unmanic's queued and completed tasks and a progress bar (read from Unmanic's own API by the page, refreshed every 30 s).
10. **Skipped:** the panel ends with every file left alone right now, counted per reason (hardlinked, tried before, already converted, within target, 4K, too short, audio saving too small, no VMAF pass, ...) with the latest 50 files per reason. Kept in `skipped.db`; also `plugin.py --skipped --profile /config/.unmanic/userdata/bitrate_shrink`.

The probe needs an ffmpeg with libvmaf. The one in the Unmanic image has none, so a static build is downloaded once (shared with Quality Check). Without one, the fixed tier target is used.

Enable it in all three stages of the library's plugin flow.

**Dry-run report** (changes nothing):

```
python3 /config/.unmanic/plugins/bitrate_shrink/plugin.py /library/tv --csv /config/bitrate_report.csv
```
