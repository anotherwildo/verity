# Verity — secure CD ripping for Linux

![Verity ripping an album](docs/screenshot.png)

Verity rips audio CDs the way Exact Audio Copy does on Windows: every track is read
with error correction, read again to prove the result is repeatable, checked against
the AccurateRip database, tagged from MusicBrainz and saved as FLAC and/or WAV with a
full extraction log.

## What it does

| Step | How |
|---|---|
| Error-correcting reads | `cdparanoia` in full paranoia mode, with your drive's read offset applied and configurable never-skip retries |
| Test & Copy | Each track is read twice and the CRC32 values compared. If they differ, Verity keeps re-reading until two reads match (up to the limit you set) |
| AccurateRip | AccurateRip v1 and v2 checksums are compared with the online database across every pressing, and the confidence is shown |
| Drive offset | Looked up automatically in AccurateRip's drive list and remembered per drive |
| Metadata | MusicBrainz exact disc-ID lookup with TOC fuzzy fallback, then GnuDB if MusicBrainz has no match. Tags can be edited before ripping |
| Cover art | Fetched from the Cover Art Archive, embedded in the files and saved as `cover.jpg` |
| Output | FLAC (encoded with `--verify`, then decoded again and CRC-checked against the rip), WAV (with ID3 tags, like EAC/foobar2000), or both |
| Gap detection | `cdrdao read-toc` scans the disc's sub-channel for pre-gaps (index 00) and index marks; they go into the cue sheet and log |
| Hidden track (HTOA) | Audio hidden before track 1 is ripped to `00 - Hidden Track One Audio`, with Test & Copy. If it's only silence it's dropped and recorded as a `PREGAP` |
| Extras | EAC-style `.log`, `.cue`, `.m3u`, ISRC/MCN, pre-emphasis flags, enhanced-CD (data track) handling |

Tags written: title, artist, album, album artist, date, genre, track/disc number and totals,
ISRC, label, catalog number, barcode, country, compilation, MusicBrainz IDs, and the
AccurateRip result plus rip CRC.

## Install (Fedora)

```bash
./install.sh
```

This installs `cdparanoia`, `cdrdao`, `flac`, `libdiscid`, PyQt6, mutagen and numpy with dnf, then
installs Verity for your user and adds it to the application menu.

If the drive can't be opened, add yourself to the `cdrom` group:
`sudo usermod -aG cdrom $USER`, then log out and back in.

## Use

1. Insert a CD and open **Verity**. It reads the disc, looks up the drive offset, finds
   the release on MusicBrainz, and starts scanning for gaps in the background (the
   Pre-gap column fills in after a few minutes). If the disc has a hidden track, it
   appears as an **HTOA** row at the top.
2. Pick the right release from the dropdown if there are several, and fix any tags.
3. Choose FLAC, WAV or both, choose where to save, and press **Rip**.

Each track shows **Copy OK**, **Suspicious** or **Failed**, and the AccurateRip column shows
whether the rip matches other people's rips of the same disc.

**Options…** covers the naming pattern, number of read passes, retry count, read speed,
skipping the copy pass when the test pass already matches AccurateRip, FLAC level, cover
size, and which extra files to write.

### Terminal

```bash
verity drives            # list drives and saved offsets
verity offset --save     # look up and save this drive's read offset
verity info --gaps       # TOC with pre-gaps, MusicBrainz / freedb / AccurateRip IDs
verity rip --format flac -o ~/Music
```

## How to read the results

- **Accurate (confidence N)**: N other rips of this pressing match yours bit for bit. This
  is the strongest proof the rip is right.
- **No match**: your rip doesn't match the database. If *every* track says this, you
  probably have a different pressing or the wrong read offset.
- **Not in database**: nobody has submitted this disc yet. If Test & Copy CRCs match, the rip
  is very likely correct.
- **Suspicious**: reads never agreed, or cdparanoia had to skip unreadable audio. Clean the
  disc and rip that track again.

## Limitations

- Files are one per track with **gaps appended** to the previous track (EAC's default).
  That keeps every track AccurateRip-compatible; the cue sheet marks where each gap starts,
  so the disc can be reproduced exactly. There's no single-image or gaps-prepended mode.
- Not every drive can read the hidden area before track 1. If yours can't, the HTOA row
  shows **Skipped** and the rest of the disc is unaffected.
- Gap detection is only as good as the drive's sub-channel reading; cdrdao is the same tool
  whipper relies on.
- Results aren't submitted to AccurateRip (only EAC/dBpoweramp may do that), and there's no
  CUETools DB check yet.
- Pre-emphasised tracks are kept exactly as on the disc and are flagged in the log and cue.

## Development

```bash
pip install --user -e .[test,discid]
python -m pytest tests
```

The tests cover disc IDs against libdiscid, AccurateRip checksums against a literal port of
the reference algorithm, response parsing, drive-offset matching, and full rips through a
simulated drive, including bad reads, unrecoverable tracks, offline AccurateRip, cdrdao
gap parsing, cue sheets with pre-gaps and index marks, and hidden tracks. A stand-in
`cdparanoia` script checks the exact command lines Verity runs. Every
FLAC is decoded and compared with the source audio.

MIT licensed.
