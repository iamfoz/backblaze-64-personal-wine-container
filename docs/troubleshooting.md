# Troubleshooting

Start with the checks the container can do for you:

```bash
docker exec Backblaze64 bb-doctor
```

`bb-doctor` checks the installation for every fault this project has met and says what to do about each one. Add `--fix` to repair what it can repair safely. The Tools tab of the web interface runs the same check from the browser, and the Status tab lists whatever Backblaze itself says needs attention.

If you're still stuck, [report the problem](../README.md#reporting-a-problem).

## Problems and fixes

### Backblaze never opens, and the log says `wine: socket : Function not implemented`

Docker 29.4.2 blocks a system call that Wine needs in the `latest`, `ubuntu24`, `main` and `vX.Y.Z` images. Update Docker to 29.4.3 or later. If you can't, use the `ubuntu26` image, whose Wine doesn't make that call.

### The desktop stays black

The container may not be allowed to write to its config folder, so Backblaze can't be downloaded or installed. Check that the user in `USER_ID` and `GROUP_ID` owns that folder.

If that doesn't help, run the container as root by setting both to `0`. Some Synology devices also need `--privileged`. That gives the container full control of the host, so try everything else first.

If the container can't download Backblaze on its first start, it keeps trying, at most five minutes apart. `docker logs Backblaze64` shows each try and why it failed, such as no internet access or a `BACKBLAZE_VERSION` that doesn't exist. To make it try again straight away, select **Try the download now** on the Monitor, Status or Tools tab.

### The installer was closed before you signed in

Select **Run the installer again** on the Monitor, Status or Tools tab. The container closes the Backblaze window, downloads the installer again and opens it on the desktop, which takes a minute or two. Restarting the container does the same.

If nothing opens, `docker logs Backblaze64` shows why. You can then ask again. The button is only there until you sign in, and it never touches a client that is signed in.

### The installer's first screen is blank except for one box

This happens on images up to v10.2.2. The screen still works: type your Backblaze email address in the box and press Enter.

### The installer says this is a server operating system

Restart the container. At every start it sets Wine to report Windows 10, which is what the installer looks for.

If that doesn't help on a new installation, stop the container, empty the config folder and start again. Don't do that to a working backup, because the config folder holds its identity.

### Backblaze refuses your password

Your keyboard layout may not match the container's. Select the eye beside the password box to see what was typed. To paste the password, open the panel at the left edge of the desktop, put the password in the **Clipboard** box, close the panel, then press Ctrl+V in the password box.

### A drive isn't being backed up

In the Backblaze window, open **Settings** and tick the drive under **Hard Drives**. If it isn't listed, check that the folder is mounted at `/drive_d`, `/drive_e` and so on, then restart the container.

If the drive is a ZFS pool, or holds other file systems, see [Volumes](../README.md#volumes).

Backblaze also refuses a drive if it can't write to the `.bzvol` folder at the top of it. `bb-doctor` names the drive and gives the repair. If you mounted the drive read-only, see [Read-only drives](../README.md#read-only-drives).

### The backup stays on "Producing file lists" for hours

Backblaze stops listing a disk at the first folder it can't open, and backs up nothing after it. The cause is usually a name that Linux allows and Windows doesn't, such as one with a quote in it or a dot at the end, or a folder the container's user can't read. `bb-doctor` names the folder and the reason.

### Files are listed as skipped

Backblaze has given up on these files and won't try them again. The Status tab lists them with the reason. For "bad permissions", check that the user in `USER_ID` can read the file.

### "Nothing has been uploaded" for some hours

The container shows this warning when files are waiting, nothing explains the wait and no upload has finished for three hours. The three hours start again after a pause, a scan or a restart. There's no warning if you've set Backblaze to a schedule other than **Continuously**.

Open the desktop to see what Backblaze says, and run `bb-doctor`. If you dismiss the warning, it stays away for this wait. It can come back three hours after the next upload, pause, scan or restart.

The matching notification is off by default. To turn it on, open **Settings > Warnings and events** and tick **Notify** beside **Nothing uploaded for three hours**. If you also have the notification for a stalled backup, this one is held back during a stall and for three hours after it clears. It's then sent if there has still been no upload.

### Uploads are slow

WineHQ's Wine holds a single upload to about 140 KB/s, whatever your connection can do. An image with [patched Wine](../README.md#patched-wine) removes that limit.

On any image, keep the client to between 4 and 8 threads. In the Backblaze window, open **Settings > Performance**, clear **Automatic Threading/Throttle** and choose the **Maximum Number of Backup Threads**. Left on automatic, the client can start dozens of uploads at once, which can lock up Wine and stop the backup. Many small files upload far more slowly than a few large ones.

### A "Permission Issue" warning names `bzdata\bzreports`

Ignore it. Backblaze's own check gives a false alarm under Wine. The client writes to that folder without trouble.

## Health states

`docker ps` and Unraid's Docker page show whether the container is healthy. The check looks at the backup itself, so a stuck upload counts as unhealthy even while the programs are still running. You can ask for the state at any time:

```bash
docker exec Backblaze64 bb-health
```

| State | Meaning |
|---|---|
| `OK` | Nothing is wrong. A container that is idle, newly installed or signed out is healthy. Until you sign in, it also says where to do that. |
| `HANG` | A backup is stuck on an upload that will never finish. Either the log has stopped, one 10 MB part has been uploading for 20 minutes, or the client is waiting for an upload process that no longer exists. |
| `DOWN` | Backblaze's background service, `bzserv`, has stopped, so no backup can start. The container restarts it within five minutes. |
| `WEDGE` | A lock file left by an earlier backup stops every new one from starting. This follows an out-of-memory kill, or a restart in the middle of a backup. |
| `FROZEN` | Backblaze has safety-frozen the backup. Nothing in the container can clear this. Follow [Backblaze's steps](https://www.backblaze.com/computer-backup/docs/resolve-a-safety-freeze). |

`HANG` and `WEDGE` need several signs to agree before they're reported. For `WEDGE`, the lock file must exist, the log must show repeated failures to take it, and no running backup may be old enough to own it.

## Automatic recovery

Set `ENABLE_WATCHDOG=true`, or use the switch under **Settings > Automatic recovery**, and the container repairs these faults itself, except `FROZEN`. It checks every five minutes:

- `HANG`: it stops the stuck backup, and Backblaze's service starts a new one.
- `WEDGE`: it deletes the stale lock file.
- `DOWN`: it starts the service if the container's normal restart hasn't worked within half an hour.
- Too many open files: client 10.0.3.1075 can leak open files until Wine reaches its limit. At 85% of the limit, the watchdog restarts the service, which releases them.

It then waits 30 minutes before trying anything else, so a fault it can't fix doesn't cause repeated restarts. Each repair is logged, shown on the Status tab and can send a notification.

It's off by default because it deletes a file and stops processes. The [recovery thresholds](settings.md#recovery-thresholds) can be changed.

## What bb-doctor repairs

With `--fix`, `bb-doctor` repairs these:

- the file that lets Backblaze's own updater pass its Windows version check
- missing links to your drives, and missing images in the Backblaze window
- a stopped Backblaze service, a stuck upload, a stale lock or leaked open files
- a drive's identity file, `.bzvol/bzvol_id.xml`, when it differs from Backblaze's own record for that drive letter. The old file is kept beside it. If you've put a different disk at a letter that was already backed up, don't use `--fix`: the new disk would take on the old one's identity.

Each repair is counted at the end of the report and listed on the Status tab. For anything else, such as too little memory or a full disk, it tells you what to do.

## What bb-report collects

`bb-report` builds a `.zip` file you can attach to a bug report:

```bash
docker exec Backblaze64 bb-report
```

The file is saved in your config folder as `bb-report-<date>-<time>.zip`. If you run `bb-report` on the Tools tab instead, you can download or delete the file there. `bb-report --list` shows what would be collected without collecting it.

Backblaze's working files hold a live login token, encryption keys and a full list of your files. None of those are collected. The bundle is built from a fixed list of safe sources.

File and folder names are replaced with codes, one for each part of the path:

```text
D:\MediaStore\Photos\Holiday\IMG_0042.CR2   ->   D:\9f2c1a4b7e88\3d5a1c9b2e77\...\a71c....CR2
```

The same name always gets the same code, so a bundle can show that every failure is in one folder without showing the folder's name. Drive letters and known file extensions are kept. So are the names of system folders and of Backblaze's own program and data folders, such as `C:\Program Files\Backblaze`, because they say nothing about you. The codes depend on a secret stored in your config folder, which never goes into a bundle.

Passwords, tokens, email addresses, IP addresses and the machine's name are taken out wherever the bundle builder recognises them. The list of disks shows sizes and mount points, but not the name of the dataset, network share or volume behind each one.

Two bundles from one container can therefore be matched to each other. To break that link for later bundles:

```bash
docker exec -it Backblaze64 bb-report --regenerate-hashes
```

Read through a bundle before you post it.

## Useful commands

| Command | What it does |
|---|---|
| `docker logs Backblaze64` | Shows the container's log |
| `docker exec -it Backblaze64 bb-monitor` | Opens the upload monitor in a terminal. Press `q` to leave. |
| `docker exec Backblaze64 bb-version` | Shows the image, Wine and client versions, and whether Backblaze has a newer client |
| `docker exec --user app Backblaze64 winecfg` | Opens Wine's settings on the desktop |
| `docker exec --user app Backblaze64 wine explorer` | Opens a file browser on the desktop, showing what Backblaze can see |
