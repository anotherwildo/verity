# Verity user guide

Verity copies your CDs, DVDs, Blu-rays, records and tapes to your computer, and checks
that every copy is exact. This guide takes you from installing it to your first rips.
For every setting and terminal command, see the [README](../README.md).

**Contents**

1. [Install Verity](#1-install-verity)
2. [The window at a glance](#2-the-window-at-a-glance)
3. [Rip your first CD](#3-rip-your-first-cd)
4. [What the results mean](#4-what-the-results-mean)
5. [Rip a DVD or Blu-ray](#5-rip-a-dvd-or-blu-ray)
6. [Get episode and extra names right](#6-get-episode-and-extra-names-right)
7. [Record vinyl and tape](#7-record-vinyl-and-tape)
8. [Remove languages you don't want (Tracks)](#8-remove-languages-you-dont-want-tracks)
9. [Rip without watching](#9-rip-without-watching)
10. [Settings you might want to change](#10-settings-you-might-want-to-change)
11. [When something goes wrong](#11-when-something-goes-wrong)
12. [Getting help](#12-getting-help)

---

## 1. Install Verity

**Fedora** (updates come with the rest of your system):

```bash
sudo dnf copr enable anotherwildo/apps
sudo dnf install verity
```

**Debian 13 or Ubuntu 26.04:**

```bash
sudo curl -fsSLo /etc/apt/keyrings/wildo-apps.gpg https://anotherwildo.github.io/Packages/wildo-apps.gpg
sudo curl -fsSLo /etc/apt/sources.list.d/wildo-apps.sources https://anotherwildo.github.io/Packages/wildo-apps.sources
sudo apt update
sudo apt install verity-ripper
```

**Arch Linux:** `yay -S verity-ripper` (from the AUR).

**Mac:**

1. Download the DMG for your Mac from the
   [latest release](https://github.com/anotherwildo/verity/releases/latest).
2. Drag Verity to Applications.
3. Install the tools it uses with [Homebrew](https://brew.sh):

   ```bash
   brew install flac libcdio-paranoia cdrdao ffmpeg mkvtoolnix libdiscid
   ```

4. The first time you open it, right-click Verity and choose **Open**.

Then open **Verity** from your application menu.

### For DVDs and Blu-rays: MakeMKV

Verity reads DVDs and Blu-rays with **MakeMKV**, which you install separately from
[makemkv.com](https://www.makemkv.com).

- **Fedora:** use a native build, not the Flathub version, which Verity can't use.
- **Blu-rays:** MakeMKV needs a key. The free beta key is posted on the MakeMKV forum, or
  you can buy one.
- **4K UHD:** you also need a drive MakeMKV can use in "LibreDrive" mode.

Verity contains no decryption code of its own. Check the law where you live before
ripping copy-protected discs.

### If Verity can't open your drive

Add yourself to the `cdrom` group, then log out and back in:

```bash
sudo usermod -aG cdrom $USER
```

---

## 2. The window at a glance

| Tab | For |
|---|---|
| **Audio CD** | Music CDs: rip to FLAC and/or WAV, checked against AccurateRip |
| **DVD / Blu-ray** | Films and TV series: rip to MKV, named the way Jellyfin, Plex and Kodi expect |
| **Vinyl & Tape** | Records, cassettes, reel-to-reel and DAT, recorded and split into tracks |
| **Queue** | Ripping in the background, with several drives at once |
| **Tracks** | Removing unwanted audio and subtitle languages from video files you already have |

Put a disc in and Verity switches to the right tab and reads it by itself.

---

## 3. Rip your first CD

![The Audio CD tab](screenshot.png)

1. **Put the CD in.** Verity reads it, recognises your drive, and looks the album up on
   MusicBrainz. The *Pre-gap* column fills in over the next few minutes; you don't
   have to wait for it.
2. **Check the album details.** If the dropdown offers several releases, pick the one
   that matches your CD (country, year, label). Fix any track names or tags by clicking
   them. Nothing found? Use **Search…** to look it up by artist and album name.
3. **Check the cover.** If it's missing or wrong, **Find cover** gives you other choices.
4. **Choose the format:** FLAC (smaller, lossless; recommended), WAV, or both.
5. **Choose where to save** and press **Rip**.

Every track is read twice and the two reads are compared, so a rip takes a while. That's
how Verity proves the copy is exact. When it's done you'll find:

```
Music/
  Artist/
    2001 - Album/
      01 - First Track.flac
      …
      cover.jpg
      Album.log      ← what happened to every track
      Album.cue      ← the disc's exact layout
```

> **First rip with a new drive:** Verity needs your drive's *read offset* to compare rips
> with other people's. It looks it up in AccurateRip's drive list automatically and
> remembers it. If your drive isn't in the list, Verity says so: search the web for your
> drive's model and "read offset" and type the number into the **Offset** box.

---

## 4. What the results mean

Each track gets two results: its own **Status** and an **AccurateRip** result, which
compares it with other people's rips.

| You see | Meaning | Do anything? |
|---|---|---|
| **Copy OK** + **Accurate (confidence 12)** | 12 other people got exactly the same audio. The best result there is | No |
| **Copy OK** + **Not in database** | Nobody has submitted this CD yet, but both of your reads matched | No: it's almost certainly perfect |
| **Copy OK** + **No match** on *every* track | Probably a different pressing of the album, or a wrong drive offset | Check the release you picked |
| **Suspicious** | The reads didn't agree, or part of the disc couldn't be read | Clean the disc and rip that track again |
| **Failed** | The track couldn't be read | Clean the disc; try another drive |

The `.log` file next to the music has the details for every track, in the same format as
Exact Audio Copy's logs.

---

## 5. Rip a DVD or Blu-ray

![The DVD / Blu-ray tab](guide/dvd-tab.png)

1. **Put the disc in.** Verity reads it with MakeMKV. A Blu-ray takes about a minute to
   scan.
2. **Check the match.**
   - If [TheDiscDB](https://thediscdb.com) knows your disc, everything is filled in: which
     title is the film, which are episodes (with their names), and which are extras.
   - If it doesn't, Verity looks the disc up on TMDB (the first time, it asks for a free
     TMDB key) and guesses from the titles' lengths. See [section 6](#6-get-episode-and-extra-names-right).
3. **Check each row.** Every title has a *Rip as* choice (Main feature, Episode, Extra or
   Skip), a season, an episode number and a name. Press **▶** to watch a title if
   you're not sure what it is. Change anything by clicking it.
4. Press **Rip**.

Files are named the way media servers expect:

```
Movies/
  Heat (1995)/
    Heat (1995).mkv
    extras/…
TV Shows/
  Show (1978)/
    Season 01/
      Show S01E05 - Episode Name.mkv
      behind the scenes/…
```

Tip: in **Options → Settings…**, set separate folders for **Movies** and **TV shows**, so
each goes to the right Jellyfin or Plex library.

Each title ends as **Verified OK**, **Suspicious** (hover over it to see why) or
**Failed**. After a read error, Verity rips the title again and compares; if a clean read
matches, the error did no harm and the title is *Verified OK*.

---

## 6. Get episode and extra names right

When no database knows a disc, Verity guesses from the titles' lengths:

- **Episodes:** the titles of about the same length, in the order they're on the disc.
- **Double episodes:** a title about twice as long becomes a two-episode file (S01E03-E04).
- **Numbering:** it carries on from the episodes of that season you already have, so
  disc 2 starts where disc 1 stopped.
- **Extras:** everything else is kept as an extra, so nothing on the disc is lost.

Length can't tell everything apart. A 25-minute documentary looks just like a 25-minute
episode, as title 5 above does. You have two ways to fix that:

### Fix it by hand

Change the row before ripping: set *Rip as* to **Extra**, or correct the episode number
and press **Re-number** to renumber the rest. Once a disc is named right, **Add to
TheDiscDB…** shares it, so the next person who rips it gets the names automatically.

### Let a local AI check it (optional)

If you have [Ollama](https://ollama.com) on your computer or network, Verity can show it
each ripped title before naming the files:

- **Episodes** are matched by the title cards, captions and plot, compared with TMDB's
  episode list for the season.
- **Extras** are sorted into the folders media servers use (behind the scenes,
  interviews, trailers…).

![Options: AI naming](guide/options-ai.png)

1. Install a model that can see pictures. In a terminal:
   `ollama pull qwen2.5vl:7b` (or `gemma3:4b` for a smaller graphics card).
2. Open **Options → Settings…**, tick **Check episode and extra names with a local AI**,
   and press **Test**. It should say *Ready*.

Things to know:

- **It's careful:** it only renames a title when it's confident. Otherwise the guess
  stays and the `.log` file says what the AI thought.
- **It doesn't touch your other names:** titles named by TheDiscDB or by you never change,
  and it has no effect on checksums or verification.
- **It's private:** nothing leaves your network.
- **It takes a little longer:** about a minute or two per disc with a graphics card.

---

## 7. Record vinyl and tape

1. **Connect your turntable or deck:** a USB turntable, a phono preamp into an audio
   interface, or a tape deck on line-in.
2. On the **Vinyl & Tape** tab, pick it as the **Input**, and pick the **Source** (vinyl,
   cassette, reel-to-reel or DAT).
3. **Set the level:** press **Check levels**, play the loudest part, and set your gain so
   the meter peaks around −6 dB and **CLIP** stays dark.
4. **Record side A:** choose **Side A**, press **Record**, drop the needle, and press
   **Stop** after the run-out groove. Verity moves on to side B for you.
5. **Check the tracks.** Verity finds the gaps between songs and checks each side for
   clipping and dropouts. Drag a yellow line to move a split, double-click to add one,
   right-click to remove one.
6. **Search…** finds the record on MusicBrainz or Discogs and puts the tracks on the
   right sides (A1, A2, B1…).
7. Press **Save tracks**. You get 24-bit FLAC files, tagged, with a log.

Your side recordings are kept in `Music/Verity recordings/`, so you can split them again
later with **Import…**.

---

## 8. Remove languages you don't want (Tracks)

Discs often carry many audio and subtitle languages. On the **Tracks** tab:

1. **Open files…** or **Open folder…** (a whole season at once is fine).
2. Type the languages to keep, for example `eng, jpn`, and press **Tick by language**.
3. Press **Remove unticked tracks**.

Nothing is re-encoded, so the picture and sound stay exactly the same. Files just get
smaller.

---

## 9. Rip without watching

**Feed discs one after another.** In the **Options** menu, set *Rip audio CDs
automatically* or *Rip DVDs / Blu-rays automatically* to **When the disc is recognised**,
and tick **Eject when done**. Now just put in the next disc when the last one comes out.

**Several drives, or a home server.** The **Queue** tab controls Verity's background
service:

- every drive rips at the same time;
- discs wait their turn per drive;
- at the top, choose whether discs rip by themselves when they go in: **Off**,
  **Recognised discs only** or **Every disc**.

The same service also runs in Docker. See [docker/README.md](../docker/README.md).

---

## 10. Settings you might want to change

Open **Options → Settings…** (Ctrl+,):

| Setting | Why |
|---|---|
| **Files → Naming** | How music files and folders are named |
| **Files → FLAC level** | Lossless at every level; higher only means smaller files and slower ripping |
| **Movies go to / TV shows go to** | Separate folders for your Jellyfin or Plex libraries |
| **Discogs token** | Lets **Search…** look in Discogs as well as MusicBrainz |
| **Verity rip database** | Checks your DVD and Blu-ray rips against other people's, like AccurateRip does for CDs |
| **AI naming** | See [section 6](#let-a-local-ai-check-it-optional) |
| **View → Theme** | Light, dark, or follow your desktop |

---

## 11. When something goes wrong

### "No optical drive found"

Check the drive is plugged in, then add yourself to the `cdrom` group ([section 1](#if-verity-cant-open-your-drive)).

### Every CD track says "No match"

You may have picked a different pressing of the album in the dropdown, or the drive offset is wrong. If both reads matched (*Copy OK*), your files are still fine.

### A track is "Suspicious"

Clean the disc (from the middle outward, never in circles) and rip that track again. Deep scratches sometimes read better in a different drive.

### A Blu-ray won't read

MakeMKV needs a current key: open MakeMKV, go to *Help → Register*. On Fedora, make sure MakeMKV isn't the Flathub version.

### Episodes are numbered wrong or an extra became an episode

Fix the rows before ripping ([section 6](#6-get-episode-and-extra-names-right)), or turn on AI naming. Already ripped? Right-click the title → **Rename…** renames and re-tags the file.

### Ripped files landed in the wrong folder

Check *Movies go to* and *TV shows go to* in Settings.

---

## 12. Getting help

- **Help → Ask the Tutor…** answers questions about Verity using this guide and the
  README. It appears when [Ollama](https://ollama.com) is running.
- **Bugs and ideas:** [open an issue on GitHub](https://github.com/anotherwildo/verity/issues).
- **New versions** are announced in #linux-apps on the Wildo's World Discord.
- **Support:** Verity is free. If it's useful to you, **Help → Support Wildo's World…** or
  **Donate with PayPal** says how to chip in.
