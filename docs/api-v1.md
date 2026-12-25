# HTTP API, version 1

The API gives read and control access to any consumer outside the browser. Examples: a
status display, an automation system, a script, or a plugin. A key
authenticates each request. The container serves the API on the same port as the web interface, so you do not
need to publish another port.

`WEB_AUTHENTICATION` and `SECURE_CONNECTION` control access to the web interface.
`/api/v1/` is the only path that this login does not protect, because a consumer that is not
a browser cannot complete a login. A key protects the API instead.

## Turning it on and off

The API is active when at least one key exists that is not revoked or expired, and the
switch on the API tab is on, which it is unless you turn it off. Otherwise the API answers
`404` on every path. A container that nobody has configured does not show that the API is
present.

Create a key from the **API** tab of the web interface, or from a terminal:

```
docker exec <container> bb-apikey create --label "status display" --scope read
```

The container prints the secret one time and stores only a SHA-256 of it. If you lose the
secret, revoke the key and create another. `bb-apikey list` shows the keys that exist,
`bb-apikey revoke <id>` revokes one key, and `bb-apikey permissions` prints the permissions
that you can grant. `create` and `list` say so when the API is switched off.

`--scope` is repeatable. Pass `--all` instead to grant every permission that is currently
available, skipping any that are reserved for a future release. `--expires-days N` makes the
key stop working N days from now. Omit it for a key that never expires, as something
long-running needs.

## Authenticating

Send the key as a bearer token:

```
curl -H "Authorization: Bearer bb64_1a2b3c4d_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx" \
     https://<host>:<port>/api/v1/status
```

A key has the form `bb64_<id>_<secret>`. The `<id>` is public. It identifies the key in the
listings and in the log, so you can trace a failed request and the secret does not appear
anywhere.

| Response | Meaning |
|---|---|
| `200` | The request succeeded. |
| `202` | A report or a tool run started, or your request joined one that was already running. |
| `400` | The request body is malformed, or it holds a value or an option that the API does not accept. |
| `401` | The key is missing, malformed, revoked, or expired, or it does not hold the permission for this endpoint. |
| `403` | The tool option also needs `diagnose:repair`. |
| `404` | No active key exists, the API is switched off, or the endpoint, job or link does not exist. |
| `413` | The request body is larger than 1,000,000 bytes. |
| `502` | The API tried the action, and the client reported a failure. |
| `503` | The client's tool is not present in the container. |

A `401`, and a `404` because no active key exists or the API is switched off, have an empty
body. Every other error has a JSON body that says what went wrong: in `detail` when a
control action fails, and in `error` otherwise.

`401` covers a wrong key and a correct key without the necessary permission, so a
key learns nothing about the permissions that it does not hold.

### The switch

When a live key exists, the API tab shows a switch. Off, every path answers 404 and the
keys are kept. On, they work again at once. Use it to stop the API for a while without
making every consumer a new key afterwards.

## Ready-made examples

When you create a key on the API tab, the page shows these three beside it with your address
and the key already filled in. They need the `read` permission. The page makes them itself and
keeps nothing, so copy what you want before you leave it.

They are written for `https` with the container's own certificate, which is self-signed. Each
has one setting that accepts it, and you can leave that out if your certificate is trusted.
For plain `http`, change the scheme and leave the setting out as well. The key then travels
unencrypted.

A command line:

```
# -k accepts a self-signed certificate, which this container makes for itself. Leave it out if yours is trusted.
curl -k -H "Authorization: Bearer bb64_1a2b3c4d_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx" "https://<host>:<port>/api/v1/status"
```

Home Assistant, as five sensors from one request. A sensor with no figure yet shows as
unavailable:

```yaml
# For configuration.yaml. If it has a rest: section already, add the list item to that one.
rest:
  - resource: "https://<host>:<port>/api/v1/status?fields=state,backup,rate_bytes_per_sec"
    scan_interval: 60
    # Accepts the self-signed certificate. Leave it out if yours is trusted.
    verify_ssl: false
    headers:
      Authorization: "Bearer bb64_1a2b3c4d_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
    sensor:
      - name: "Backblaze state"
        unique_id: backblaze_state
        value_template: "{{ value_json.state | default('unknown', true) }}"
      - name: "Backblaze backed up"
        unique_id: backblaze_percent
        value_template: "{% set b = value_json.backup | default({}, true) %}{{ b.pct }}"
        availability: "{% set b = value_json.backup | default({}, true) %}{{ b.pct is number }}"
        unit_of_measurement: "%"
        state_class: measurement
      - name: "Backblaze upload rate"
        unique_id: backblaze_rate
        value_template: "{{ value_json.rate_bytes_per_sec }}"
        availability: "{{ value_json.rate_bytes_per_sec is number }}"
        unit_of_measurement: "B/s"
        device_class: data_rate
        state_class: measurement
      - name: "Backblaze remaining"
        unique_id: backblaze_remaining
        value_template: "{% set b = value_json.backup | default({}, true) %}{{ [b.total_bytes - b.done_bytes, 0] | max if b.total_bytes is number and b.done_bytes is number else none }}"
        availability: "{% set b = value_json.backup | default({}, true) %}{{ b.total_bytes is number and b.done_bytes is number }}"
        unit_of_measurement: "B"
        device_class: data_size
        state_class: measurement
      - name: "Backblaze files remaining"
        unique_id: backblaze_files_remaining
        value_template: "{% set b = value_json.backup | default({}, true) %}{{ b.remaining_files }}"
        availability: "{% set b = value_json.backup | default({}, true) %}{{ b.remaining_files is number }}"
        unit_of_measurement: "files"
        state_class: measurement
```

Prometheus:

```yaml
# For prometheus.yml. If it has scrape_configs: already, add the list item to that one.
scrape_configs:
  - job_name: backblaze
    scheme: https
    metrics_path: "/api/v1/metrics"
    authorization:
      type: Bearer
      credentials: "bb64_1a2b3c4d_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
    tls_config:
      # Accepts the self-signed certificate. Leave it out if yours is trusted.
      insecure_skip_verify: true
    static_configs:
      - targets: ["<host>:<port>"]
```

## Permissions

You grant each permission for one operation. There are no tiers, because no permission
includes another one.

| Permission | Grants |
|---|---|
| `read` | Status: rates, progress, memory, latency, health. No file names. |
| `read:files` | Adds the names of the files that the client backs up. |
| `control:backup-now` | Start a backup if one is not already running. |
| `control:pause` | Pause a running backup. |
| `report` | Generate and download a diagnostic bundle. |
| `diagnose` | Run `bb-doctor`, `bb-health` and `bb-version` and read their output. |
| `diagnose:repair` | Also switch on `bb-doctor --fix`, which changes files in the prefix. It admits a key to every tool on its own. |
| `configure` | Change the backup client's settings: threads, throttle, and the like. Not the file selection, the exclusions or the schedule. |

`control` is a shorthand for both control operations. The container expands the shorthand
when it creates the key, so it always stores the explicit list.

Grant the smallest set that works. A display that shows the rate and the progress needs
`read` alone. If you do not grant `read:files`, a compromised key cannot list everything on
the array.

## Endpoints

### `GET /api/v1/status`

Requires `read`. The whole monitor payload. See the field reference below.

`?fields=` limits the response to the top-level fields that you name, separated by commas.
Every response also carries `schema` and `ok`:

```
curl -H "Authorization: Bearer <key>" "https://<host>:<port>/api/v1/status?fields=rate_bytes_per_sec,paused"
```

The comma can be percent-encoded, as most HTTP libraries send it, and you can repeat the
parameter.

The API ignores a name that the payload does not have, and does not refuse the request. A
consumer that you built for a newer container keeps working on an older container
that does not have a field.

### `GET /api/v1/key`

Any valid key. This endpoint describes the key that you present. A consumer can
find its permissions this way. It does not have to try each endpoint and collect the refusals.

```json
{ "schema": 1, "id": "1a2b3c4d", "permissions": ["read", "read:files"] }
```

### `GET /api/v1/control`

Requires at least one `control:` permission. It lists only the operations that the key
holds. It also reports whether the client's control tool is present.

```json
{
  "schema": 1,
  "available": true,
  "actions": [ { "name": "pause", "does": "ask the running backup to pause, cooperatively" } ]
}
```

### `POST /api/v1/control/backup-now`

Requires `control:backup-now`. Starts a backup if one is not running. No body.

### `POST /api/v1/control/pause`

Requires `control:pause`. Asks a running backup to pause. No body.

Both return:

```json
{ "schema": 1, "action": "pause", "ok": true, "detail": "..." }
```

A pause is cooperative. The API asks the client to stop, and it does not touch the client's
process. The API never stops a process by force. To end a pause, start a backup. There
is no separate resume. If quiet hours are on, or a pause until a chosen time is set on the
Settings or Status tab, `backup-now` ends that pause too. The backup then runs until the next window.

A pause does stop the uploads. Measured on a live backup: 8 transfers completed in the
minute before the pause, and none at all in the two minutes after. The transfers started
again on `backup-now`.

A pause is not immediate. The client first completes the transfers that it already started.
This is the reason to ask the client to stop and not to stop it by force. The Backblaze
window shows the backup as still running until those transfers complete. That window is not
late. It waits for the same event.

`paused` becomes true when you request the pause. `draining` stays true until the client
has stopped. A consumer that shows a settled state must wait for `draining` to
become false. Do not treat the request itself as the completed pause.

### `POST /api/v1/report`

Requires `report`. It starts a diagnostic bundle and returns `202` immediately. The bundle
is not instant to generate, and a request that waits for it can time out at some point in
between.

```json
{ "schema": 1, "job": "a0bee5df9a11", "state": "running", "joined_existing": false }
```

The container builds one bundle at a time. If you send a second request while a bundle is
running, the API returns the same job with `joined_existing: true`. It does not build the
bundle twice over the same config.

### `GET /api/v1/report/<job>`

Requires `report`. Poll until `state` is `done` or `failed`.

```json
{
  "schema": 1, "job": "a0bee5df9a11", "state": "done", "size_bytes": 148213,
  "name": "backblaze64-diag-202609041420.zip",
  "download": "report/download/xh-qAnV10It3gPqS4YCfcwGGNjClD4",
  "download_expires_in": 298
}
```

`download` is relative to `/api/v1/`. The container discards a finished job one hour after
the job started.

`name` is the file name of the bundle. The container stores the bundle in `/config/bb-diag`
as `backblaze64-diag-YYYYMMDDHHMM.zip`. The name has a `-2`, `-3` suffix when two bundles
are made in the same minute. The bundle stays there after the download link expires. You
can download it again, or delete it, from the Tools tab of the web interface.

### `GET /api/v1/report/download/<token>`

**This endpoint takes no bearer token, and you must not send one.** The link is the
credential because this is the URL a browser follows, and a key in a
URL ends up in browser history, in server logs and in a `Referer` header.

You can use the link one time only, and it is valid for approximately five minutes. A fetch
returns the zip and cancels the token. A second fetch, or one made after the link expires,
returns `404`. Generate another bundle if you need it again.

The bundle contains no file names, no account details and no keys, but it does describe the
host. Examine it before you send it anywhere.

### `GET /api/v1/summary`

Requires `read`. The status as a few lines of plain text: build and uptime, state and rate,
progress and ETA, health, today's uploads. It is what a maintainer asks for first in a
support thread. No file names.

### `GET /api/v1/metrics`

Requires `read`. The numbers in the status payload in Prometheus text format, as gauges
with a `bb64_` prefix: rate, threads, pause, progress, ETA, scan, memory, swap, RTT,
skipped files, each health warning as `bb64_health_warning{kind="..."}`, today's uploads
and retries, bytes uploaded today, the time of the last upload, compression saved, days since a completed pass. The kinds are the ones that
[`health`](#health) lists.

`bb64_health_warning` reads 1 only while the warning is raised and has not been dismissed:
an alert on a state somebody has already looked at and accepted would fire for as long as
that state lasts, which is how a pager stops being read. A dismissed warning reads 1 on
`bb64_health_dismissed{kind="..."}` instead, so a dashboard can still show it and a rule
can still be written on it.

### `GET /api/v1/events`

Requires `read`. A server-sent event stream. One `state` event when the state, the pause,
the health warnings, the skipped count, completion or milestones change, with a JSON
object holding those fields and a time. A comment line every fifteen seconds keeps the
connection alive. The stream closes when you disconnect.

```
event: state
data: {"time": 1788563939, "state": "Paused", "paused": true, "pause_label": {...}, ...}
```

### `GET /api/v1/openapi.json`

Any valid key. The OpenAPI 3.1 document for this API. The same file is in the repository
at `docs/openapi.json`.

### `GET /api/v1/tools`

Requires `diagnose` or `diagnose:repair`. The tools this image ships, their options, and
whether each is present. `can_repair` says whether the presented key holds
`diagnose:repair`.

### `POST /api/v1/tools/<name>`

Requires `diagnose` or `diagnose:repair`. `<name>` is `doctor`, `health` or `version`. The
body may carry `{"options": ["fix"]}`. An option that changes files requires
`diagnose:repair`, and the API answers 403 without it. One run per tool at a time. A second
request joins the run with `joined_existing: true`. Returns the job.

`bb-doctor` output can name drives and directories, and `read:files` gates those
everywhere else in this API. A key that holds `diagnose` but not `read:files` still gets a
job back, but `lines` is `null` and the response carries `"withheld": "read:files"` instead
of the tool's output.

### `GET /api/v1/tools/job/<id>`

Requires `diagnose` or `diagnose:repair`. The job, with the tool's output so far in
`lines`. `state` is `running`, `done` or `failed`. `exit_code` is the tool's exit code. For
`bb-doctor`, 1 means it found problems, and `result` gives the meaning. The container
discards a finished job after an hour.

The same `read:files` gate applies here as on the run route above. Without it, `lines` is
`null` and `"withheld": "read:files"` is added in place of the tool's output.

## Schema versioning

Every response carries `"schema"`. You release a consumer independently of this container,
so the payload is a contract from the moment it ships.

Within a version, fields may be **added**. Nothing is removed, renamed, or has its units or
meaning changed. If that becomes necessary, the number goes up and `/api/v2/` appears
alongside. Read `schema` and refuse to show what you do not recognise.

Any field can be `null` when the figure behind it is not available. Examples: a scan is not
running, the platform offers no round-trip time, or the client has not reported yet. Treat
`null` as "unknown", never as zero.

## Field reference: `GET /api/v1/status`

All values are in raw units. Bytes are bytes, seconds are seconds, times are Unix epoch
seconds. The container formats nothing, because a consumer wants to graph a number or
format it for the consumer's locale.

### Top level

| Field | Type | Meaning |
|---|---|---|
| `schema` | int | Contract version. Currently `1`. |
| `ok` | bool | `false` means that the collection failed. An `error` string replaces the other fields. |
| `build` | string | The build of this container that is running. Give this value in a bug report. |
| `time` | int | When the container took this snapshot, epoch seconds. |
| `poll_interval_seconds` | number | How often the container refreshes. A faster poll gives nothing more. |
| `state` | string | What the client reports it is doing. It reads `Paused` during a pause, and `Checking` while the client re-checks files it has already sent, when nothing is being uploaded and no thread runs. |
| `setup` | object, null | How far the first sign-in has got. See below. `null` before the first reading. |
| `paused` | bool | Whether a backup is paused. Use this field to draw a pause button. |
| `threads` | int | Upload threads currently running. |
| `rate_bytes_per_sec` | int | Current upload rate. |
| `session_bytes` | int | Uploaded since this container started. |
| `chunks_last_minute` | int | Chunks completed in the last 60 seconds. |
| `uptime_seconds` | int | How long the monitor has been running. |
| `skipped_files` | object, null | How many files the client has stopped trying to back up. See below. |
| `skipped_list` | object, null | Those files by name. See below. Always `null` without `read:files`. |
| `last_backup_days` | number, null | Days since a backup completed. |
| `upload_pod` | string, null | The storage host in use. |
| `compress_saved_bytes` | int, null | Bytes saved by compression. |

### `setup`

Whether anybody has signed in to Backblaze yet. Before that, `state` reads `Idle` and the
figures are zeros, as they do for a backup with nothing to do.

| Field | Type | Meaning |
|---|---|---|
| `signed_in` | bool | `true` once an account has been signed in. Nothing is backed up before that. |
| `stage` | string | `installing`, `sign_in`, `closed` or `signed_in`. |

- `installing`: the client is being downloaded, or a failed download is waiting to be tried again.
- `sign_in`: Backblaze's installer is open on the desktop and asks for the account.
- `closed`: the installer was closed before anybody signed in.
- `signed_in`: the setup is done.

### `activity`

What the client is working on right now. `null` when it is doing nothing.

| Field | Type | Meaning |
|---|---|---|
| `phase` | string | `Uploading`, `Preparing`, `Finishing`, `Producing file lists`, `Uploading backup records`. |
| `file` | string, null | The file. Always `null` without `read:files`. |
| `part` | int, null | Which part of a multi-part file. |
| `internal` | bool | `true` when the client is working on its records and not on one of your files. |

### `skipped_files`, `skipped_list`

Files that the client has stopped trying to back up. It does not queue them and does not
retry them, so a `skipped_files.total` above zero means that data is unprotected. Both are
`null` when the client's report lists no file.

| Field of `skipped_files` | Type | Meaning |
|---|---|---|
| `total` | int | How many files. Alert on this. |
| `top_reason` | string | The reason that most of them have, as the client names it. |
| `reasons` | object | The count for each reason. |

`skipped_list` names the files. It is always `null` without `read:files`.

| Field of `skipped_list` | Type | Meaning |
|---|---|---|
| `total` | int | How many files the client's report names. |
| `shown` | int | How many of them are in `files`, 500 at most. |
| `reasons` | object | The count for each reason, over all of them. |
| `files` | array | `{path, reason, name}` for each file, newest first. `path` is the Windows path. |

### `inherit`

`null`, or `{stage, stage_label, failed, pct, downloaded, total, clump, clumps, kbit, at,
result}` while the client is pulling another machine identity's backup state into this one.
Nothing is backed up until it finishes, and the counters read zero because the client has not
rebuilt them. A reinstall that lost `bzinstall.xml` is what starts one. `failed` is `true`
when the client reports that the inherit finished badly.

### `pause_label`

The pause as text, or `null` when not paused: `who` (`here`, `client` or `unknown`),
`title`, `detail`, the client's `code`, `until` as epoch seconds and `until_str` as local
`HH:MM`, with the day in front when that is needed. For a pause held by quiet hours, or by a pause
until a chosen time, `until_str` is when that ends and `until` is still the client's own deadline,
which is set again every two hours. `here` means the pause was set from the Monitor, this API or bzcli, and `client` means
the client paused itself, for example `ca_down_but_network_alive` when Backblaze's cluster
authority is not answering.

### `client`

`null`, or what the Backblaze client reports about itself through `bzcli`, read on a
slow cycle:

| Field | Meaning |
|---|---|
| `version` | The version of the client |
| `licence` | `status` and `type` as Backblaze report them, plus `label` (the status in words), `expires_at`, `expires_on` and `days_left` when the status carries a date (`expires_20261004001046` is one), and `renewal_failure`, `renewal_failed` and `renewal_failed_at` |
| `encrypted` | Whether a private encryption key is set. Backblaze cannot recover a forgotten one |
| `cluster`, `cluster_url` | The datacentre cluster this account is assigned to |
| `safety_freeze` | Reported by the client, `not_frozen` or otherwise |
| `summary` | The client's one-line account of what it is doing |
| `transmit` | The state of the transmit process |
| `settings` | The current value of each setting the container can change |
| `schedule` | The client's backup schedule. Read only: the container never writes it |
| `drive_selection` | Per drive, `whichfiles`, `backed_up` and `system`. A drive reading `none` backs up nothing while still appearing ticked in the client's settings window |
| `selection_notices` | One entry per drive that warrants that warning: `key`, `drive`, `dismissed`, `hidden`, `critical` (always false) |
| `excluded_dirs` | Directories the client is set to skip |
| `at`, `ok`, `error` | When the reading was taken and whether it succeeded |

`system` is true for the container's drives: `C:` is the
Wine prefix, which holds the client install and the Windows layer, and whichever
letter the prefix maps to `/` is Wine's view of the container root. Neither should ever be
backed up, so neither raises the "set to back up nothing" warning, and neither appears in
`selection_notices`.

`drive_selection`, `selection_notices` and `excluded_dirs` name directories or drives on
the user's share, so a key without `read:files` receives `null` for all three.

The account email, the login and the host guid are never read. The container queries five
subtrees by path and `/backup/account` is not one of them.

### `GET /api/v1/client`

Requires `read`. The reading above in `client`, plus the `settings` that can be changed with
their current values and the client's description of each. `writable` says whether the key
holds `configure`.

```json
{ "schema": 1, "ok": true, "client": { "version": "...", ... }, "settings": [ ... ], "writable": false }
```

### `POST /api/v1/client`

Requires `configure`. Body `{"key": ..., "value": ...}`. Changes one setting. The keys are a
fixed list: `num_backup_threads`, `net_auto_throttle`, `net_throttle`, `max_filesize_mb`,
`numdays_warn_if_no_backup`, `online_hostname`, `allow_network_tests`, `backup_on_battery`.

Anything else is refused, including everything that decides what is backed up: the file
selection, the exclusions and the schedule. A wrong edit there stops a backup rather than
slowing one. The private encryption key verbs are not reachable at all.

`net_throttle` is megabits per second **per thread**, not for the backup as a whole, and
applies only with `net_auto_throttle` off.

A change is written to the client's configuration at once. Whether a running client honours
it without a container restart has not been established.

### `per_volume`

`null`, or a list of one entry per mapped drive: `guid`, `path`, `total`, `done`,
`remaining`, `pct`, `total_files`, `remaining_files` and `detached`, in order of drive
letter. `detached` is `true` for an older volume whose letter another one has since taken.
From the per-volume figures in the client's total and remaining files. `path` falls back to
the head of the volume guid when the client records no mount path for it.

Without `read:files`, `guid` is dropped from every row (a stable identifier for the
machine), and `path` is reduced to a bare drive letter such as `D:`, or `null` when the
client's mount path is longer than a bare drive root, because anything more names the
mounted share the way a full file path would. The numbers are unaffected. They say how much
of a drive is backed up without saying what is on it.

### `remaining_shape`

`null`, or `{avg_remaining, avg_done, ratio}` in bytes: the average size of a file still to
send against the average of one already sent. A high ratio means the remainder is made of
large files and will take longer than its count suggests.

### `rate_limits`

`null`, or `{per_thread, modelled, observed, verdict}` in bytes per second. Wine answers
`SIO_IDEAL_SEND_BACKLOG_QUERY` with a fixed 64 KB, so an upload connection holds at most
that much in flight and is bounded by that divided by the round trip. `per_thread` is that
bound and `modelled` is it multiplied by the live thread count. `verdict` is `at`, `below`
or `above`. Treat `modelled` as a floor of unknown tightness rather than a ceiling to tune
against. On a live container `observed` has been seen above it.

### `milestones`

`null`, or a list of `{key, label, at}` for milestones passed within the last week: `pct25`,
`pct50`, `pct75` and `tb1`, the first terabyte. Each appears once, for a week. One that the
backup had already passed when the container first saw it is not listed.

### `progress_history`

`null`, or a list of `{day, pct}` with one sample a day of percent complete, oldest first,
kept for about a year.

### `pause`

| Field | Type | Meaning |
|---|---|---|
| `paused` | bool | The same as the top-level `paused`. True from the moment that you request the pause. |
| `draining` | bool | True while the client is still completing the transfers that it already started. A pause is not immediate. Until this field goes false, the backup is stopping but has not stopped. `state` reads `Pausing` until then. |
| `until` | int, null | Epoch seconds the pause runs to. `null` means that it holds until you start a backup. |
| `reason` | string, null | The client's word for the cause, when it paused itself. |

A pause that the client set itself looks the same as one that you request
through the API. There is no separate resume. Starting a backup ends it.

### `backup`

Overall progress. `null` before the client has reported totals.

| Field | Type | Meaning |
|---|---|---|
| `done_bytes` / `total_bytes` | int | Uploaded, and selected for backup. |
| `pct` | number | Percentage complete. |
| `done_files` / `total_files` / `remaining_files` | int, null | File counts. |
| `eta_seconds` | number, null | Estimate, weighted by completed transfers. `null` until there is something to base one on, and once nothing has been uploaded for an hour. |
| `eta_date` | string, null | The same estimate as a calendar date, e.g. `17 Feb 2027`. The resolution is one day, because an estimate from a moving average is not accurate to the hour. |
| `eta_samples` | int | How many completed transfers the estimate rests on. A low number means a rough estimate. |

### `scan`

Present only while a file-list scan is running, `null` otherwise.

| Field | Type | Meaning |
|---|---|---|
| `dirs_done` / `dirs_total` | int | Top-level directories indexed. |
| `pct` | number | Percentage of directories indexed. |
| `files` / `bytes` | int, null | Found so far. |

### `memory_by_process`

The programs that use the most memory, largest first, or `null`. Each entry has a `name` and
`rss_bytes`.

The container memory figure alone does not say which program uses the memory. Users have
reported high memory after an update when the cause was the client, which reads a large file
list into memory during a scan. Use this field to name the program before you report a
problem.

### `recovery`

What the container did for itself in the last 24 hours, oldest first: `{at, source, text}`,
where `source` is `watchdog` (a stale lock removed, a stuck pass stopped), `service` (bzserv
restarted by startapp's watch) or `doctor` (a `--fix` repair). Empty when it did nothing.

### `memory`, `swap`

Container memory and host swap. Each one can be `null` where the platform does not report
it. `memory.used_bytes` is the memory of the container's processes (the cgroup's anon figure),
not the cgroup's whole charge. `memory.cache_bytes`, when present, is the page cache charged to
the container, which `docker stats` adds on top and which a scan over a large file set fills.

| Field | Type |
|---|---|
| `used_bytes` | int |
| `total_bytes` | int |
| `pct` | number |

### `latency`

The round-trip time to the storage host. The container reads it from the kernel and does
not measure it, so it costs no traffic.

| Field | Type | Meaning |
|---|---|---|
| `ms` | number, null | Smoothed round-trip time. |
| `host` | string, null | Which host it describes. |
| `note` | string, null | Why `ms` is null: nothing is uploading, there is no kernel socket table, or a connection ends locally. |

### `health`

An array, empty when nothing is wrong. Each entry:

| Field | Type | Meaning |
|---|---|---|
| `kind` | string | Machine-readable category, one of the kinds below. |
| `text` | string | Human-readable description. |
| `key` | string | The key that dismisses this warning. The same as `kind`, except for `noupload`: its key is `noupload:` and the epoch second that the wait for an upload began, so a dismissal covers one wait and not the next. |
| `dismissed` | boolean | True when somebody has dismissed it in the web interface, or its kind is hidden there. |
| `hidden` | boolean | True when this kind of warning is switched off on the Settings tab. |
| `critical` | boolean | True for a warning that cannot be dismissed or hidden: a safety freeze, and passes losing the four-hour lock. |

| `kind` | Raised when |
|---|---|
| `frozen` | Backblaze has frozen the backup. |
| `lostlock` | The client loses its four-hour lock on every pass, so no pass completes. Seen with client 10.0.3.1075 under Wine. |
| `scanstop` | The scanner cannot open a directory. That disk's file list ends there, and files after it are not backed up. |
| `stale` | No backup has completed within the limit in the client's settings. |
| `noupload` | Files are waiting and nothing has been uploaded for three hours. Not raised while the backup is paused (quiet hours included), scanning, inheriting a backup state, re-checking files Backblaze already holds, caught up, set to a schedule other than continuous, or held up by a `frozen`, `lostlock`, `renewal` or expired `licence` warning. The three hours start again when any of those ends, and when the container starts. |
| `skipped` | The client has given up on files. |
| `filecheck` | The client's file check found a problem. |
| `licence` | The licence has expired, expires within two weeks, or is in a state other than active. |
| `renewal` | The last licence renewal failed. |

A drive that is set to back up nothing is not in this array. It is in
`client.selection_notices`.

Alert when this array holds an entry with `dismissed` false. A dismissed entry is
still reported here, because a consumer asking what is wrong should be told, and told
that somebody has looked at it and accepted it. What it stops is the Status tab, the
terminal monitor and the `bb64_health_warning` gauge.

Dismissing is done from the web interface and not from this API. The Status tab puts a
Dismiss link on each warning and the Settings tab lists what has been dismissed with a
Reset, over three routes under `/manage/`: `GET /manage/notices` for the list,
`POST /manage/notices/dismiss` with `{"key", "text"}`, and `POST /manage/notices/reset`.
Those are browser-session routes, behind the same `auth_request` and the same
`X-Requested-With: bb64` header as the rest of `/manage/`, and no API key reaches them.
They are recorded here because they change what this API reports, not because a consumer
can call them. A key is a credential handed to a dashboard, and deciding that a warning
has been accepted is a judgement a person makes.

### `first_backup`

Present while a first backup is still working through the set, `null` afterwards. `days` is
how long it has been running, `pct` is how far it has got. The client exposes no
"initial backup finished" flag, so the container infers this.

### `client_measured_kbit`

`null`, or the client's throughput measurement, not this container's: `large_kbit` for files
over a megabyte, `small_kbit` for smaller ones. Small files are much slower, because each one
costs a round trip.

### `uploads_today`

Counts for the client's most recent recorded day, or `null` if it has not reported yet.

| Field | Type | Meaning |
|---|---|---|
| `success` | int | Uploads completed. |
| `failures` | int | Failed **attempts**, not failed files. The name stays for the schema promise. `retried_attempts` is the same number under an accurate name. |
| `retried_attempts` | int | Attempts that a storage vault turned away. The client retries against another vault and the file still goes up, so these name no file and appear in no per-file log. |
| `reasons` | object | The breakdown: `vault_busy`, `vault_full`, `unknown`. |

Do not alert on `failures`. A small number each day is Backblaze load balancing
working as designed. `skipped_files.total` is the figure that means data is not backed up.

### `composition`

What the backup is made of, from the client's completed file statistics, or `null` before a
scan has finished. The categories carry only nonzero counts. `other` is the remainder, so
the parts account for the whole.

| Field | Type | Meaning |
|---|---|---|
| `files` | int | Files selected for backup. |
| `bytes` | int | Their total size. |
| `categories` | object | Counts by kind: `photos`, `documents`, `music`, `video`, `other`. |

### `backing_up_since`

`YYYYMMDD` string: when this backup began. `null` if the client's records carry no date.

### `eta_trend`

Whether the estimated finish moved since yesterday, or `null` when there is no estimate or no
history yet. The container keeps one sample per day, because an estimate compared with
itself an hour ago only measures the jitter of the moving average it came from.

| Field | Type | Meaning |
|---|---|---|
| `direction` | string | `improving`, `worsening`, or `steady` (within two percent or one day, whichever is larger). |
| `delta_seconds` | number | Signed change in the estimated finish time since the previous recorded day. Negative is better. |

### `upload_history`

The client's per-day upload record, oldest first, up to seven days, or `null` before it
has recorded anything. Each entry:

| Field | Type | Meaning |
|---|---|---|
| `day` | string, null | `YYYYMMDD`. Can be `null` if the client's record carried no date that the container recognises. The order still holds. |
| `success` | int | Uploads completed that day. |
| `retried` | int | Attempts turned away and retried. See `uploads_today`. |

### `uploaded`

How much data was sent to Backblaze on each of the last seven days, or `null` before a log has
been read. The container counts it from the client's transmit logs, one line per finished push.
It is not the change in `backup.done_bytes`, which also moves when Backblaze already held a file
or the selection changes.

| Field | Type | Meaning |
|---|---|---|
| `days` | array | Seven entries, oldest first, ending today. |
| `today_bytes`, `yesterday_bytes` | int, null | The last two entries of `days`. |
| `total_bytes` | int, null | The seven days together. |
| `average_bytes` | int, null | Daily average over the whole days before today. Partial days and days with no reading are left out. |
| `average_days` | int | How many days the average covers. |
| `last_at` | int, null | When a push last finished, epoch seconds. |
| `catching_up` | bool | `true` while older logs are still being read. The figures rise until it is `false`. |

Each entry of `days`:

| Field | Type | Meaning |
|---|---|---|
| `day` | string | `YYYYMMDD` in the container's time zone. |
| `bytes` | int, null | Bytes sent. `null` means that the logs have no line for that day. Zero means that the client ran and sent nothing. |
| `partial` | bool | `true` when the logs begin part way through the day, or are still being read. |

### `completion`

Present for the seven days after a first backup finishes, then `null` forever. It occurs
one time only. The container records the moment on disk, so files that you add later cannot
repeat it. A backup that had already finished when the container first saw it stays `null`.

| Field | Type | Meaning |
|---|---|---|
| `done_at` | int | When the backup first caught up, epoch seconds. |
| `days` | int | How long the first backup took. |
| `total_bytes` | int | The size of the set it worked through. |

### `files`

`null` entirely for a key without `read:files`.

`in_flight`: an array of the files that are uploading now.

| Field | Type | Meaning |
|---|---|---|
| `name` | string | File name. |
| `pct` | number | Estimated progress of this transfer. |
| `size_bytes` | int, null | Whole file. |
| `part_bytes` | int, null | Size of one part. |
| `parts` | object, null | `done` and `total` for a multi-part file. |

`recent`: an array of recent completions, oldest first.

| Field | Type | Meaning |
|---|---|---|
| `id` | int | Identifies this row until the container restarts. A multi-part file keeps its `id` as its parts land. |
| `name` | string | File name. |
| `time` | string | Local time of completion. |
| `chunked` | bool | Whether it was multi-part. |
| `parts` | object | For a multi-part file, `done` and `total`. |
| `bytes` / `seconds` / `kbit_per_sec` | int | Transfer figures. |
| `thread` | int | Which thread carried it. |
| `measured` | bool | `false` for a file too small to observe during the transfer: the client named it and continued, so there is no thread, size or rate, and the container infers the completion rather than confirms it. |
| `dedup` | bool | With `measured: false` only. `true` when the client's transmission report shows the datacentre already held the file and nothing was sent. After a restart the client re-checks the small files between its checkpoint and where it had got to, one round trip each. Those rows carry `dedup: true`. |

`chunk_map`: how far the parts of the large file that is currently being split have got,
or `null` if there is none.

| Field | Type | Meaning |
|---|---|---|
| `file` | string | The file being split. |
| `total` | int | Total chunks. |
| `sent` | array of int | Chunk indices seen to complete. |
| `in_flight` | array of int | Chunk indices that a thread is carrying now. |

Chunks that finished before the container started are in neither array. The container
cannot tell them apart from chunks that have not started.

## Cross-origin requests

A consumer that runs in a browser cannot reach the API from another origin unless you
permit it. Set `API_CORS_ORIGINS` on the container to a list separated by commas:

```
API_CORS_ORIGINS=https://dash.example.com,https://other.example
```

If you leave it unset, which is the default, no cross-origin request succeeds. There is
no wildcard. A key is still required either way, but with `*` any page the
browser happens to load could poll the container in the background. The answer describes
what is being backed up.

`API_CORS_ORIGINS` covers only `/api/v1/`. The web login authorises the key management
pages, so allowing another origin to call them would hand key creation to any page you have
open.

A permitted origin can also read a `401`, and the `404` of an API that is switched off, so a
page can tell a revoked key from a network failure while another key is active. With no active
key, including when the last one is revoked or expires, the `404` carries no cross-origin header
and the browser reports a network failure.

## Key expiry

A key never expires unless you give it a lifetime. That is the right default for something
long-running, which should not stop working at a date nobody remembers setting.

Put a date on a key that you hand to someone for a single task. An expired key stops
authenticating and stops appearing as active. It also does not keep the API alive. If it is the only key, the API returns to answering `404`.

## What is recorded

The container writes each successful control action to its log, with the public id of the
key that asked for it. So there is a trace of anything that changed the system. The
container does not log the reads, because a consumer polling every few seconds would bury
everything else.

Secrets never appear in a log. For a failed authentication, the container records the key's
public id where it can parse one, and nothing otherwise.

`bb-apikey list` shows when each key was last used, to the nearest minute. It is
coarse because recording every request would mean rewriting the key store on
each poll.

## Notes for consumers

The service uses HTTP/1.1 and keeps connections alive. A polling consumer should reuse its
connection and not open one per request.

Poll no faster than `poll_interval_seconds`. The container refreshes on its own schedule,
and a faster poll returns the same snapshot.

Handle `null` everywhere. Every optional field above is absent in ordinary
conditions, not only after an error.

Do not parse `state` or `activity.phase` for control flow. Use them for display only. They
are text from the client, and they can gain new values without a schema change.

Give `build` when you report a problem. It identifies exactly what produced a payload.
