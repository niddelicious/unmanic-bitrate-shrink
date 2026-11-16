# Unmanic Bitrate Shrink

An [Unmanic](https://docs.unmanic.app/) plugin that shrinks over-sized video. Anything whose **video** bitrate is above a per-resolution target gets re-encoded to HEVC at that target. The result replaces the original only if it saves real space.

| Tier | Frame size | Default target | Roughly |
| --- | --- | --- | --- |
| 720p | up to 1280x720 | 1200 kbps | 0.6 GB/h |
| 1080p | up to 1920x1080 | 2000 kbps | 1 GB/h |
| 4K | anything larger | 6000 kbps | 3 GB/h |

Width counts as well as height, so cropped widescreen (e.g. 1920x800) uses the 1080p tier.

## How it decides

1. **File test:** a file is queued only if its video bitrate is above its tier's target plus a leeway (default 10%), so nothing is re-encoded to save a few MB. The video bitrate is the stream's own bitrate or MKV `BPS` tag, or else total minus audio. Missing audio bitrates are estimated at 64 kbps per channel.
2. **Worker:** the first video stream is encoded to HEVC with `hevc_nvenc` (NVIDIA GPU, default) or `libx265` (CPU). Audio, subtitles and attachments are copied untouched. MKV and MP4 keep their container; anything else becomes MKV.
3. **Post-processor:** the original is replaced only if the new file is at least 10% smaller. Otherwise the original stays, and the file is remembered (`rejected.json`) so it is not queued again unless its size changes.

Files shorter than 60 seconds (samples, extras) are ignored. Every threshold is configurable in the plugin settings.

### Hardlinks and seeding

If Sonarr/Radarr hardlink downloads into the library, the library file and the torrent client's file are the same data. Re-encoding such a file could rewrite what the client is seeding, and frees no space until the torrent is removed anyway. So files with more than one hardlink are skipped at every stage (file test, worker and post-processor), and are picked up once the torrent is removed. The dry-run report lists them separately.

## Install

1. Copy this folder (`plugin.py`, `info.json`, `description.md`) to `<unmanic config>/.unmanic/plugins/bitrate_shrink/`.
2. Restart the Unmanic container.
3. In the library's plugin flow, enable **Bitrate Shrink** in all three stages: File Test, Worker and Post-processor. Disable other video transcode plugins on that library.

For GPU encoding, the container needs the NVIDIA GPU passed through, with `NVIDIA_DRIVER_CAPABILITIES` including `video`.

## Dry-run report

`plugin.py` also runs on its own and changes nothing. It lists every file it would re-encode and estimates the space saved:

```sh
docker exec unmanic python3 /config/.unmanic/plugins/bitrate_shrink/plugin.py /library/tv --csv /config/bitrate_report.csv
```

## Development

Requires Python 3.8+. Fully type-annotated, and passes `mypy --strict`:

```sh
mypy --strict plugin.py
```
