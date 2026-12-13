### Bitrate Shrink

Shrinks over-sized video to HEVC at a target bitrate per resolution tier.

| Tier | Frame size | Default target |
| --- | --- | --- |
| 720p | up to 1280x720 | 1200 kbps |
| 1080p | up to 1920x1080 | 2000 kbps (about 1 GB per hour) |
| 4K | anything larger | skipped (6000 kbps if enabled) |

Width counts as well as height, so cropped widescreen (e.g. 1920x800) uses the 1080p tier.

- **File test:** queues a file only when its *video* bitrate is above its tier's target plus the leeway (default 30%). 4K files are skipped unless you turn that off, because re-encoding can lose HDR / Dolby Vision and the savings are small. The video bitrate comes from the stream's own bitrate or MKV statistics tag, or else total minus audio.
- **Worker:** encodes the first video stream to HEVC (`hevc_nvenc` on the GPU by default, or `libx265`). Audio, subtitles and attachments are copied. MKV and MP4 keep their container; anything else becomes MKV.
- **VMAF probe (on by default):** before the full encode, 6 samples of 10 s are encoded at a ladder of bitrates (50, 65, 80, 100 and 125% of the tier target, so 1000-2500 kbps for 1080p) and scored with VMAF against the original. The cheapest bitrate that passes (mean >= 93 and 5th percentile >= 85) is used for the one full encode. A binary search tries about 3 of them, which takes 1-2 minutes. Rungs that wouldn't save 20% against the source are left out. If none passes, the file is left alone.
- **Presets per release:** each probe result is stored in `bitrate_presets.json` (plugin profile folder) as a preset for its show, source codec, resolution, frame rate, bit depth and encoder, together with the source's video bitrate. A later file of the same kind whose source bitrate is within **10%** (a setting) of a preset reuses it without probing. A different codec, resolution, frame rate or bit depth, or a source bitrate further off (say a 3.5 Mbps WEB-DL next to an 8 Mbps one), is probed and added as a new preset next to the old ones; presets are never replaced. Changing the VMAF limits or the tier target makes it probe again; delete a preset (or the file) to force a new probe. The probe needs an ffmpeg with libvmaf; the one in the Unmanic image has none, so a static build is downloaded once (shared with Quality Check). Without one, the tier target is used as before.
- **Post-processor:** the original is replaced only if the new file is at least 20% smaller. Otherwise the original stays, and the file is remembered so it is not queued again (until its size changes).
- **Hardlinks:** files with more than one hardlink (for example still seeding in a torrent client) are skipped at every stage, so the seeded data is never rewritten. They are picked up once the torrent is removed. Turn this off in the settings only if you don't hardlink downloads.

Enable it in all three stages of the library's plugin flow.

**Dry-run report** (changes nothing):

```
python3 /config/.unmanic/plugins/bitrate_shrink/plugin.py /library/tv --csv /config/bitrate_report.csv
```
