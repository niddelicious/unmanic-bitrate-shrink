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
- **Post-processor:** the original is replaced only if the new file is at least 20% smaller. Otherwise the original stays, and the file is remembered so it is not queued again (until its size changes).
- **Hardlinks:** files with more than one hardlink (for example still seeding in a torrent client) are skipped at every stage, so the seeded data is never rewritten. They are picked up once the torrent is removed. Turn this off in the settings only if you don't hardlink downloads.

Enable it in all three stages of the library's plugin flow.

**Dry-run report** (changes nothing):

```
python3 /config/.unmanic/plugins/bitrate_shrink/plugin.py /library/tv --csv /config/bitrate_report.csv
```
