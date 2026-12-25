#!/usr/bin/env bash
# Boot the built image and check it comes up.
#
# A successful docker build says nothing about whether the container starts: base
# image updates, apt/keyring changes and startup script edits have all broken first
# boot while building cleanly. This starts the image the way a user would, waits for
# the parts that must work, and fails the build if they do not.
#
# It does NOT sign in to Backblaze or run a backup, because there are no credentials in CI.
# It checks the container's scaffolding: the supervisor comes up, Wine builds a
# prefix and reports Windows 10, the drive mapping reaches into the prefix, and the
# bundled tools are present and runnable.
#
# Checks are deterministic. Wine is noisy on startup, so this asserts
# specific things are true rather than grepping the log for anything error-shaped,
# which would turn normal Wine chatter into red builds.
set -euo pipefail

IMAGE="${1:?usage: smoke-test.sh <image>}"
NAME="bb-smoke-$$"
CONFIG="$(mktemp -d)"
DRIVE="$(mktemp -d)"
RODRIVE="$(mktemp -d)"
TIMEOUT="${SMOKE_TIMEOUT:-420}"

cleanup() {
    echo "--- container log (tail) ---"
    docker logs "$NAME" 2>&1 | tail -60 || true
    docker rm -f "$NAME" "$NAME-login" >/dev/null 2>&1 || true
    sudo rm -rf "$CONFIG" "$DRIVE" "$RODRIVE" 2>/dev/null || rm -rf "$CONFIG" "$DRIVE" "$RODRIVE" 2>/dev/null || true
}
trap cleanup EXIT

fail() { echo "SMOKE FAIL: $*" >&2; exit 1; }

echo "hello from the smoke test" > "$DRIVE/canary.txt"
# mktemp makes the folder private to the user running this, and the container's
# user has to be able to reach the .bzvol folder inside it.
echo "hello from the read-only drive" > "$RODRIVE/canary.txt"
chmod 755 "$RODRIVE"

echo "== starting $IMAGE =="
docker run -d --name "$NAME" \
    -v "$CONFIG:/config" \
    -v "$DRIVE:/drive_d" \
    -v "$RODRIVE:/drive_e:ro" \
    -v "$RODRIVE/.bzvol:/drive_e/.bzvol" \
    -e DISABLE_AUTOUPDATE=true \
    "$IMAGE" >/dev/null

# Wait for the Wine prefix to be built and reporting Windows 10. This is the slowest
# part of first boot and the step most likely to break, so everything else is checked
# only once it succeeds.
echo "== waiting for the Wine prefix (up to ${TIMEOUT}s) =="
deadline=$(( SECONDS + TIMEOUT ))
until docker logs "$NAME" 2>&1 | grep -q "prefix ready and reporting Windows 10"; do
    [ "$(docker inspect -f '{{.State.Running}}' "$NAME" 2>/dev/null)" = "true" ] \
        || fail "container exited during startup"
    [ "$SECONDS" -lt "$deadline" ] || fail "timed out waiting for the Wine prefix"
    sleep 5
done
echo "   prefix ready"

echo "== checking the drive mapping =="
docker exec "$NAME" test -e "/config/wine/dosdevices/d:" \
    || fail "/drive_d was not mapped to a Wine drive letter"
docker exec "$NAME" sh -c 'cat "/config/wine/dosdevices/d:/canary.txt"' | grep -q "hello from the smoke test" \
    || fail "mapped drive is not readable through the Wine prefix"

# E: is a new drive mounted read-only with .bzvol on top, the way the README has
# it. Docker created that folder as root, so this fails unless the container gave
# it to the client's user.
echo "== checking a read-only drive =="
docker exec --user app "$NAME" sh -c 'touch /drive_e/.bzvol/canary && rm /drive_e/.bzvol/canary' \
    || fail "the client's user cannot write to .bzvol on a read-only drive"
docker exec --user app "$NAME" grep -q "hello from the read-only drive" /drive_e/canary.txt \
    || fail "the read-only drive is not readable"
if docker exec "$NAME" sh -c 'echo changed > /drive_e/canary.txt' 2>/dev/null; then
    fail "a file on the read-only drive could be changed"
fi
# Read first and searched afterwards: bb-doctor exits with 1 when it finds any
# problem, which would fail a pipeline here whatever it says about this drive.
report="$(docker exec "$NAME" sh -c 'bb-doctor 2>/dev/null' || true)"
grep -q "E: read-only to this container, apart from the .bzvol folder" <<<"$report" \
    || fail "bb-doctor does not recognise the read-only drive"

echo "== checking the bundled tools =="
docker exec "$NAME" python3 -c "import curses" \
    || fail "python3/curses missing - bb-monitor cannot run"
for tool in bb-monitor bb-health bb-watchdog bb-version bb-doctor bb-report; do
    docker exec "$NAME" test -x "/usr/local/bin/$tool" || fail "$tool missing or not executable"
done
docker exec "$NAME" test -x /etc/services.d/bb-watchdog/run \
    || fail "watchdog service run script missing or not executable"

echo "== checking the program that runs Backblaze's installer =="
# Start-up runs the installer through it, so if it cannot start a program and
# hand back its exit code, nobody can sign in.
code=0
docker exec --user app "$NAME" wine /usr/local/lib/installer-redraw.exe cmd.exe /c "exit 7" || code=$?
[ "$code" -eq 7 ] || fail "installer-redraw.exe did not run a program and return its exit code (got $code, not 7)"

echo "== checking the web interface =="
# Every image serves the Monitor, Status, Tools, API and Settings tabs through the
# base image's nginx. The dashboard service can take a moment after the prefix,
# so this waits for it, then fetches the Settings page and the Wine patches
# endpoint through nginx the way a browser would.
docker exec "$NAME" test -x /etc/services.d/bb-monitor-web/run \
    || fail "web interface service run script missing or not executable"
deadline=$(( SECONDS + 120 ))
until docker exec "$NAME" sh -c 'curl -fsS http://127.0.0.1:5800/monitor/settings 2>/dev/null' | grep -q "Wine patches"; do
    [ "$SECONDS" -lt "$deadline" ] || fail "the Settings tab did not come up through nginx at /monitor/settings"
    sleep 5
done
docker exec "$NAME" sh -c 'curl -fsS http://127.0.0.1:5800/monitor/manage/wine' | grep -q '"wine"' \
    || fail "the Wine patches endpoint did not answer"
# A test of an endpoint that does not exist is refused with a 502 and the reason
# in JSON. Both have to reach the page, and not the holding page in their place.
answer="$(docker exec "$NAME" curl -sS -w ' %{http_code}' -X POST -H 'X-Requested-With: bb64' \
    -d '{"id": "none"}' http://127.0.0.1:5800/monitor/manage/notify/test)"
[[ "$answer" == *'"not delivered"'*' 502' ]] \
    || fail "an error from the Monitor's service did not come through nginx as it was sent: $answer"
echo "   Settings tab served"

# The API's event stream never ends, so nginx must pass it on as it is written.
# It held the whole response back, and a consumer on port 5800 received nothing.
# curl's exit code is 28 here by design: the stream is cut off after five seconds.
echo "== checking the event stream arrives through nginx =="
key="$(docker exec "$NAME" bb-apikey create --label smoke --scope read | awk '/^ *bb64_/ {print $1}')"
[ -n "$key" ] || fail "bb-apikey did not print a key"
stream="$(docker exec "$NAME" curl --noproxy "*" -sN --max-time 5 -H "Authorization: Bearer $key" \
    http://127.0.0.1:5800/api/v1/events || true)"
printf '%s\n' "$stream" | grep -q "bb64 events" \
    || fail "/api/v1/events delivered nothing through nginx within five seconds"

echo "== checking the diagnostic tools run =="
docker exec "$NAME" bb-report --list | grep -q "would collect" \
    || fail "bb-report --list did not describe what it collects"
docker exec "$NAME" sh -c 'bb-doctor >/dev/null 2>&1; [ $? -le 1 ]' \
    || fail "bb-doctor crashed (exit >1)"

echo "== checking the build stamp =="
# test -s catches a missing stamp file, and the grep anchors on "built=",
# which the tools' no-stamp fallback text never contains. Anchoring on "version="
# would match the fallback too and pass on an image whose stamp step vanished.
docker exec "$NAME" test -s /etc/bb-build \
    || fail "/etc/bb-build is missing or empty - the build stamp step was lost"
for tool in bb-monitor bb-health bb-version bb-watchdog bb-doctor bb-report; do
    docker exec "$NAME" "$tool" --version | grep -q "^built=" \
        || fail "$tool --version did not report the build stamp"
done

echo "== checking health reporting =="
status="$(docker exec "$NAME" bb-health)" \
    || fail "bb-health exited non-zero on a freshly started container: ${status:-}"
# Nobody has signed in here, and it says so after the OK.
[[ "$status" == "OK "*"sign-in"* ]] || fail "bb-health should report OK, waiting for the sign-in, on a fresh container, got: $status"

# The watchdog service must start (so it is there when someone enables it) but stay
# dormant unless asked for. The state file proves both: that the service ran at all,
# and which branch it took. Asserting on the container log instead would be testing
# the supervisor's log forwarding rather than the watchdog.
echo "== checking the watchdog started and is dormant by default =="
state="$(docker exec "$NAME" cat /tmp/.bb-watchdog-state 2>/dev/null || true)"
[ -n "$state" ] || fail "watchdog service never ran (no state file) - it would not start when enabled either"
[ "$state" = "disabled" ] || fail "watchdog should be dormant without ENABLE_WATCHDOG, state file says: $state"

# Belt and braces: no watchdog process should exist either. The bracketed character
# stops the pattern matching this command's /proc entry.
if docker exec "$NAME" sh -c 'grep -l "bin/b[b]-watchdog" /proc/[0-9]*/cmdline 2>/dev/null | head -1' | grep -q .; then
    fail "a bb-watchdog process is running despite ENABLE_WATCHDOG not being set"
fi

# Docker's health state must not be failing. It may still read
# "starting" here: the first check only runs after the healthcheck interval, so this
# asserts it is not unhealthy rather than waiting minutes for the first probe.
state="$(docker inspect -f '{{.State.Health.Status}}' "$NAME" 2>/dev/null || echo none)"
[ "$state" != "unhealthy" ] || fail "container reported unhealthy"
echo "   docker health state: $state"

# With the base image's web login on, a page under /monitor/ opened without a
# session has to send the browser to the login page and back afterwards. It
# answered with nginx's bare 401 page while the shell at / redirected. A second
# container, because the login is fixed at start. nginx is up within seconds
# and nothing here waits for Wine.
echo "== checking the monitor sends a signed-out browser to the login =="
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME-login" \
    -e SECURE_CONNECTION=1 -e WEB_AUTHENTICATION=1 \
    -e WEB_AUTHENTICATION_USERNAME=smoke -e WEB_AUTHENTICATION_PASSWORD=smoke-test \
    -e DISABLE_AUTOUPDATE=true \
    "$IMAGE" >/dev/null
answer=""
deadline=$(( SECONDS + 90 ))
until answer="$(docker exec "$NAME-login" curl --noproxy "*" -ksS -o /dev/null -D - https://127.0.0.1:5800/monitor/status 2>/dev/null)" \
        && [ -n "$answer" ]; do
    [ "$SECONDS" -lt "$deadline" ] || fail "the web server did not answer with the login switched on"
    sleep 2
done
answer="$(printf '%s' "$answer" | tr -d '\r')"
printf '%s\n' "$answer" | grep -q '^HTTP/[0-9.]* 302' \
    || fail "/monitor/status without a session should redirect to the login, got: $(printf '%s' "$answer" | head -1)"
printf '%s\n' "$answer" | grep -qi '^location: /login/$' \
    || fail "/monitor/status without a session did not redirect to /login/"
printf '%s\n' "$answer" | grep -qi '^set-cookie: login_success_url=/monitor/status;' \
    || fail "the login would not come back to /monitor/status afterwards"
# The page's own requests are not pages: they keep the plain 401.
code="$(docker exec "$NAME-login" curl --noproxy "*" -ksS -o /dev/null -w "%{http_code}" https://127.0.0.1:5800/monitor/api/status)"
[ "$code" = "401" ] || fail "/monitor/api/status without a session should answer 401, got $code"
docker rm -f "$NAME-login" >/dev/null 2>&1 || true

echo "SMOKE PASS: $IMAGE"
