# Settings reference

This page lists every variable, port and file you can set, with its default. The [README](../README.md) covers the few that most people need.

Set a variable with `-e NAME=value` in `docker run`, under `environment` in Compose, or in the container's edit window on Unraid. If a variable isn't in the Unraid window, choose **Add another Path, Port, Variable, Label or Device**, set **Config Type** to **Variable** and enter its name as the **Key**. Until you add it, the image's default applies.

Some settings also have a switch on the web interface's Settings tab. That switch wins over the variable.

## Backup client

| Variable | Default | What it does |
|---|---|---|
| `BACKBLAZE_VERSION` | `10.0.1.1069` on the stable images and in the Unraid template, empty on `latest-patched` and `beta` | Installs exactly this client version at each start, whether it's newer or older than the one you have. When it's empty, the next two variables decide. |
| `FORCE_LATEST_UPDATE` | `true` | Checks Backblaze for a newer client at each start and installs it. `false` keeps the installed version. |
| `DISABLE_AUTOUPDATE` | `false` | `true` skips the update check at start-up. |
| `ENABLE_WATCHDOG` | `false` | `true` lets the container [recover a stuck backup](troubleshooting.md#automatic-recovery) by itself. |
| `STARTUP_LOGFILE` | `/config/wine/dosdevices/c:/backblaze-wine-startapp.log` | Where the start-up script writes its log. |

The stable images stay on client 10.0.1.1069 because newer clients can't finish a backup under WineHQ's Wine. From 10.0.3.1075 on, the client loses a lock it needs, and only [patched Wine](../README.md#patched-wine) has the fix.

On Unraid, clearing the **Backblaze Version** box puts the template's value back. To leave the client unpinned on `latest-patched` or `beta`, remove the variable.

## User and files

| Variable | Default | What it does |
|---|---|---|
| `USER_ID` | `1000` (`99` in the Unraid template) | The user the client runs as. It must be able to read your files and write to the top folder of each drive. On a [read-only drive](../README.md#read-only-drives) it only needs to write to `.bzvol`. |
| `GROUP_ID` | `1000` (`100` in the Unraid template) | The group the client runs as. |
| `SUP_GROUP_IDS` | empty | More group numbers for that user, separated by commas. |
| `UMASK` | `0022` | The permissions mask for new files. |
| `TZ` | `Etc/UTC` | The [time zone](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones), such as `Europe/London`. Quiet hours use it, and their panel on the Settings tab shows the container's time. |
| `APP_NICENESS` | `0` | The client's priority, from `-20` (highest) to `19` (lowest). A value below 0 also needs `--cap-add=SYS_NICE`. |

## Desktop

| Variable | Default | What it does |
|---|---|---|
| `DISPLAY_WIDTH` | `900` | Width of the desktop in pixels. It must divide by 4. |
| `DISPLAY_HEIGHT` | `700` | Height of the desktop in pixels. It must divide by 4. |
| `DISABLE_VIRTUAL_DESKTOP` | `false` | `true` turns off Wine's virtual desktop. |
| `ENABLE_CJK_FONT` | `0` | `1` installs a font with Chinese, Japanese and Korean characters. |

## Patched Wine

These work on `latest-patched` and `beta`. Each takes effect when the container restarts.

| Variable | `latest-patched` | `beta` |
|---|---|---|
| `WINE_SOCK_SEND_READY` | `1` | `1` |
| `WINE_SOCK_FDWRITE_REARM` | `0` | `1` |
| `WINE_SERVICE_TOKEN` | `1` | `1` |
| `WINE_OFD_LOCKS` | `1` | `1` |
| `WINE_CASE_CACHE` | `0` | `1` |
| `WINE_HEAP_LFH_REUSE` | `1` | `1` |
| `WINE_SKIP_ANON_STATFS` | `0` | `1` |
| `MOUNTPOINTS_AS_DIRS` | empty | empty |

The README explains [what each patch does](../README.md#patched-wine).

`MOUNTPOINTS_AS_DIRS` takes `all` (or `on`), `off`, or drive letters such as `d,e`. Any other value is left off, and the start-up log says so. On the drives it covers, file systems mounted inside the drive, such as ZFS datasets, appear as ordinary folders and are backed up. Two things to know first:

- A dataset you already back up under its own letter uploads again under its new path. Remove the old letter once the new drive has caught up.
- If one mapped drive sits inside another, its files are backed up twice.

## Web interface and VNC

| Variable | Default | What it does |
|---|---|---|
| `SECURE_CONNECTION` | `0` | `1` serves the web interface over HTTPS and encrypts VNC. Plain HTTP requests are sent on to HTTPS. |
| `SECURE_CONNECTION_VNC_METHOD` | `SSL` | How VNC is encrypted, `SSL` or `TLS`. Your VNC viewer must support the one you choose. |
| `SECURE_CONNECTION_CERTS_CHECK_INTERVAL` | `60` | Seconds between checks for changed certificate files. |
| `WEB_AUTHENTICATION` | `0` | `1` asks for a user name and password. It needs `SECURE_CONNECTION=1`. |
| `WEB_AUTHENTICATION_USERNAME`, `WEB_AUTHENTICATION_PASSWORD` | empty | The login. Set both. |
| `WEB_AUTHENTICATION_TOKEN_VALIDITY_TIME` | `24` | Hours before you have to log in again. |
| `WEB_AUTHENTICATION_ALLOW_INSECURE` | `0` | `1` allows the login without `SECURE_CONNECTION`. Use it only behind a proxy that provides HTTPS. |
| `VNC_PASSWORD` | empty | A password for the desktop, in the browser and in VNC viewers. Only the first 8 characters count. |
| `API_CORS_ORIGINS` | empty | Web origins allowed to call the [HTTP API](api-v1.md) from a browser, separated by commas. There is no wildcard. |

The container is built on [jlesage/docker-baseimage-gui](https://github.com/jlesage/docker-baseimage-gui), and the [other variables it documents](https://github.com/jlesage/docker-baseimage-gui#environment-variables) work here too.

## Ports

| Port | Use | Variable that moves it |
|---|---|---|
| 5800 | The web interface and the HTTP API | `WEB_LISTENING_PORT` |
| 5900 | VNC viewers. Leave it unmapped if you only use a browser. | `VNC_LISTENING_PORT` (`-1` turns VNC off) |

You can map either to any port on the host. The variables change the port inside the container, which only matters with host networking.

## Certificates

With `SECURE_CONNECTION=1`, the container makes its own certificates, and browsers warn about them. To use yours, put PEM files at these paths:

| File | Content |
|---|---|
| `/config/certs/web-privkey.pem` | Private key for the web interface |
| `/config/certs/web-fullchain.pem` | Certificate for the web interface, with any intermediate certificates |
| `/config/certs/vnc-privkey.pem` | Private key for VNC |
| `/config/certs/vnc-fullchain.pem` | Certificate for VNC, with any intermediate certificates |

The container notices when these files change and reloads them.

## VNC password in a file

A password in `VNC_PASSWORD` is visible to anyone who can run `docker inspect`. To avoid that, write the password to `/config/.vncpass_clear` and restart the container. It stores a scrambled copy in `/config/.vncpass` and deletes the clear one. The scrambling can be undone, so keep `/config` private.

## Recovery thresholds

These tune the health check and the watchdog. All take whole numbers, and anything else falls back to the default. So does `0` for `WATCHDOG_INTERVAL`.

| Variable | Default | What it does |
|---|---|---|
| `STALL_MIN` | `20` | Minutes before a stuck upload counts as `HANG`. Raise it if a very slow connection needs longer than that to send 10 MB. |
| `LOCK_AGE_MIN` | `245` | Minutes after which a lock file counts as stale even if no new failures are being logged. |
| `LOCK_FAILS` | `5` | Recent lock failures in the log before the state counts as `WEDGE`. |
| `LOCK_GRACE_MIN` | `2` | Minutes a backup process must have been running before it's assumed to own the lock. |
| `SERVICE_GRACE_MIN` | `3` | Minutes Backblaze has after it starts to bring its service up, before a missing service counts as `DOWN`. |
| `WATCHDOG_INTERVAL` | `300` | Seconds between the watchdog's checks. `0` counts as unset. |
| `FD_RESTART_PCT` | `85` | Restart Backblaze's service when Wine's open files reach this percentage of the limit. Anything below 10 counts as 10. |
| `COOLDOWN_MIN` | `30` | Minutes to wait after a repair before trying another. It's raised if you set it at or below `STALL_MIN`. |

## Quiet hours, and pausing once

**Settings > Quiet hours** pauses the backup on a weekly schedule. The same panel, and the **Pause** panel on the Status tab, can also change things once:

- **Pause until a time**: for 1 or 4 hours, until 07:00, or until a time you choose, up to 24 hours ahead. It works with quiet hours off. If a window is open when it ends, the backup stays paused until the window ends. The exception is a window in which you had already started the backup yourself: the backup starts again when the pause ends or you undo it.
- **Skip the next window**: the backup runs through that window as if it weren't there. During a window, it skips the rest of it. A different window at the same time still counts. Changing or removing the window ends the skip.

**Undo** takes either one back. Starting the backup yourself ends a pause, and holds off an open window until it ends. If a pause covers part of a window you skipped, the skip ends.

Both survive a restart. They aren't part of the settings export. All times are in the container's time zone, set by `TZ`.

## Moving settings to another container

**Settings > Backup and restore** exports the container's own settings to one JSON file: API keys, notifications, quiet hours, warning choices, the automatic recovery switch, the `bb-doctor` options, the drives in `MOUNTPOINTS_AS_DIRS`, the Wine switches, exclusion rules and the client's settings. With a passphrase, the keys and notification addresses go into the file encrypted. Without one they're left out.

To import a file, choose it and select **Check this file**. The page lists what would change in each section, with nothing written yet. Clear the box beside a section to leave it as it is, then select **Import ticked sections**. An import replaces the whole section, so API keys that aren't in the file stop working, and it can turn automatic recovery on. The list says so when that would happen. Tokens, addresses and message templates are only described as changing, never shown.

`bb-settings` does the same from a terminal:

```bash
docker exec -it --user app Backblaze64 bb-settings export /config/bb64-settings.json
docker exec -it --user app Backblaze64 bb-settings preview /config/bb64-settings.json
docker exec -it --user app Backblaze64 bb-settings import /config/bb64-settings.json
```

`--only` takes a list of the sections to check or import, such as `--only quiet_hours,client`. In a terminal, `preview` can't read what the client is set to now, so it lists every client setting in the file.

The file doesn't hold the backup's identity. To move a whole backup to another host, stop the container, copy its `/config` folder, and mount the same drives under the same letters, `.bzvol` folders included. You can also sign in on the new container and choose **Inherit Backup State** in Backblaze's settings window.

> [!WARNING]
> Once the new container has started, don't start the old one again. Running one backup from two places, or going back to an older copy of `/config` after a backup has run, can cause a [safety freeze](https://www.backblaze.com/computer-backup/docs/safety-freeze). Backups stop, and you may have to upload everything again.
