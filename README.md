![GitHub License](https://img.shields.io/github/license/iamfoz/backblaze-64-personal-wine-container?style=flat-square)
![Maintenance](https://img.shields.io/maintenance/yes/2026?style=flat-square)
![GitHub last commit](https://img.shields.io/github/last-commit/iamfoz/backblaze-64-personal-wine-container?style=flat-square)
![GitHub contributors](https://img.shields.io/github/contributors/iamfoz/backblaze-64-personal-wine-container?style=flat-square)
[![Stand With Ukraine](https://raw.githubusercontent.com/vshymanskyy/StandWithUkraine/main/badges/StandWithUkraine.svg)](https://stand-with-ukraine.pp.ua)

# Backblaze 64

Backblaze 64 runs Backblaze's Windows backup client in a Docker container, so you can back up a Linux server or NAS with Backblaze Computer Backup. You use it from a web browser.

Backblaze makes this client for Windows and macOS only. The container installs the 64-bit Windows version under [Wine](https://www.winehq.org) and adds:

- a live upload monitor, in the browser or a terminal
- backup health in Docker and on Unraid's Docker page, with optional automatic recovery when a backup gets stuck
- notifications, quiet hours, and exclusion rules that apply to every drive
- tools that check the installation and repair common faults
- an HTTP API for dashboards and home automation

![The Monitor tab during a first backup: progress for each drive, upload speed, the files uploading now and those just finished](docs/images/monitor.png)

This is a volunteer project and isn't affiliated with Backblaze. Check for yourself that using it fits Backblaze's [terms of service](https://www.backblaze.com/company/terms.html).

Contents: [Before you start](#before-you-start) · [Installation](#installation-guide) · [Choosing an image](#choosing-an-image) · [Web interface](#web-interface) · [Volumes](#volumes) · [Environment variables](#environment-variables) · [Health](#health-and-auto-recovery) · [Patched Wine](#patched-wine) · [Security](#security) · [Troubleshooting](#troubleshooting) · [Reporting a problem](#reporting-a-problem) · [Credits](#credits)

## Before you start

You need:

- An x86-64 host with Docker. Arm machines can't run it, because the client is an x86-64 Windows program. Avoid Docker 29.4.2, which [blocks a system call that Wine needs](docs/troubleshooting.md#backblaze-never-opens-and-the-log-says-wine-socket--function-not-implemented) in most of the images.
- A Backblaze account. The container counts as one computer. It starts on Backblaze's free trial and then needs its own licence.
- Read access to the files you back up, and write access to the small `.bzvol` folder that Backblaze keeps at the top of each drive. With an ordinary mount the container can also change or delete your files, so give it only the folders you want backed up, or use [read-only drives](#read-only-drives).
- Enough memory for the number of files. Their total size hardly matters.

| Files backed up | Peak memory | Comfortable host memory |
|---|---|---|
| Up to 500,000 | 1 to 2 GB | 4 GB |
| 1 million | 2 to 3 GB | 8 GB |
| 2.5 million or more | 4 to 5 GB | 12 GB, or 8 GB with swap |

Give a small host some swap. If it runs out of memory, Linux can stop Backblaze in the middle of a backup and leave a lock file behind that blocks every later one. [Health and auto-recovery](#health-and-auto-recovery) describes how the container handles that.

## Installation guide

### Unraid

1. On the **Apps** tab, search for `Backblaze64` and install it.
2. Set **Config** to a folder on your cache drive, such as `/mnt/cache/appdata/Backblaze64`. Under `/mnt/user`, the files Wine keeps open count towards a limit shared by everything else that uses your shares.
3. Set **Backup Source (Drive D)** to the first folder you want to back up. To back up more folders, add a path for each, with `/drive_e/`, `/drive_f/` and so on as the container path.
4. Set **Timezone**, then apply.

Unraid users can also ask in the [support thread](https://forums.unraid.net/topic/199284-support-backblaze-64-backblaze-personal-backup-10x-64-bit-under-wine/).

### Docker

```bash
docker run -d \
  --name Backblaze64 \
  --restart unless-stopped \
  -p 5800:5800 \
  -e TZ=Europe/London \
  -e USER_ID=1000 \
  -e GROUP_ID=1000 \
  -v /path/to/config:/config \
  -v /path/to/files:/drive_d \
  ghcr.io/iamfoz/backblaze-personal-wine:latest
```

Or with Docker Compose:

```yaml
services:
  backblaze:
    image: ghcr.io/iamfoz/backblaze-personal-wine:latest
    container_name: Backblaze64
    restart: unless-stopped
    ports:
      - "5800:5800"
    environment:
      TZ: Europe/London
      USER_ID: 1000
      GROUP_ID: 1000
    volumes:
      - /path/to/config:/config
      - /path/to/files:/drive_d
```

- `/path/to/config` is an empty folder for the container's own data.
- `/path/to/files` is a folder to back up. Add `/drive_e`, `/drive_f` and so on for more.
- `USER_ID` and `GROUP_ID` are the numbers of a user that owns the config folder, can read your files and can write to the top of each drive. The `id` command shows your own.

### Sign in to Backblaze

1. Open `http://<host>:5800`. The first start can take a few minutes, while the container sets up Wine and downloads Backblaze's installer.

2. Type the email address of your Backblaze account and press Enter.

   ![Backblaze's installer asking for an email address](docs/images/installer-email.png)

3. Type your password and select **Install Now**.

   ![The same screen with a password box and an Install Now button](docs/images/installer-password.png)

   If the password is refused, select the eye to see what was typed. Your keyboard layout may not match the container's. To paste the password, open the panel at the left edge of the desktop, put the password in its **Clipboard** box, close the panel, then press Ctrl+V in the password box.

4. Wait while Backblaze looks through your drives, then select **OK**.

Until you've signed in, the Monitor and Status tabs say whether Backblaze is still being downloaded, its installer is waiting for you, or the installer was closed. If it was closed, **Run the installer again** there or on the Tools tab brings it back. It does nothing to a client that is signed in.

### After you sign in

In the Backblaze window, open **Settings**:

1. On the **Settings** tab, tick every drive you want backed up. `C:` is the container's own drive, and Backblaze doesn't let you untick it.
2. On the **Performance** tab, clear **Automatic Threading/Throttle** and set **Maximum Number of Backup Threads** to between 4 and 8. On automatic, the client can start dozens of uploads at once, which can lock up Wine.
3. If the container's config folder is inside a drive you back up, add it on the **Exclusions** tab. Otherwise the client keeps uploading its own records, which change with every upload.

Then add a licence for the new computer in your account on [backblaze.com](https://www.backblaze.com/) before the trial ends.

### Updating

Pull the new image and recreate the container, or use **Check for Updates** on Unraid's Docker page. Your settings and backup carry over in `/config`.

## Choosing an image

Every image is at `ghcr.io/iamfoz/backblaze-personal-wine`. Start with `latest`.

| Tag | What it is | Updated |
|---|---|---|
| `latest` | The recommended image, on Ubuntu 24.04 with WineHQ's stable Wine | At each release |
| `latest-patched` | The same container on this project's [patched Wine](#patched-wine), for faster uploads and Backblaze's newest client | At each release after v10.2.2 |
| `beta` | Ubuntu 26.04 with the newest patched Wine, and more of the patches switched on | Every Monday |
| `ubuntu24`, `ubuntu26` | The current state of the `main` branch on each Ubuntu version. `main` is the same build as `ubuntu24`. | At each change |
| `vX.Y.Z` | One release, kept as it was. Add `-ubuntu26` or `-patched` for those versions of it. | Never |

To switch, change the tag and keep the same `/config` folder. Copy that folder first: a newer Wine upgrades it, and an older Wine may not be able to use it afterwards.

On Unraid, also remove the **Backblaze Version** variable when you move to `latest-patched` or `beta`, because the template sets it to the version the stable images need.

> [!WARNING]
> Only go back to that copy if no backup has run since you made it. An older copy no longer matches Backblaze's records, which can cause a [safety freeze](https://www.backblaze.com/computer-backup/docs/safety-freeze): backups stop, and you may have to upload everything again. If the older image can't use the folder you have, start with an empty one, sign in and choose [Inherit Backup State](https://www.backblaze.com/computer-backup/docs/use-the-inherit-backup-state-option). Never run two containers from copies of the same `/config`.

The stable images follow the two newest long-term releases of Ubuntu. `latest` stays on the older of the two until its support ends.

This page describes the `main` branch, which can be ahead of `latest`. The [changelog](CHANGELOG.md) lists what each release contains.

## Web interface

Open `http://<host>:5800`. The six tabs work on a phone too, and keys 1 to 6 switch between them. Releases up to v10.2.2 have only the desktop; there, `bb-monitor` and the other tools run in a terminal.

The names and figures in these pictures are sample data.

### Desktop

This is Backblaze's own window, with its settings and restore options.

<p><img src="docs/images/desktop.png" width="640" alt="The Desktop tab, showing the Backblaze control panel during a first backup"></p>

### Upload monitor

The Monitor tab, pictured at the top of this page, shows the upload speed, the progress of each drive, an estimated finish date, the files uploading now and those just finished. It can also pause the backup, and the Status tab can pause it until a chosen time. It has thirteen colour themes, chosen with the cog button and saved in each browser.

![The Monitor on a phone, and in six of its colour themes](docs/images/themes.png)

The same view runs in a terminal. On Unraid, open the container's **Console** and run `bb-monitor`. Anywhere else:

```bash
docker exec -it Backblaze64 bb-monitor
```

### Status

The Status tab lists what needs your attention, from Backblaze's own records. It shows warnings, your licence, which drives are set to back up, how much was uploaded on each of the last seven days and how long ago the last upload was, the last 24 hours, and any files Backblaze has given up on.

<p><img src="docs/images/status.png" width="700" alt="The Status tab, with the state of the backup client, a list of events from the last 24 hours and the skipped files"></p>

### Tools

The Tools tab runs the container's checks and shows the result, ready to copy into a bug report.

<p><img src="docs/images/tools.png" width="700" alt="The Tools tab after a run of bb-doctor that found no problems"></p>

| Tool | What it does |
|---|---|
| `bb-doctor` | Checks the installation for known faults. With `--fix`, it repairs what it safely can. |
| `bb-health` | Says whether the backup is running normally |
| `bb-version` | Shows the versions of the image, Wine and the client, and whether Backblaze has a newer client |
| `bb-report` | Builds a diagnostic file for a bug report, with file names replaced by codes |

Each one also runs from a terminal, for example `docker exec Backblaze64 bb-doctor`.

### Settings

These are the main panels on the Settings tab:

| Panel | What it does |
|---|---|
| Backup client | Changes Backblaze's own settings, such as the number of threads |
| Notifications | Sends alerts to ntfy, Pushbullet, Discord, Slack, Gotify or your own webhook. They never contain file names. |
| Warnings and events | Chooses which warnings you see and which ones notify you. The notification for [no uploads in three hours](docs/troubleshooting.md#nothing-has-been-uploaded-for-some-hours) is off until you turn it on. |
| Exclusions | Adds rules that apply to every drive at once |
| Automatic recovery | Lets the container [repair a stuck backup](#health-and-auto-recovery) |
| Wine patches | Turns this project's [Wine patches](#patched-wine) on or off |
| Datasets as folders | Backs up ZFS datasets inside a drive, on images with patched Wine |
| Quiet hours | Pauses the backup on a weekly schedule, or [once until a chosen time](docs/settings.md#quiet-hours-and-pausing-once) |
| Backup and restore | Saves these settings to a file, or loads them into another container |

<p><img src="docs/images/quiet-hours.png" width="700" alt="Quiet hours set for weekday evenings and for most of the day at weekends"></p>

### HTTP API

The container can report progress to a dashboard, script or home automation system, and pause or start the backup for it. The API is off until you create a key on the API tab, or with:

```bash
docker exec Backblaze64 bb-apikey create --label "status display" --scope read
```

The key is shown once. Send it as a bearer token:

```bash
curl -H "Authorization: Bearer <key>" http://<host>:5800/api/v1/status
```

The API tab also shows ready-made blocks for curl, Home Assistant and Prometheus, with your address and the new key filled in.

A key can do only what you allow. One with `read` alone can't see file names or change the backup. The [API reference](docs/api-v1.md) lists every endpoint, permission and field.

## Volumes

| Container path | What it holds |
|---|---|
| `/config` | Wine, the Backblaze client, your settings and the record of what has been backed up. Keep it when you update. |
| `/drive_d` to `/drive_y` | The folders to back up. Each one appears to Backblaze as the drive with that letter, so `/drive_d` is `D:`. Wine uses `Z:` itself, so `/drive_z` isn't available. |

- Backblaze puts a `.bzvol` folder at the top of each drive and has to be able to write to it. The rest of the drive can be [read-only](#read-only-drives).
- Never delete `.bzvol`. Backblaze's own note in that folder says that doing so removes the drive's files from your backup.
- Keep each folder on the same letter. If the letter changes, Backblaze treats it as a new drive and uploads it all again.
- Leave some free space on each drive. Files over about 100 MB are copied to `.bzvol` in 10 MB parts while they upload.
- Map ZFS shares one by one. Backblaze doesn't look inside other file systems mounted within a drive, and on an Unraid ZFS pool every share is one. As a drive, `/mnt/cache` backs up nothing, while `/mnt/cache/photos` works. On an image with patched Wine, the "Datasets as folders" setting lets one drive cover the whole pool.

### Read-only drives

You can stop everything in the container from changing or deleting your files. Mount the folder read-only, then mount its `.bzvol` folder again on top:

```bash
  -v /path/to/files:/drive_d:ro \
  -v /path/to/files/.bzvol:/drive_d/.bzvol \
```

In Compose, add the same two mounts under `volumes`. On Unraid, edit the drive's path and set **Access Mode** to **Read Only**. Then add a second path with `/drive_d/.bzvol` as the **Container Path**, the share's own `.bzvol` folder as the **Host Path** and **Read/Write** as the **Access Mode**.

- You can do this with a new drive or one that's already backed up. Backblaze sees the same drive and the same files either way.
- You don't have to create `.bzvol`. On a new drive Docker does that, and the container gives it to the user Backblaze runs as.
- Backblaze can't restore files to a read-only drive. Restore them to another folder, or mount the drive read-write until you've finished.
- File systems mounted inside the folder, such as ZFS datasets, are read-only as well with Docker 25 or later on Linux 5.12 or later. Older versions leave them writable, and `bb-doctor` warns you if so.
- `bb-doctor` shows which drives are read-only and names any that Backblaze can't write to.

## Environment variables

Most people need only these. The [settings reference](docs/settings.md) lists every variable, with ports and certificates.

| Variable | Default | What it does |
|---|---|---|
| `TZ` | `Etc/UTC` | The [time zone](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones), such as `Europe/London` |
| `USER_ID`, `GROUP_ID` | `1000` (`99` and `100` on Unraid) | The user and group the client runs as |
| `BACKBLAZE_VERSION` | `10.0.1.1069` on the stable images and in the Unraid template, empty on `latest-patched` and `beta` | Keeps the client at one version. Empty installs Backblaze's newest at each start. |
| `ENABLE_WATCHDOG` | `false` | `true` turns on automatic recovery |
| `DISPLAY_WIDTH`, `DISPLAY_HEIGHT` | `900`, `700` | The size of the desktop in pixels |
| `SECURE_CONNECTION` | `0` | `1` turns on HTTPS |
| `WEB_AUTHENTICATION` | `0` | `1` turns on a [login](#security) |

The stable images stay on client 10.0.1.1069 on purpose. Newer clients can't finish a backup without a fix that only patched Wine has.

## Health and auto-recovery

Docker's health status for the container shows the state of the backup itself. A stuck upload turns it unhealthy even while every program is still running.

| State | Meaning |
|---|---|
| `OK` | Nothing is wrong. An idle, new or signed-out container is healthy. Until you sign in, it also says where to do that. |
| `HANG` | A backup is stuck on an upload that will never finish. |
| `DOWN` | Backblaze's background service has stopped. The container restarts it within five minutes. |
| `WEDGE` | A leftover lock file stops new backups from starting. This follows a crash, a restart in the middle of a backup, or running out of memory. |
| `FROZEN` | Backblaze has [safety-frozen the backup](https://www.backblaze.com/computer-backup/docs/resolve-a-safety-freeze). You have to clear this yourself. |

Set `ENABLE_WATCHDOG=true`, or use the switch on the Settings tab, to have the container repair these faults itself, except `FROZEN`. It's off by default because it stops processes and deletes the lock file. The [troubleshooting guide](docs/troubleshooting.md#health-states) explains how each fault is recognised and repaired.

## Patched Wine

WineHQ's Wine holds a single upload to about 140 KB/s, whatever your connection can do. This is reported as [WineHQ bug 59893](https://bugs.winehq.org/show_bug.cgi?id=59893), with a fix submitted. Until Wine includes it, `latest-patched` and `beta` come with this project's own build of Wine, which has that fix and several others.

WineHQ hasn't reviewed these patches. `latest-patched` changes only at a release, once the beta has run the same Wine and patches. Every patch has a switch on the Settings tab and a variable that sets it. The variables take `1` for on and `0` for off, except `MOUNTPOINTS_AS_DIRS`, which takes [drive letters](docs/settings.md#patched-wine). A change takes effect when the container restarts.

<p><img src="docs/images/wine-patches.png" width="700" alt="The Wine patches panel, with a switch and an explanation for each patch"></p>

| Variable | `latest-patched` | `beta` | What it does |
|---|---|---|---|
| `WINE_SOCK_SEND_READY` | on | on | Fixes the upload limit above. |
| `WINE_SOCK_FDWRITE_REARM` | off | on | Roughly tripled the total upload speed of a live backup. Windows doesn't work this way. Needs `WINE_SOCK_SEND_READY`. |
| `WINE_SERVICE_TOKEN` | on | on | Lets Backblaze 10.0.3.1075 and later finish a backup. |
| `WINE_OFD_LOCKS` | on | on | Stops Wine running out of open files. |
| `WINE_CASE_CACHE` | off | on | Speeds up scans of Unraid user shares, where the check it avoids took half the time. |
| `WINE_HEAP_LFH_REUSE` | on | on | Cuts memory use. A backup of 15 million files went from 27 GB to 6.5 GB. |
| `WINE_SKIP_ANON_STATFS` | off | on | Speeds up scans of Unraid user shares that have a ZFS cache pool. |
| `MOUNTPOINTS_AS_DIRS` | off | off | Backs up ZFS datasets inside a drive as ordinary folders. Set it for each drive. Experimental. |

`latest-patched` gets `WINE_HEAP_LFH_REUSE` and `WINE_SKIP_ANON_STATFS` when the beta's Wine is next promoted to it.

Wine is licensed under the LGPL. The builds use [WineHQ's source](https://gitlab.winehq.org/wine/wine) with the patches in [`patches/`](patches/).

## Security

By default there's no login, and the connection isn't encrypted. Anyone who can reach port 5800 can use the Backblaze window, run the tools and change the settings. Don't open the port to the internet. To add a login on your own network, set all of these variables:

```text
SECURE_CONNECTION=1
WEB_AUTHENTICATION=1
WEB_AUTHENTICATION_USERNAME=you
WEB_AUTHENTICATION_PASSWORD=your-password
```

`VNC_PASSWORD` protects only the desktop, and only its first 8 characters count. The other tabs stay open without the login above. The HTTP API always asks for its own key.

To use your own certificates or connect with a VNC viewer on port 5900, see the [settings reference](docs/settings.md#web-interface-and-vnc).

## Troubleshooting

Start with `bb-doctor`, on the Tools tab or in a terminal. It checks for every fault this project has met and tells you what to do.

The [troubleshooting guide](docs/troubleshooting.md) covers these problems:

- [Backblaze never opens](docs/troubleshooting.md#backblaze-never-opens-and-the-log-says-wine-socket--function-not-implemented), or [the desktop stays black](docs/troubleshooting.md#the-desktop-stays-black)
- [Backblaze refuses your password](docs/troubleshooting.md#backblaze-refuses-your-password)
- [A drive isn't being backed up](docs/troubleshooting.md#a-drive-isnt-being-backed-up)
- [The backup stays on "Producing file lists" for hours](docs/troubleshooting.md#the-backup-stays-on-producing-file-lists-for-hours)
- [Nothing has been uploaded for some hours](docs/troubleshooting.md#nothing-has-been-uploaded-for-some-hours)
- [Uploads are slow](docs/troubleshooting.md#uploads-are-slow)
- [A "Permission Issue" warning](docs/troubleshooting.md#a-permission-issue-warning-names-bzdatabzreports), which you can ignore

## Reporting a problem

Look through the [open issues](https://github.com/iamfoz/backblaze-64-personal-wine-container/issues) first, in case someone has already found an answer. If not, open a new one and include:

- what you expected and what happened
- the output of `bb-version`
- the file made by `bb-report`, which you can run on the Tools tab or with `docker exec Backblaze64 bb-report`

`bb-report` leaves out passwords and keys, and replaces file names with codes. The guide explains [what it collects](docs/troubleshooting.md#what-bb-report-collects). Look through the file before you post it.

Fixes are welcome as pull requests.

## Credits

Backblaze 64 is maintained by [@iamfoz](https://github.com/iamfoz). It began as a fork of [@JonathanTreffler](https://github.com/JonathanTreffler/backblaze-personal-wine-container)'s Backblaze Personal Wine container, which was first developed by [@Atemu](https://github.com/Atemu/backblaze-personal-wine-container). It runs on [@jlesage](https://github.com/jlesage/docker-baseimage-gui)'s base image for graphical programs. Thank you to all of them, and to everyone who contributed to those projects:

<p><a href="https://github.com/JonathanTreffler/backblaze-personal-wine-container/graphs/contributors"><img src="https://contrib.rocks/image?repo=JonathanTreffler/backblaze-personal-wine-container" alt="Contributors to the original project"></a></p>

The Backblaze name, logo and client belong to Backblaze, Inc. The images don't contain the client. The container downloads it from Backblaze when you install it.
