### Quality Check (sampled VMAF)

Checks that a re-encoded file still looks like the original, using Netflix's **VMAF** metric (0-100; 93-95 is "can't tell the difference on a TV"). Put it **after** Bitrate Shrink (or any other re-encoding plugin) in the library's Worker and Post-processor flows.

- **Samples, not the whole file:** 8 clips of 10 s, spread over the middle 90% of the file (intros and credits skipped). That takes a minute or two per episode on the CPU instead of as long as the encode.
- **Pass:** the mean VMAF over all sampled frames is at least **93** and the 5th percentile (the worst 5% of frames) is at least **85**. Both are settings.
- **Fail:** the file is re-encoded once, from the original, at a 25% higher bitrate and checked again. If that fails too, or the higher bitrate would no longer save 20% against the original, the **original is kept**. Bitrate Shrink then sees no saving and won't queue the file again.
- **History per series:** results are stored in SQLite (`history.sqlite` in the plugin's profile folder), keyed by show, source codec, resolution and source bitrate band. After 3 comfortable passes in a row (both scores 2 points above the limits) the series is trusted and only every 5th episode is checked. A series that needed a higher bitrate gets it straight away for its next episodes.
- **ffmpeg with libvmaf:** the ffmpeg in the josh5/unmanic image doesn't have libvmaf, so on first use the plugin downloads a static build (BtbN, GPL, about 65 MB) into its profile folder. You can point it at your own ffmpeg instead, or turn the download off. Without a usable ffmpeg the check is skipped and logged; it never blocks the encode.

Use the same encoder settings as Bitrate Shrink: the retry encodes with them.

**Score two files by hand** (changes nothing):

```
python3 /config/.unmanic/plugins/quality_check/plugin.py ORIGINAL.mkv ENCODED.mkv
```
