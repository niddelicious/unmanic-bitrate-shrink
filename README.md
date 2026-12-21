# niddelicious Unmanic plugins

An [Unmanic](https://docs.unmanic.app/) plugin repository. It uses the layout of Unmanic's
[plugin repository template](https://github.com/Unmanic/unmanic-plugins/tree/template): every plugin lives in
`source/<plugin_id>/`, and CI builds them into the `repo` branch, which Unmanic reads.

| Plugin | ID | What it does |
| --- | --- | --- |
| [Bitrate Shrink](#bitrate-shrink) | `bitrate_shrink` | Re-encodes over-sized video to HEVC, keeps the result only if it is smaller |
| [Quality Check](#quality-check) | `quality_check` | Checks a re-encode with sampled VMAF; retries once at a higher bitrate, then keeps the original |

## Using the repository

In Unmanic, go to **Plugins → Add new → Add repository** and add:

```
https://raw.githubusercontent.com/niddelicious/unmanic-bitrate-shrink/repo/repo.json
```

The source lives on [git.nidde.nu](https://git.nidde.nu/Python/unmanic-bitrate-shrink); Forgejo push-mirrors it to
[GitHub](https://github.com/niddelicious/unmanic-bitrate-shrink), and Unmanic reads the `repo` branch from there.

Then install plugins from it like any other repository.

### Installing without the repository

Unmanic doesn't fetch a custom repository itself: its central server at `api.unmanic.app` fetches `repo.json` and hands
it back, and it only accepts repositories hosted on GitHub. For any other host (git.nidde.nu included) it answers 403
with an empty repository, so Unmanic logs "Repo metadata missing name" and lists no plugins, even though the URL opens
fine in a browser. That is why the repository is read from the GitHub mirror.

Install from the zip instead. Download `<plugin_id>/<plugin_id>-<version>.zip` from the `repo` branch, e.g.
`https://git.nidde.nu/Python/unmanic-bitrate-shrink/raw/branch/repo/bitrate_shrink/bitrate_shrink-0.6.0.zip`, and upload
it under **Plugins → Install → Install from zip** in the Unmanic UI (API: `POST /unmanic/api/v2/upload/plugin/file`).
Do the same for each update. Copying files into `.unmanic/plugins/` is **not** enough: Unmanic only lists plugins that
are recorded in its database.

## Layout

```
config.json                     repository id, name and icon
source/<plugin_id>/info.json    plugin metadata; "id" must equal the directory name
source/<plugin_id>/plugin.py    plugin code (plus any other modules it imports)
source/<plugin_id>/description.md, changelog.md, icon.png   optional, shown in Unmanic
source/<plugin_id>/.gitignore   required
scripts/build_repo.py           validates source/ and builds the repository
```

`scripts/build_repo.py` writes `repo.json`, `repo.json.md5` and, per plugin, `<plugin_id>/<plugin_id>-<version>.zip`
plus its metadata files. Plugins can't ship `requirements.txt`, `site-packages` or `settings.json` yet: use the standard
library, as Bitrate Shrink does.

## Adding a new plugin

1. Branch from `main` (`feat/<plugin_id>`).
2. Create `source/<plugin_id>/` (lowercase letters, digits and `_`) with `plugin.py`, `info.json`, `.gitignore` and
   ideally `description.md`. Copy `source/bitrate_shrink/info.json` as a starting point and set `id`, `name`,
   `description`, `tags`, `priorities` (one entry per runner the plugin implements) and `version` (`0.1.0`).
3. Run the checks locally:
   ```sh
   python3 scripts/build_repo.py --check
   python3 scripts/build_repo.py --out /tmp/unmanic-repo     # builds repo.json and the zip
   (cd source/<plugin_id> && mypy --strict .)
   ```
4. Add it to the plugin table above and open a pull request into `main`.

**Changing a plugin:** bump `version` in its `info.json` in the same pull request. CI fails if the files in
`source/<plugin_id>/` differ from an already published zip of that version.

## Plugins

### Bitrate Shrink

Shrinks over-sized video. Anything whose **video** bitrate is above a per-resolution target gets re-encoded to HEVC.
The bitrate is picked per release with VMAF on samples **before** the encode (or reused from a preset), and the result
replaces the original only if it saves real space. The targets below decide which files are queued and centre the
probe's bitrate ladder.

| Tier | Frame size | Default target | Roughly |
| --- | --- | --- | --- |
| 720p | up to 1280x720 | 1200 kbps | 0.6 GB/h |
| 1080p | up to 1920x1080 | 2000 kbps | 1 GB/h |
| 4K | anything larger | skipped by default (6000 kbps if enabled) | 3 GB/h |

Width counts as well as height, so cropped widescreen (e.g. 1920x800) uses the 1080p tier.

#### How it decides

1. **File test:** a file is queued only if its video bitrate is above its tier's target plus a leeway (default 30%), so nothing is re-encoded to save a few MB. 4K files are skipped by default: re-encoding can drop HDR / Dolby Vision, and there are few of them. The video bitrate is the stream's own bitrate or MKV `BPS` tag, or else total minus audio. Missing audio bitrates are estimated at 64 kbps per channel.
   - **Whole-file ceiling (audio):** a file whose video is within the leeway is still queued when the **whole file** is
     above the tier target plus one re-encoded audio track (2192 kbps, about 1 GB/h, for stereo; 2384 kbps, about
     1.1 GB/h, for surround at 1080p) **and** re-encoding its audio alone would save at least 20%. Such a job copies the
     video (no VMAF probe) and only re-encodes the audio.
2. **Pick the bitrate, before encoding:** if the file matches a **preset** (step 3), its bitrate is used straight away.
   Otherwise a **VMAF probe** runs: 6 samples of 10 s are encoded at a ladder of bitrates (50/65/80/100/125% of the
   tier target, without rungs that would save less than 20% against the source) and scored with VMAF against the
   original. A binary search finds the cheapest bitrate that passes (mean >= 92 and 5th percentile >= 85) in about 3
   probes, 1-2 minutes. If nothing passes, the file is left alone (and remembered in `rejected.json`).
3. **Presets per release:** each probe result goes into `bitrate_presets.json` in the plugin's profile folder, grouped by
   `show|source codec|tier|frame rate|bit depth|encoder`, with the source's video bitrate. A later file in the same group
   whose source bitrate is within 10% (`preset_tolerance_percent`) of a preset reuses it; the closest preset wins.
   Anything else is probed and **added** as a new preset, so one show holds one preset per kind of release. Presets are
   never replaced; the only change ever made to one is Quality Check raising its bitrate after a failed full encode.
   Audio isn't part of the grouping: it doesn't affect the video bitrate. Different VMAF limits or a
   different tier target probe again. Delete a preset to force a new probe. Without an ffmpeg with libvmaf (see
   [Quality Check](#ffmpeg-with-libvmaf)), the fixed tier target is used.
4. **Worker:** one full encode of the first video stream to HEVC at that bitrate, with `hevc_nvenc` (NVIDIA GPU, default)
   or `libx265` (CPU). Subtitles and attachments are copied untouched. MKV and MP4 keep their container; anything
   else becomes MKV.
   **Audio** (`audio_reencode`, on by default) keeps each track's channel layout: stereo and mono above 192 kbps go to
   **AAC 192 kbps**, surround above 384 kbps to **E-AC3 384 kbps** (7.1 is folded to 5.1, the most ffmpeg's E-AC3
   encoder takes). Lossless tracks (TrueHD, DTS-HD MA, FLAC, PCM, ALAC) are **always** re-encoded. Tracks at or just
   above their target (within 10%) and lossy tracks without a known bitrate are copied. The plan per track is in the
   worker log and in the file's `BITRATE_SHRINK` tag (`"audio": ["eac3 384", "copy"]`).
5. **Post-processor:** the original is replaced only if the new file is at least 20% smaller. Otherwise the original
   stays, and the file is remembered (`rejected.json`) so it is not queued again unless its size changes.
6. **Rename** (`rename_codec_tag`, on by default): when the original is replaced, the file is renamed to show and
   episode, then resolution and codec, and the release tags (source, audio, REPACK, group, ...) are dropped:
   `Show.S01E02.1080p.WEB.H264-GRP.mkv` becomes `Show.S01E02.1080p.h265.mkv`. The episode is `S01E02` (or
   `S01E02E03`), `1x02` or an air date; a Sonarr-style ` - Title` after it is kept. The resolution is the new file's,
   and the codec is written in Sonarr's `{MediaInfo VideoCodec}` style: `h265` for NVENC, `x265` for libx265. A name
   with no episode only has its codec tag swapped. Sidecar files sharing the name (`<name>.en.srt`, `<name>.nfo`,
   `<name>-thumb.jpg`) follow, and an existing file is never overwritten. The plugin copies the new file to the new
   name, and Unmanic removes the original (only the library's link if it is hardlinked). Sonarr sees the change at
   its next rescan of the show.

7. **Never twice:** every file this flow writes is recorded in `converted.json` (output path -> bitrate, encoder,
   preset group, why that bitrate, source path and size, new size, date) and tagged inside the file
   (`BITRATE_SHRINK`, a JSON value in the MKV/MP4 metadata; Quality Check's retries are tagged too). The file test and
   the worker skip a file that is in `converted.json` at the same size, or that carries the tag, so a conversion is
   never converted again, even after Sonarr renames or moves it. To convert one again anyway, remove its entry and
   strip the tag (`mkvpropedit file.mkv --tags global:`).

Files shorter than 60 seconds (samples, extras) are ignored. Every threshold is configurable in the plugin settings.

##### Hardlinks and seeding

If Sonarr/Radarr hardlink downloads into the library, the library file and the torrent client's file share the same
data. Converting such a file is **safe**: Unmanic writes the new file next to it, removes the library's link and renames
the new file into place, so the torrent's copy is never written to. But it frees nothing while the torrent still holds
the old data, and until the torrent is removed the episode takes the old *and* the new size.

So by default files with more than one hardlink are skipped, and picked up once the torrent is gone. Turn
`skip_hardlinked` off to convert them straight away, for example together with qbit_manage's `noHL` cleanup, which
removes torrents whose library link is gone once they meet their share limits. The dry-run report lists hardlinked
files separately.

#### Install

1. Install **Bitrate Shrink** from this repository in Unmanic (see [Using the repository](#using-the-repository)), or
   upload its zip by hand (see [Installing without the repository](#installing-without-the-repository)).
2. In the library's plugin flow, enable **Bitrate Shrink** in all three stages: File Test, Worker and Post-processor. Disable other video transcode plugins on that library.

For GPU encoding, the container needs the NVIDIA GPU passed through, with `NVIDIA_DRIVER_CAPABILITIES` including `video`.

#### Dry-run report

`plugin.py` also runs on its own and changes nothing. It lists every file it would re-encode and estimates the space saved:

```sh
docker exec unmanic python3 /config/.unmanic/plugins/bitrate_shrink/plugin.py /library/tv --csv /config/bitrate_report.csv
```

#### Total Space Saved

Each conversion is recorded with its size before and after. The running total, per show and the latest
conversions, is in Unmanic under **Data Panels → Bitrate Shrink**, and in `space_saved.json` next to
`converted.json` in `/config/.unmanic/userdata/bitrate_shrink/`. From a shell:

```sh
docker exec unmanic python3 /config/.unmanic/plugins/bitrate_shrink/plugin.py --space-saved --profile /config/.unmanic/userdata/bitrate_shrink
# fill in sizes missing from older records, from Unmanic's log (nearest MB) and the files themselves:
docker exec unmanic sh -c 'python3 /config/.unmanic/plugins/bitrate_shrink/plugin.py --backfill-sizes /config/.unmanic/logs/unmanic.log* --profile /config/.unmanic/userdata/bitrate_shrink'
```

#### Progress and skipped files

The same Data Panel starts with **Progress**: Unmanic's queued and completed tasks (succeeded / failed) and a
progress bar, read by the page from Unmanic's own API (`/unmanic/api/v2/pending/tasks` and `/history/tasks`) and
refreshed every 30 s. If the API does not answer, it says "Task counts unavailable" and shows the rest.

At the bottom, **Skipped** lists every file Bitrate Shrink leaves alone right now: a count per reason and, per reason,
the latest 50 files with the finding. Reasons: still hardlinked, tried before and not 20% smaller, already converted,
not a video, too short, video bitrate unknown, 4K, already within target, over the ceiling with no audio worth
re-encoding, audio re-encode saves too little, no bitrate passed VMAF, and new file not 20% smaller. They are kept in
`skipped.db` (SQLite) in the profile folder; a file that is later queued or converted is removed from it.

```sh
docker exec -u ubuntu unmanic python3 /config/.unmanic/plugins/bitrate_shrink/plugin.py --skipped --profile /config/.unmanic/userdata/bitrate_shrink
```

#### Development

Requires Python 3.8+. Fully type-annotated, and passes `mypy --strict`:

```sh
cd source/bitrate_shrink && mypy --strict .
python3 -m unittest discover -s tests -v    # from the repo root
```

### Quality Check

An **optional** final check on the finished file, with Netflix's **VMAF** metric (0-100; 93-95 is "can't tell the
difference on a TV"). Bitrate Shrink already picks its bitrate with VMAF on samples *before* encoding; Quality Check
scores samples of the *full encode* against the original, to catch an episode that looks worse in full than its probe
did. It runs **after** Bitrate Shrink in the Worker and Post-processor flows.

| Setting | Default | What it does |
| --- | --- | --- |
| Samples | 8 x 10 s | spread over the middle 90% of the file; about a minute per 1080p episode on the CPU |
| Pass | mean >= 92, 5th percentile >= 85 | pooled over every sampled frame; keep them equal to Bitrate Shrink's |
| Retry | +25% bitrate, once | re-encoded from the original; skipped if it would save less than 20% |
| Alignment | 2 frames | a low sample is re-scored shifted up to this many frames either way; 0 = off |
| Trust | 3 comfortable passes, then every 5th episode | per release; "comfortable" = both scores 2 points above the limits |

#### How it decides

1. **Nothing re-encoded:** if no earlier plugin produced a new file, there is nothing to check.
2. **Measure or trust:** releases are grouped exactly like Bitrate Shrink's presets (show, codec, tier, frame rate, bit
   depth, encoder, source bitrate within 10%). A new or untrusted release is always measured; a trusted one only every
   5th episode. `history.sqlite` holds only these pass counts and a log of every check. It stores no bitrates: the one
   memory of bitrates is Bitrate Shrink's presets.
3. **Measure:** each sample is scored with `libvmaf` (model `vmaf_v0.6.1`), frames paired by index. Each file is
   seeked on its own, so late in a long episode a sample can land one frame apart in the two files, which scores like
   a ruined encode (mean around 80, single frames near 25). A sample under the mean limit is therefore scored again
   shifted up to 2 frames either way (setting *Frames to search*), and the best pairing counts.
4. **Fail:** re-encode once from the original at +25% of the bitrate Bitrate Shrink asked for (its tag; the measured bitrate only without one), and raise Bitrate Shrink's preset for that release to the same
   bitrate, so its next episodes start there. If the retry fails too (or no sample could be scored), the task's result
   becomes the original and the post-processor copies nothing over it. Bitrate Shrink then sees no saving and
   remembers the file, so it is not queued again.

#### ffmpeg with libvmaf

The ffmpeg in `josh5/unmanic:latest` is jellyfin-ffmpeg 7.1, which has `vmafmotion` but **not** `libvmaf`. The plugin
looks for `libvmaf` in `ffmpeg`, `/usr/lib/btbn-ffmpeg/bin/ffmpeg` (newer Unmanic images ship one there) and its own
earlier download. If none has it, it downloads the static GPL build from
[BtbN/FFmpeg-Builds](https://github.com/BtbN/FFmpeg-Builds) (about 65 MB) into its profile folder, once. You can set
your own path or turn the download off; without a usable ffmpeg the check is skipped and logged, never blocking.

#### Install

1. Install **Quality Check** from this repository.
2. In the library's plugin flow, enable it in **Worker** and **Post-processor**, ordered **after** Bitrate Shrink.
3. Set its encoder settings to match Bitrate Shrink's (the retry uses them).

Score two files by hand (changes nothing):

```sh
docker exec unmanic python3 /config/.unmanic/plugins/quality_check/plugin.py ORIGINAL.mkv ENCODED.mkv
```

## Git workflow

This repo has only `main`, no `production`: it publishes a plugin repository, it doesn't deploy a server.

1. Branch from `main` as `feat/…`, `fix/…`, `chore/…` or `docs/…`, and open a pull request into `main`.
2. CI (`.forgejo/workflows/ci.yml`) validates every plugin, runs `mypy --strict` and builds the repository on top of
   what is published. Once it passes, squash-merge and delete the branch.
3. A merge that touches `source/`, `config.json` or the build script runs `.forgejo/workflows/publish.yml`. It adds a
   new commit to the `repo` branch (it never force-pushes), so Unmanic picks up the new versions.

`repo` is generated by CI: never commit to it, merge it or delete it. Nobody pushes to `main` directly.

## License

Copyright (C) 2026 Nidde Nedelius

Licensed under the [GNU Affero General Public License v3.0 or later](LICENSE) (`AGPL-3.0-or-later`). You may use, study, change and share it, as long as anything you distribute or run as a network service based on it is shared under the same license, with its source.
