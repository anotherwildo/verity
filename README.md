# Verity — secure CD, DVD and Blu-ray ripping for Linux, macOS and Windows

![Verity ripping an album](docs/screenshot.png)

**New to Verity?** Start with the [user guide](docs/USER_GUIDE.md): installing, your first
CD and DVD rips, what the results mean, and what to do when something goes wrong.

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
| Metadata | MusicBrainz exact disc-ID lookup with TOC fuzzy fallback, then GnuDB if MusicBrainz has no match. **Search…** finds a release by artist and album on MusicBrainz and (with a free personal token) Discogs, or takes a pasted Discogs release link. Tags can be edited before ripping |
| Cover art | From the Cover Art Archive, else Discogs, iTunes or Deezer; embedded in the files and saved as `cover.jpg`. **Find cover** can also open a Google Images search: copy a cover there and paste it, or drag it onto the cover box |
| Output | FLAC (encoded with `--verify`, then decoded again and CRC-checked against the rip), WAV (with ID3 tags, like EAC/foobar2000), or both |
| Gap detection | `cdrdao read-toc` scans the disc's sub-channel for pre-gaps (index 00) and index marks; they go into the cue sheet and log |
| Hidden track (HTOA) | Audio hidden before track 1 is ripped to `00 - Hidden Track One Audio`, with Test & Copy. If it's only silence it's dropped and recorded as a `PREGAP` |
| Extras | EAC-style `.log`, `.cue`, `.m3u`, ISRC/MCN, pre-emphasis flags, enhanced-CD (data track) handling |

Tags written: title, artist, album, album artist, date, genre, track/disc number and totals,
ISRC, label, catalog number, barcode, country, compilation, MusicBrainz IDs, and the
AccurateRip result plus rip CRC.

## Splitting an album image by its cue sheet

**Split cue sheet…** on the Audio CD tab (or `verity split album.cue`) takes a single-file
rip (FLAC, WAV, or APE / WavPack / TTA / ALAC through FFmpeg) and its `.cue` and turns it
into separate tracks, going through the same steps as a disc rip:

- the cue sheet becomes the disc's table of contents, so every track is **checked against
  AccurateRip** (images ripped offset-corrected, as EAC does, match), and a source FLAC's
  own MD5 is tested first
- tags come from the cue sheet (title, performer, date, genre, ISRC, catalog), or from
  MusicBrainz with **Look up** / `--lookup`; a `cover.jpg` / `folder.jpg` beside the image
  is used as cover art
- pre-gaps from `INDEX 00` are appended to the previous track and kept in the new cue
  sheet; audio before track 1 becomes the hidden track, as on a disc
- output uses your naming pattern, FLAC/WAV choice and re-verify, plus `.cue`, `.m3u` and log

```bash
verity split "Album.cue"                    # tags from the cue sheet, into your rip folder
verity split "Album.cue" --lookup --release 1 --here
```

Only CD audio (44.1 kHz, 16-bit stereo) can be split this way. A cue sheet that already
points at one file per track is left alone.

## DVD, Blu-ray and UHD Blu-ray

The **DVD / Blu-ray** tab (or `verity video …` in a terminal) rips video discs losslessly
to MKV, works out what's on them, names the files the way Jellyfin expects and checks
every file.

| Step | How |
|---|---|
| Reading | **MakeMKV** when it's installed (DVD, Blu-ray, UHD). Without it, **FFmpeg** remuxes DVDs through libdvdnav/libdvdcss and Blu-rays through libbluray/libaacs, where those libraries are installed |
| Identification | The disc's content hash is looked up on [TheDiscDB](https://thediscdb.com), which knows which title is the film, which are episodes (with season, number and name) and which are extras. Unknown discs fall back to a TMDB search and a guess from title lengths, which [AI naming](#ai-naming-optional-with-ollama) can check |
| Names | `Movie (Year)/Movie (Year).mkv`, `Show (Year)/Season 01/Show S01E01 - Name.mkv`, extras in `extras/`, `deleted scenes/`, `trailers/` … |
| Box art | The scan of your exact release from TheDiscDB (fetched from its public data on GitHub), else the TMDB poster, else the poster from the film's or show's Wikipedia page. **Find art** can search Google Images in your browser: copy a cover there and choose *Paste copied image*, or drag it onto the box art. **Load image…** uses a file. Saved as `poster.jpg` where Jellyfin looks and embedded in each MKV as its cover |
| Tags | Segment title and Matroska tags (show, season, episode, TMDB id) with `mkvpropedit`; optional `.nfo` files for Jellyfin/Kodi |
| Verification | Read errors reported by the backend; on Blu-ray, MakeMKV's check of every unit against the disc's AACS content-hash table; the file's length against the title on the disc; optional full decode with FFmpeg |
| Log | `<disc>.log` with every title's source, result and SHA-256, plus `<disc>.sha256` that `sha256sum -c` can check at any time |

**Read errors:** when MakeMKV reports a read error, Verity rips that title again (up to two
more times) and compares the stream data. If a clean read matches, the error was recovered
and the title is *Verified OK*; the log says so. If every read hits the error, or no two
reads agree, it stays *Suspicious*. Every message from MakeMKV is saved next to the log as
`<disc>.makemkv.txt`. (Options → Automation turns this off.)

Video DVDs and Blu-rays use strong error correction, so a read is either exact or fails
outright. There is no AccurateRip for video: **Verified OK** means no read or hash errors,
the length matches the disc, and (with *Decode check*) every frame decodes.

### Discs no database knows

Verity then searches TMDB (with a free TMDB API key, which it asks for the first time) and
guesses from the titles' lengths:

- **Films:** the longest title is the film.
- **Series:** the biggest group of titles of about the same length are episodes, in disc
  order. That works for 11-minute cartoons, 25-minute parts and hour-long dramas alike. A
  title about twice that length is a double episode (S01E03-E04).
- **Numbering** carries on from the episodes of that season already in your library, so
  disc 2 starts where disc 1 stopped.
- **Everything else** is ripped as an extra, so nothing on the disc is left out. "Play all"
  titles and copies of another title are skipped.

You can change any title's role, season, episode number or name before ripping.

### AI naming (optional, with Ollama)

Length alone can't tell a 25-minute documentary from a 25-minute episode, or which of
four same-length parts is which. With **Options → AI naming** on, Verity rips a disc no
database knows, and then, before the files get their names, a model on your own computer
or network ([Ollama](https://ollama.com)) checks each title:

1. **Frames:** two contact sheets of frames from each title (the opening minutes, where
   title cards and episode captions are, and the rest through the end credits), plus some
   dialogue if its subtitles are text.
2. **Description:** a picture model says what each title is: an episode or an extra, the
   kind of extra, and any story or part title it reads on screen.
3. **Matching:** a matching step compares that, the lengths and the disc order with TMDB's
   episode list for the season (names, plot summaries, running times).
4. **Naming:** confident answers name the files. Extras go into Jellyfin's folders
   (`behind the scenes`, `interviews`, `trailers`…). Unsure answers leave the guess in
   place, and the rip log says what the AI thought and why.

You need a picture model: `ollama pull qwen2.5vl:7b`, or `gemma3:4b` on a smaller graphics
card. **Test** in Options shows what Verity will use. Titles that TheDiscDB or you named are
never changed, and naming doesn't affect checksums or verification. In the container, turn
it on in the Queue tab and set `VERITY_AI_URL` (see `compose.yaml`).

### Titles, tracks and previews

The disc's contents are shown as a tree, as in MakeMKV: each title can be expanded to show
its video, audio and subtitle tracks, each with a checkbox.

- **Every track is ticked by default**, so everything is ripped and kept. Untick the
  title to skip it, or untick single audio or subtitle tracks to leave them out (each title
  keeps at least one audio track). Right-click a title for *Keep every track* or *Remove
  all subtitles*.
- **Languages…** can untick other languages in every title at once (for example keep audio
  `eng, jpn` and subtitles `eng`). *Keep everything* there goes back to the default.
- Verity asks MakeMKV for every track, then removes the unticked ones losslessly with
  mkvmerge before the file is checked and hashed. With the FFmpeg backend the track list
  isn't known until a title is ripped, so only the language rule applies.
- **▶ Play** next to a title plays it straight from the disc in your default video player
  (Dragon Player, VLC, Haruna, Celluloid, mpv…), to see what an unrecognised title is
  before naming it. mpv opens the disc itself; other players get the title streamed to
  them by FFmpeg. Right-click for *Play from the middle* or *near the end*. If a title
  can't be played (an encrypted disc without the libraries to read it, say), the log
  says why. Choose a different player in **Options → Settings → Video player**.
  Encrypted Blu-rays play through MakeMKV's own library (libmmbd), so any disc MakeMKV
  can read can be previewed; encrypted DVDs need libdvdcss.
- **Renaming:** the *File name* column shows what each title will be saved as. Click the
  name of a selected row, double-click it or press **F2** to edit it, or right-click →
  **Rename…** (or double-click the file name) to set *Rip as*, season, episode and name
  together with a preview. After a rip, renaming a title renames and retags its file.

### Audio only: concert discs, Blu-ray Pure Audio, music DVDs

**Rip audio…** (or `verity video audio`) saves one title's audio as FLAC files, one per
chapter, into your music folder with the CD naming pattern. Verity picks the best audio
track (lossless first, then the most channels; or *Prefer stereo* / *Prefer surround*),
and you can name the tracks yourself or fetch them from a DVD or Blu-ray release on
MusicBrainz, and untick chapters you don't want.

- LPCM, Dolby TrueHD / MLP and DTS-HD Master Audio are decoded bit for bit and keep their
  resolution and channels (24-bit/96 kHz 5.1 stays 24-bit/96 kHz 5.1).
- Lossy tracks (Dolby Digital, plain DTS, AAC) are kept in their **original format** by
  default: the disc's data is copied untouched into one Matroska audio file (`.mka`) per
  chapter, tagged and with cover art. FLAC would only make them bigger. *Save as* (or
  `--keep flac|original|auto`) changes this. Compressed audio can only be cut between its
  frames, so a track may start up to about 1/30 s from the chapter mark; Verity checks that
  the pieces joined together are exactly the disc's audio data.
- Each FLAC is decoded again and its audio MD5 compared with the same stretch of the disc's
  audio track, and FLAC's own MD5 is tested. The log lists every track's MD5.

```bash
verity video audio --list                       # titles and their chapters
verity video audio --artist "The Band" --name "Live in Atlanta" --year 2024 --lookup
verity video audio --title 3 --prefer stereo --skip 1,14 -o ~/Music
```

DVD-Audio discs (the `AUDIO_TS` part) aren't supported; their DVD-Video part is.

### What you need

- **MakeMKV** for Blu-ray and UHD (and it's the most reliable choice for DVD). Verity
  doesn't include it: install it from [makemkv.com](https://www.makemkv.com) (on Fedora the
  Flathub version runs sandboxed and can't be called by Verity, so use a native build).
  Blu-ray needs a key in MakeMKV: the free beta key or a purchased one. UHD discs also need
  a drive that MakeMKV can read in LibreDrive mode.
- **FFmpeg** and **mkvtoolnix** for checking and tagging (`sudo dnf install ffmpeg-free
  mkvtoolnix`).
- Without MakeMKV: DVDs need FFmpeg 7 or newer built with libdvdnav (RPM Fusion's `ffmpeg`)
  and `libdvdcss` for encrypted discs; Blu-rays need FFmpeg with libbluray plus `libaacs`
  and a `KEYDB.cfg` holding keys for the disc. UHD can't be read this way. The tab shows
  which of these it found.
- Optional: a free TMDB API key (*TMDB key…* button) for discs TheDiscDB doesn't know.

Verity contains no decryption code. It uses MakeMKV or the system's libraries only if you
have installed them. Check the law where you live before ripping copy-protected discs.

### Use

1. Insert the disc, open the **DVD / Blu-ray** tab and press **Read disc** (or **Open
   backup…** for a folder with `VIDEO_TS` or `BDMV`). Scanning a Blu-ray with MakeMKV takes
   a minute.
2. Check the match. With a TheDiscDB match the episodes and extras are already filled in.
   Otherwise set the title, year, *Movie* or *Series*, season and first episode and press
   **Re-number**, or **Search TMDB**. Every row can be changed: tick or untick it, change
   *Rip as*, the season, the episode (`3-4` for a double episode) or the name.
3. Press **Rip**. Each title ends as **Verified OK**, **Suspicious** (hover for the reason)
   or **Failed**.

```bash
verity video info                         # titles, match and planned names
verity video info --series --name "Breaking Bad" --year 2008 --season 1 --first-episode 4
verity video rip -o ~/Videos              # rip what the match says
verity video rip --titles 1,2,3 --deep-check
verity video rip --path ~/backups/MOVIE_DISC --movie --name "Heat" --year 1995
```

### Checking rips against other people's (Verity rip database)

CDs have AccurateRip. For DVDs and Blu-rays, Verity has its own database. After each
title is ripped, Verity takes the SHA-256 of every stream in the file and asks the
database how many other people got exactly the same data from the same disc.

- If the video and at least one audio track match someone else's rip, any read errors
  didn't damage the data, so the title is marked **Verified OK**.
- The log shows the result for every title, for example
  *video matches 3 other rips; audio 2 of 2 track(s) match*.
- Sharing your own checksums is off until you tick it. Only good rips are shared, and only
  the disc's ID, the title numbers and the checksums are sent: no file names and nothing
  about you.

Set it up in **Options → Verity rip database**. The server is a small Cloudflare Worker in
[`server/verity-db`](server/verity-db/README.md). `verity video rip --no-db` skips it for
one rip.

### Adding a disc to TheDiscDB

When TheDiscDB doesn't know a disc, name its titles yourself, then press **Add to
TheDiscDB…**. Verity writes the files TheDiscDB's contribution form asks for to a folder
and opens [thediscdb.com/contribute](https://thediscdb.com/contribute):

- `disc01.txt`: the MakeMKV scan log, with the drive's serial number removed
- `disc01-summary.txt`: each title's name, source file, segment map, season and episode
- `disc01.json`: the same, with the disc's content hash
- `README.txt`: the steps to follow

Once TheDiscDB accepts the disc, everyone who rips it gets the names filled in
automatically.

From the command line: `verity video info --series --name "…" --contribute ~/tdb-pack`.

## Automatic mode

In the **Options** menu (also in **Options → Settings… → Automation**):

- **Notice inserted discs** (on by default): when a disc goes in, Verity switches to the
  right tab and reads it. Audio CDs go to *Audio CD*, DVDs and Blu-rays to *DVD / Blu-ray*.
- **Clear the window when a disc is ejected** (on by default): the previous disc's details
  disappear as soon as it comes out. A finished rip stays on screen until the next disc.
- **Rip automatically**, separately for audio CDs and for DVDs / Blu-rays: *Off*, *When
  the disc is recognised* (MusicBrainz/GnuDB for CDs, TheDiscDB for video), or *Always*.
  CDs are only ripped automatically once the drive's read offset is confirmed. Combined
  with *Eject when done*, you can feed discs one after another without touching the mouse.

## Removing audio and subtitle tracks

The **Tracks** tab opens video files you already have (MKV, MP4, M4V, MOV, AVI, TS, WebM
and more; a few files, or a whole folder such as a season) and removes the audio and
subtitle tracks you untick. Type the languages
to keep (for example `eng, jpn`) and press **Tick by language** to set every file at once,
or tick tracks by hand. Commentary tracks are dropped unless *Keep commentary* is ticked,
and every file keeps at least one audio track.

Nothing is re-encoded: `mkvmerge` (from mkvtoolnix) copies the kept tracks, chapters and
tags into a new file that replaces the original, or keeps the original as `.orig` if you
ask. If the default track is removed, the first kept one becomes the default. For files
Verity ripped, the disc's `.sha256` file is updated and the change is noted in its log.
Files that aren't MKV are copied the same way with FFmpeg and keep their own format, or
become MKV with **Convert other formats to MKV**.

## Rip queue and several drives (`verity serve`)

Verity can run in the background as a service: every drive gets its own worker, so two
or three drives rip at the same time, and discs queue up per drive. Insert a disc and it
is queued by itself; a recognised disc is ripped, tagged, verified and ejected with your
usual settings, and one that isn't recognised waits in **Needs review** instead of being
ripped with the wrong names.

```bash
verity serve                       # or: systemctl --user enable --now verity
```

It prints an address like `http://localhost:8642/#token=…`. Open it for the queue page:
drives, what each is doing, progress, the log of every job, and buttons to rip, cancel,
retry or **Rip anyway** (with guessed names). From a terminal:

```bash
verity queue                       # drives and jobs
verity queue add cd /dev/sr1       # queue a rip by hand
verity queue add video --path ~/Backups/MOVIE.iso
verity queue follow 12             # watch a job
verity queue retry 12 --allow-unknown
verity queue log 12
```

Whether a disc is ripped by itself when it goes in is set at the top of the **Queue** tab,
separately for CDs and for DVD/Blu-ray: **Off** (rip only when you say), **Recognised discs
only** (the default; others wait for review) or **Every disc**. The service keeps the
choice, in a container too (in the config file these are `server_auto_cd` and
`server_auto_video`: `off`, `matched` or `always`; the compose file's `VERITY_AUTO_CD` and
`VERITY_AUTO_VIDEO` only set the starting value). Jobs use the same settings as the
window (output folders, formats, offsets), so set those up there first, including each
drive's read offset. The queue is kept in `queue.db`, so jobs interrupted by a restart
start again.

**Several drives, one destination disk.** Rips don't fight over the disk they're saved to.
Each rip goes to a staging folder first (`staging/` next to Verity's settings, normally on
the system SSD), so the drives rip side by side; when a rip is finished and verified, it's
moved into your library, one at a time per destination disk, while the drive already starts
on the next disc. Your library (and Jellyfin) never sees half-written files. If the staging
folder doesn't have room for a disc, or is on the destination disk itself, rips to that
disk take turns instead. `server_disk_writes` changes this: `staged` (default), `serial`
(always take turns) or `parallel` (no limit); `server_staging_dir` moves the staging folder.

The app's **Queue** tab connects to the service, on this computer or another one (the
container on your server, say): it shows the drives and the queue with live progress, starts,
cancels and retries rips, shows logs, and **Name it…** names a disc the service is holding
for review (the title list with episodes and extras for DVDs and Blu-rays; search by artist
and album or a Discogs link for CDs). The service then rips it with those names. Leave the
address empty for this computer; for another one, enter `http://<computer>:8642` and its
token.

The service listens on this computer only. To reach it from your phone or another
computer, set `server_host` to `0.0.0.0` (keep the token private; every API call needs
it). Don't rip in the window and the service on the same drive at the same time.

The JSON API (`/api/status`, `/api/jobs`, `/api/jobs/<id>/events`, …) is described at the
top of `verity/server/api.py`.

### In Docker

`compose.yaml` runs the service in a container with everything included (FFmpeg with
DVD/Blu-ray support, libdvdcss, mkvtoolnix, and MakeMKV built from source on your
machine). Rips can go to any folder, external drive or network share (NFS or SMB). See
[docker/README.md](docker/README.md).

## Vinyl and tape

The **Vinyl & Tape** tab records records (and cassettes, reel-to-reel and DAT) side by
side, checks each recording, finds the tracks and saves them as tagged 24-bit FLAC (up to
192 kHz) and/or WAV.

1. Pick the **Input**: a USB turntable, a phono preamp into an audio interface, a tape
   deck on line-in, or a DAT machine's digital (S/PDIF) output. Anything PipeWire sees
   is listed, with the formats it really records (many USB turntables are 16-bit
   44.1/48 kHz; Verity warns you if a higher rate would only be upsampling).
2. Press **Check levels** and play the loudest part. Set the gain so the meter peaks
   around −6 dB and CLIP stays dark.
3. Choose **Side A**, press **Record**, lower the needle and press **Stop** after the
   run-out groove. Then do side B (Verity moves on to it for you), and so on.
4. Verity checks each side: clipped samples, dropouts (audio lost between the input and
   the computer, which shows up as exact digital silence that a playing record never
   makes, or as audio that never arrived), DC offset and level.
5. The tracks are found in the quiet grooves between songs, relative to the record's own
   surface noise. Drag a yellow line to move a split, double-click to add one and
   right-click to remove one, or use **Split into N tracks**.
6. **Search…** finds the record on MusicBrainz (and Discogs, with a token) or takes a
   Discogs release link. The track list goes onto the right sides by position (A1, B3…),
   and each side is split into the number of tracks the release has.
7. **Save tracks** cuts the sides sample-exactly, optionally removes clicks (FFmpeg's
   `adeclick`; off by default, which keeps the recording untouched), encodes with
   `flac --verify`, and checks that the MD5 FLAC stores for the decoded audio matches
   the recording. Tags include `MEDIA=Vinyl`, `SIDE` and `POSITION`. A log beside the
   files lists every side's checks and every file's checksums.

The side recordings stay in `Music/Verity recordings/` so you can split them again later
(**Import…** opens a WAV or FLAC as a side).

From the terminal:

```bash
verity vinyl inputs                      # list inputs
verity vinyl record "Side A.wav"         # record (Ctrl+C to stop), then check it
verity vinyl check "Side A.wav" "Side B.wav"
verity vinyl split "Side A.wav" "Side B.wav" --release https://www.discogs.com/release/…
```

There's no AccurateRip for records: every play of a record is a little different, so a
recording can't be compared with anyone else's. What Verity verifies is that the digital
side is clean (no clipping, no lost audio) and that the files hold exactly what was
recorded.

## FLAC compression

FLAC is lossless at every compression level: the decoded audio is bit-for-bit identical.
The level (Options → Files, default 8, the highest) only trades encoding time for file
size. CDs can also be saved as WAV or as FLAC + WAV (the *Format* box), and audio from
DVDs and Blu-rays as WAV (*Save as* in **Rip audio…**).

## Appearance

**View → Theme** chooses *Follow system* (the default, which uses your KDE colour scheme),
*Light* or *Dark*.

## Install from the download (Fedora, Debian/Ubuntu or Arch)

### Recommended: from Copr (updates with the rest of Fedora)

```bash
sudo dnf copr enable anotherwildo/apps
sudo dnf install verity
```

After that, new versions arrive with your normal `sudo dnf upgrade` or in Discover.

If you installed Verity earlier with `install.sh`, remove that copy first so it doesn't
shadow the packaged one:

```bash
pip uninstall verity-ripper
rm -f ~/.local/share/applications/io.github.verity.Verity.desktop
```

### From source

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

**Options → Settings…** (Ctrl+,) covers the naming pattern, number of read passes, retry count, read speed,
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
- The Mac version is tested on GitHub's Mac machines, which have no disc drive or audio
  input; drive handling follows Apple's `drutil`/`diskutil` output and still needs
  checking with a real drive. Reports are welcome.

## Development

```bash
pip install --user -e .[test,discid]
python -m pytest tests
```

The video tests build DVD IFO and Blu-ray MPLS structures in memory, check the content
hash against TheDiscDB's value for a real disc, parse MakeMKV robot output, and run full
rips through a stand-in `makemkvcon` that makes real MKV files with FFmpeg.

The CD tests cover disc IDs against libdiscid, AccurateRip checksums against a literal port of
the reference algorithm, response parsing, drive-offset matching, and full rips through a
simulated drive, including bad reads, unrecoverable tracks, offline AccurateRip, cdrdao
gap parsing, cue sheets with pre-gaps and index marks, and hidden tracks. A stand-in
`cdparanoia` script checks the exact command lines Verity runs. Every
FLAC is decoded and compared with the source audio.

## Install on Debian, Ubuntu or Arch

**Debian 13 and Ubuntu 26.04:** add the apt repository once, then install as usual. Updates come with `sudo apt upgrade`.

```bash
sudo curl -fsSLo /etc/apt/keyrings/wildo-apps.gpg https://anotherwildo.github.io/Packages/wildo-apps.gpg
sudo curl -fsSLo /etc/apt/sources.list.d/wildo-apps.sources https://anotherwildo.github.io/Packages/wildo-apps.sources
sudo apt update
sudo apt install verity-ripper
```

**Arch Linux:** from the AUR, for example `yay -S verity-ripper`.

(The package is called `verity-ripper`; the command is still `verity`.)

These packages are built from this repository's release tags by
[anotherwildo/packages](https://github.com/anotherwildo/Packages).

## macOS

Download `Verity-<version>-macOS-arm64.dmg` (Apple Silicon) or `…-x86_64.dmg` (Intel Macs)
from the [latest release](https://github.com/anotherwildo/verity/releases/latest), open it
and drag Verity to Applications. It needs macOS 12 or later.

Verity uses the same command-line tools as on Linux. Install them with
[Homebrew](https://brew.sh):

```bash
brew install flac libcdio-paranoia cdrdao ffmpeg mkvtoolnix libdiscid
```

(On an Intel Mac, Homebrew no longer has ready-made builds, so the first install compiles
FFmpeg and the others and can take an hour; Verity itself runs normally.)

For DVDs and Blu-rays, also install [MakeMKV](https://www.makemkv.com/download/) (drag it
to Applications; Verity finds it there). For previews, install IINA or VLC (QuickTime can't
play MKV). When something is missing, Verity says what and gives the command when it starts.

Everything works the same as on Linux: audio CDs with AccurateRip and the rip database,
DVD/Blu-ray/UHD through MakeMKV, the Vinyl & Tape tab, the Tracks tab and the rip queue.
Mac specifics:

- Drives appear as `drive:1`, `drive:2`… (the order `drutil list` gives). Verity unmounts
  an audio CD from the Finder while it reads, and mounts it again afterwards.
- Turntables, USB tape decks and audio interfaces are recorded through Core Audio. The
  first recording asks for microphone access (macOS calls every input a microphone):
  allow it, or turn Verity on later in System Settings → Privacy & Security → Microphone.
- The rip queue service starts from the Queue tab, or at every login with the launchd
  file in `packaging/macos/` (instructions at the top of that file).
- Until the app is signed, macOS warns that it can't check it: right-click Verity in
  Applications and choose **Open** the first time.

Building it yourself: `packaging/macos/build-dmg.sh` on a Mac makes `dist/Verity.app` and
the DMG.

## Windows

For Windows 10 or 11, run `Verity-…-Windows-Setup.exe` from the
[latest release](https://github.com/anotherwildo/verity/releases/latest) that has one. Until
it's signed, Windows warns you: click **More info**, then **Run anyway**.

Audio CDs work right away: `cd-paranoia` and FLAC come with it. For the rest, Verity says
what's missing when it starts, and you can paste this into Terminal:

```
winget install Gyan.FFmpeg
winget install MoritzBunkus.MKVToolNix
winget install VideoLAN.VLC
```

(FFmpeg is for vinyl and tape, DVD audio and previews; MKVToolNix for the Tracks tab; VLC
for watching previews.) For DVDs and Blu-rays, also install
[MakeMKV](https://www.makemkv.com/download/).

What's different from Linux:

- Pre-gaps aren't scanned, because cdrdao has no version for Windows. The tracks themselves
  are the same; the cue sheet just doesn't mark where the gaps are.
- Drives go by their letter (`D:`), and the terminal command is
  `"C:\Program Files\Verity\verity-cli.exe"`.
- While MakeMKV rips for Verity, its "default selection" setting is changed to "everything",
  and changed back afterwards.
- Settings are in `%APPDATA%\verity`.
- Reading CDs is tested on GitHub's Windows machines with a CD image, and disc detection with
  a virtual drive; it still needs checking with a real drive. Reports are welcome.

## Publishing a release

1. Bump `version` in `pyproject.toml` and add an entry to `%changelog` in
   `packaging/verity.spec`.
2. Commit, then tag and push: `git tag v1.2.0 && git push origin main v1.2.0`.

The **Copr release** workflow checks the tag matches `pyproject.toml` and starts a build in
the `anotherwildo/apps` Copr project. Fedora users get it on their next `dnf upgrade`.
The **RPM build** workflow test-builds and installs the package on every push.

One-time setup: create the `apps` project at <https://copr.fedorainfracloud.org> (Fedora
chroots, e.g. `fedora-45-x86_64` and `fedora-rawhide-x86_64`), copy your API token from
<https://copr.fedorainfracloud.org/api/> into a repository secret named `COPR_CONFIG`, and
add a repository variable `COPR_PROJECT` set to `anotherwildo/apps`.

The **macOS** workflow tests Verity on Apple Silicon and Intel Macs and builds both DMGs on
every push; when a release is published it adds them to the release.

### Signing the Mac app

Without signing, the DMGs work but macOS warns about them. Once you have an Apple
Developer account (99 USD a year), the workflow signs and notarizes by itself after you
add these repository secrets (Settings → Secrets and variables → Actions):

1. In Xcode (Settings → Accounts → Manage Certificates) or at developer.apple.com, create
   a **Developer ID Application** certificate. In Keychain Access, export it with its
   private key as a `.p12` file with a password.
2. `APPLE_CERT_P12`: the file in base64 (`base64 -i cert.p12 | pbcopy`).
3. `APPLE_CERT_PASSWORD`: the password you gave the `.p12`.
4. `APPLE_SIGN_IDENTITY`: the certificate's full name, e.g.
   `Developer ID Application: Your Name (ABCDE12345)`.
5. `APPLE_ID`: your Apple Account email; `APPLE_TEAM_ID`: the 10-character team ID from
   developer.apple.com → Membership.
6. `APPLE_APP_PASSWORD`: an app-specific password made at account.apple.com → Sign-In
   and Security.

Then publish a release (or run the macOS workflow by hand) and the DMGs come out signed,
notarized and stapled, so they open without a warning.

MIT licensed.

## Release announcements

Wildo Bot announces each published release in the #linux-apps channel on Discord, the same
way it does for the other apps.

## Support

Verity is free. If it's useful to you, you can support its development through
**Help → Support Wildo's World…** or [PayPal](https://www.paypal.com/qrcodes/p2pqrc/K5AKVLJ6QAYEN).
