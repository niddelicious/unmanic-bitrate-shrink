### Quality Check (sampled VMAF)

An **optional** final check. Bitrate Shrink already picks each file's bitrate with VMAF on samples *before* it encodes. This plugin scores the *finished* encode against the original, to catch the rare episode that looks worse in full than its probe samples did. Put it **after** Bitrate Shrink in the Worker and Post-processor flows, or leave it out.

- **Samples of the full encode:** 8 clips of 10 s from the middle 90% of the file, about a minute per episode on the CPU.
- **Pass:** mean VMAF of all sampled frames at least **92** and the 5th percentile (worst 5% of frames) at least **85**. Use the same limits as Bitrate Shrink.
- **Alignment:** a sample under the mean limit is scored again shifted up to 2 frames either way, because seeking each file on its own can land them a frame apart; the best pairing counts.
- **Fail:** the file is re-encoded once, from the original, at +25% of the bitrate it was asked for (not what the encoder overshot to) and checked again. Bitrate Shrink's **preset** for that release is raised to the higher bitrate at the same time, so later episodes are encoded there from the start. The retry never goes above Bitrate Shrink's ceiling (150% of the tier target, 3000 kbps for 1080p). If the file was already at the ceiling, the retry also fails, or +25% would no longer save 20%, the **original is kept**.
- **One memory, not two:** the bitrates live only in Bitrate Shrink's presets. Quality Check just counts passes per release (the same grouping: show, codec, resolution, frame rate, bit depth, source bitrate within 10%). After 3 comfortable passes in a row a release is only spot-checked every 5th episode; a fail starts the count over. The counts are in `history.sqlite`, with a log of every check.
- **ffmpeg with libvmaf:** downloaded once if needed (shared with Bitrate Shrink). Without one, the check is skipped and logged; it never blocks the encode.

Use the same encoder settings and preset tolerance as Bitrate Shrink.

**Score two files by hand** (changes nothing):

```
python3 /config/.unmanic/plugins/quality_check/plugin.py ORIGINAL.mkv ENCODED.mkv
```
