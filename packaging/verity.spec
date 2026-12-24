# Built on Fedora Copr. The version comes from pyproject.toml (see .copr/Makefile);
# the fallback below is only used for a manual rpmbuild.
%global fallback_version 1.11.0

Name:           verity
Version:        %{?pkg_version}%{!?pkg_version:%{fallback_version}}
Release:        1%{?dist}
Summary:        Secure, verified CD, DVD and Blu-ray ripper

License:        MIT
URL:            https://github.com/anotherwildo/verity
Source0:        %{name}-%{version}.tar.gz

BuildArch:      noarch
BuildRequires:  python3-devel
BuildRequires:  desktop-file-utils
BuildRequires:  systemd-rpm-macros
BuildRequires:  python3dist(pytest)
BuildRequires:  flac

Requires:       cdparanoia
Requires:       cdrdao
Requires:       flac
Recommends:     python3-discid
# DVD / Blu-ray: FFmpeg checks and remuxes, mkvtoolnix tags the MKV files.
# MakeMKV (makemkv.com) and libdvdcss (RPM Fusion) are used when installed.
Recommends:     /usr/bin/ffmpeg
Recommends:     /usr/bin/ffprobe
Recommends:     mkvtoolnix
Recommends:     mpv
# Vinyl & Tape: recording through PipeWire
Recommends:     pipewire-utils
Suggests:       libdvdcss
Suggests:       libaacs

%description
Verity rips audio CDs the way Exact Audio Copy does on Windows: every track is
read with error correction, read again to prove the result is repeatable,
checked against the AccurateRip database, tagged from MusicBrainz and saved as
FLAC and/or WAV with a full extraction log, cue sheet and gap detection.

DVDs, Blu-rays and UHD Blu-rays are ripped losslessly to MKV with MakeMKV (if
installed) or FFmpeg, identified from TheDiscDB and TMDB, named for Jellyfin,
checked for read errors, AACS hash failures and length, and logged with SHA-256
checksums.

%prep
%autosetup -n %{name}-%{version}

%generate_buildrequires
%pyproject_buildrequires

%build
%pyproject_wheel

%install
%pyproject_install
%pyproject_save_files -L verity
desktop-file-install --dir=%{buildroot}%{_datadir}/applications \
    packaging/io.github.verity.Verity.desktop
install -Dm644 packaging/verity.service %{buildroot}%{_userunitdir}/verity.service

%check
desktop-file-validate %{buildroot}%{_datadir}/applications/io.github.verity.Verity.desktop
%pyproject_check_import -e verity.gui -e verity.video_gui -e verity.tracks_gui
%pytest -v tests

%files -f %{pyproject_files}
%license LICENSE
%doc README.md docs/USER_GUIDE.md
%{_bindir}/verity
%{_datadir}/applications/io.github.verity.Verity.desktop
%{_userunitdir}/verity.service

%changelog
* Thu Dec 24 2026 anotherwildo - 1.11.0-1
- AI naming (optional, Ollama): after ripping a disc no database knows, a local picture model
  looks at frames and subtitles of each title and matches them with TMDB's episode list, so
  episodes get the right numbers and extras stop passing for episodes
- Better guessing without AI: extras are ripped instead of skipped, double-length episodes
  become S01E03-E04, short-form episodes are found, copies of a title are skipped, and
  numbering carries on from the episodes already in the library (disc 2 after disc 1)
- Options scroll, so they fit smaller screens; AI naming can be switched in the Queue tab

* Sun Dec 20 2026 anotherwildo - 1.10.0-1
- Help › Ask the Tutor: learn Verity with a local AI tutor through Ollama, answering
  from this app's manual (optional: it appears only while Ollama is running)

* Sun Dec 20 2026 anotherwildo - 1.9.1-1
- Queue tab: choose whether the service (or container) rips discs by itself when they go in,
  for CDs and for DVD/Blu-ray: off, recognised discs only, or every disc
- Queue tab: picks up a token added while the app was open; connection problems show in red
- Container: the compose VERITY_AUTO_* values are only the starting point; the app's choice is kept
- Container: builds MakeMKV whatever its download's folder is called

* Fri Dec 18 2026 anotherwildo - 1.9.0-1
- macOS: Verity.app in a DMG for Apple Silicon and Intel Macs (Homebrew tools, MakeMKV.app)
- Mac drives through drutil/diskutil, vinyl and tape recording through Core Audio,
  launchd file for the rip queue service, missing-tools helper at start
- The Queue tab starts the service from the app bundle too

* Fri Dec 18 2026 anotherwildo - 1.8.1-1
- Separate folders for movies and TV shows (Options → Settings, or /movies and /shows in Docker)
- New episodes go into a show's existing folder, also one tagged like "Show (Year) {tvdb-…}"

* Fri Dec 18 2026 anotherwildo - 1.8.0-1
- verity serve: background rip queue with one worker per drive (drives rip at the same
  time), discs queued when inserted, unknown discs held for review, survives restarts
- Web page and JSON API (token protected); verity queue list/add/follow/cancel/retry/log
- systemd user service: systemctl --user enable --now verity
- Dockerfile and compose.yaml: the service in a container, rips to folders or NFS/SMB shares
- Rips stage on the settings disk and move into the library one at a time per destination
  disk, so drives don't slow each other down; the drive starts the next disc meanwhile
- Queue tab in the app: control the service here or remotely, and name discs held for review

* Fri Dec 18 2026 anotherwildo - 1.7.0-1
- Vinyl & Tape tab: record sides from USB turntables or audio interfaces (24-bit, up to
  192 kHz), check for clipping and dropouts, find tracks, tag from MusicBrainz/Discogs by
  side position, save verified FLAC 24 / WAV with a log; also cassette, reel-to-reel, DAT
- verity vinyl inputs / record / check / split
- Tracks tab opens MP4, AVI, MOV, TS, WebM… and keeps their format or converts to MKV

* Wed Dec 16 2026 anotherwildo - 1.6.3-1
- The Verity rip database moved to https://verity-db.williammaitland.net; settings using the old address follow it automatically

* Sun Dec 13 2026 anotherwildo - 1.6.2-1
- Fix: CD tags and covers found by MusicBrainz / GnuDB weren't filled in
- Search… finds CDs by artist and album (MusicBrainz, Discogs) or a Discogs link
- Covers from Discogs, iTunes and Deezer when the Cover Art Archive has none; paste or drag a cover
- Includes the 1.6.1 changes (Options menu, Play, eject, renaming, video box art)

* Sat Dec 12 2026 anotherwildo - 1.6.1-1
- Options menu in the menu bar, with the automation switches and auto-rip choices
- Play uses the desktop's default video player (Dragon Player, VLC, mpv…) and reports errors
- Disc details clear on eject (also after a rip, and on drives that don't report tray status)
- File name column, F2 / click-to-rename and a Rename… dialog; renaming after a rip renames the file
- Box art from Wikipedia when TheDiscDB and TMDB have none; search online, paste or drag an image

* Sat Dec 12 2026 anotherwildo - 1.6.0-1
- Verity rip database: DVD/Blu-ray rips are checked against other people's rips, like AccurateRip
- Optional, opt-in sharing of checksums of good rips
- "Add to TheDiscDB…" writes the files TheDiscDB's contribution form needs

* Sat Dec 12 2026 anotherwildo - 1.5.0-1
- Titles with read errors are re-ripped and compared; a clean matching read marks them Verified OK
- Error details and every MakeMKV message are saved with the log
- "Disc 1" and similar are left out of show names taken from the disc

* Sat Dec 12 2026 anotherwildo - 1.4.0-1
- Disc contents shown as a MakeMKV-style tree with a checkbox for every audio and subtitle track
- Every track is kept by default; Languages… is an optional shortcut for unticking
- Play titles from the disc (mpv, VLC or ffplay) to identify them before ripping
- Recommends mpv

* Sat Dec 12 2026 anotherwildo - 1.3.0-1
- Notice inserted discs, open the right tab and read them; clear the window on eject
- Optional automatic ripping of CDs and DVDs/Blu-rays (off, when recognised, always)
- Choose the audio and subtitle tracks to keep in each title, or by language
- WAV output for audio from DVDs and Blu-rays
- Help > Support Verity

* Fri Dec 11 2026 anotherwildo - 1.2.0-1
- DVD, Blu-ray and UHD Blu-ray ripping to MKV (MakeMKV or FFmpeg backend)
- Disc identification from TheDiscDB (titles, episodes, extras) with TMDB fallback
- Jellyfin naming, MKV tags and .nfo files; verification log and SHA-256 checksums
- Box art for video discs: TheDiscDB release scans, TMDB posters or your own image
- Audio-only rips of DVDs and Blu-rays: lossless to verified FLAC, lossy kept as original (.mka)
- Split single-file album images by their cue sheet, with AccurateRip verification
- Tracks tab: remove unwanted audio and subtitle tracks from MKV files with mkvmerge
- View > Theme: follow the system, light or dark

* Tue Dec 08 2026 anotherwildo - 1.1.0-1
- First RPM package, built on Fedora Copr
