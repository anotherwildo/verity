# Verity in Docker

The container runs `verity serve`: a rip queue with one worker per drive, a web page on
port 8642, and disc watching that queues a rip when a disc goes in. It includes cdparanoia,
cdrdao, flac, FFmpeg (RPM Fusion, with DVD/Blu-ray support), libdvdcss, mkvtoolnix and
MakeMKV, which is built from makemkv.com's source on your machine during the build.

Works the same with Docker Engine on Fedora, Arch or anything else.

## 1. Find your drives

```bash
./docker/find-drives.sh
```

Copy the lines it prints into `devices:` in `compose.yaml`. Every drive needs both its
`/dev/srN` and its `/dev/sgN`.

**USB drives you switch off or replug (hotplug):** use this instead of `devices:`. The
container starts without a drive, finds drives as they're plugged in (within about 15
seconds), and keeps working when a drive comes back under another number:

```yaml
    device_cgroup_rules: ["b 11:* rmw", "c 21:* rmw"]   # optical drives, SCSI generic only
    environment:
      VERITY_DRIVE_GID: "11"      # your drive group: getent group cdrom | cut -d: -f3
    volumes:
      - /dev:/dev
```

The container sees the device list, but can only open optical drives and their SCSI
generic devices, nothing else.

## 2. Choose where rips go

Edit the `volumes:` in `compose.yaml`:

* **A folder or an external drive** on this computer: `- /mnt/Elements_2/Music:/music`
* **A network share already mounted on the host** (in /etc/fstab or by your desktop):
  map it the same way, e.g. `- /mnt/nas/videos:/videos`
* **A network share mounted by Docker**: uncomment the `nas-music` (NFS) or `nas-videos`
  (SMB/CIFS) example at the bottom of `compose.yaml`, fill in the address, share and
  login, and use `- nas-videos:/videos`. SMB needs `cifs-utils` on the host
  (`sudo pacman -S cifs-utils` / `sudo dnf install cifs-utils`); NFS needs `nfs-utils`.

`/music` gets audio CDs, `/movies` films and `/shows` TV series, in Jellyfin's layout
(or map one `/videos` for both). Point them at the folders Jellyfin's libraries use and new
discs show up in Jellyfin by themselves; a series that already has a folder there (also one
tagged like `Doctor Who (1963) {tvdb-761481}`) gets the new episodes added to it.

Set `PUID` and `PGID` to your user's `id -u` and `id -g` so the files are yours (and so
Jellyfin can read them).

### Staging

Rips are written to `config/staging/` first and moved into `/music` or `/videos` when
they're finished, one at a time per destination disk, so several drives don't slow each
other down writing to the same disk (or NAS). A Blu-ray needs up to 50 GB there (100 GB for
UHD) while it rips. To stage somewhere roomier, add a volume such as
`- /mnt/fast-ssd/verity-staging:/staging` and set `VERITY_STAGING_DIR: /staging`. Without
enough room, rips to the same disk simply take turns.

## 3. Start it

```bash
docker compose up -d --build
docker compose logs verity | grep token
```

Open the address it prints (`http://<computer>:8642/#token=…`). The token is also in
`config/verity/config.json`.

## 4. First-time setup

* **MakeMKV key**: set `MAKEMKV_KEY` in `compose.yaml` (the free beta key from the
  makemkv.com forum, or your purchased key) and restart.
* **CD drive offsets**: each drive's read offset has to be known once. Insert a popular
  CD and run `docker compose exec --user "$(id -u):$(id -g)" verity verity offset --save`
  (`--user` keeps the settings file yours, so the service can still update it).

## Everyday use

Insert a disc. Recognised discs are ripped, tagged, verified and ejected; unknown ones wait
under **Needs review** on the web page (**Rip anyway** uses guessed names). From a terminal:

```bash
docker compose exec verity verity queue
docker compose exec verity verity queue follow 12
```

## Notes

* If the build stops with "makemkv.com sent a web page instead of …", download
  `makemkv-oss-<version>.tar.gz` and `makemkv-bin-<version>.tar.gz` from the MakeMKV
  forum's Linux page in a browser, put them in `docker/makemkv/` and build again.

* With `devices:`, a USB drive plugged in after the container started isn't visible
  inside it, and the container won't start while a listed drive is missing. Use the
  hotplug setup in step 1 instead. (Avoid `privileged: true`: it gives the container full
  access to the host.)
* The vinyl and tape recorder needs the desktop's audio, so it stays in the app.
* DVDs rip through MakeMKV in the container. (The image's FFmpeg reads Blu-rays but not
  DVD menus, so a build with `MAKEMKV=0` can't rip DVDs.)
* Updating: `git pull && docker compose up -d --build`.
* Build options: `MAKEMKV=0` (no MakeMKV), `MAKEMKV_VERSION=…`, `DVDCSS=0`,
  `FEDORA=…`; e.g. `docker compose build --build-arg MAKEMKV_VERSION=1.18.5`.
