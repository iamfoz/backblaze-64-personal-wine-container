#!/bin/sh
# A parse gate over both rootfs trees.
#
# Nothing in this repo is compiled, so a syntax error in bb-monitor-web builds
# cleanly, publishes, and only shows up when a person opens the page and the
# service will not start. The same goes for a stray `[[ ]]` in a shell script
# that dash refuses, and for the inline page scripts, which have to stay ES5-ish
# and are never parsed by anything until a browser tries.
#
# So: py_compile every Python file, `sh -n` every POSIX shell file, and
# `node --check` every <script> block lifted out of the web page. All of it
# passes today, and this keeps it passing.
#
# Run:  sh tests/test-parse.sh
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
# Without this the paths below would start at /, so stop here if it is not made.
TMP="$(mktemp -d)" && [ -d "$TMP" ] || { echo "cannot make a temporary folder" >&2; exit 1; }
trap 'rm -rf "$TMP"' EXIT
FAILED=0
CHECKED=0

ok() {
    CHECKED=$((CHECKED + 1))
    printf 'PASS %s\n' "$1"
}

bad() {
    CHECKED=$((CHECKED + 1))
    FAILED=$((FAILED + 1))
    printf 'FAIL %s\n' "$1"
}

# ---- Python -------------------------------------------------------------------
# py_compile rather than a bare compile() so the error text is the one the
# container's start-up would print. The output goes to the temporary
# directory rather than the default __pycache__: `python3 -m py_compile` writes
# the .pyc whatever PYTHONDONTWRITEBYTECODE says, and these files ship in the
# image, so a stray .pyc beside them is noise in the build context.
check_py() {
    # The error is printed without a traceback through
    # py_compile: what matters here is the file, the line and the message.
    if out="$(python3 -c 'import py_compile, sys
try:
    py_compile.compile(sys.argv[1], cfile=sys.argv[2], doraise=True)
except py_compile.PyCompileError as exc:
    sys.exit(str(exc).rstrip())' "$1" "$TMP/check.pyc" 2>&1)"; then
        ok "python  $(printf '%s' "$1" | sed "s#^$ROOT/##")"
    else
        bad "python  $(printf '%s' "$1" | sed "s#^$ROOT/##")"
        printf '%s\n' "$out" | sed 's/^/       /'
    fi
}

for f in "$ROOT"/rootfs/usr/local/lib/bb-monitor/*.py; do
    [ -f "$f" ] && check_py "$f"
done

# The command-line tools have no .py suffix, so they are found by shebang.
for f in "$ROOT"/rootfs/usr/local/bin/*; do
    [ -f "$f" ] || continue
    case "$(sed -n 1p "$f")" in
        '#!'*python*) check_py "$f" ;;
    esac
done

# ---- POSIX shell ---------------------------------------------------------------
# The image's /bin/sh is dash, so this is `sh -n` and not `bash -n`: bash accepts
# arrays and [[ ]] that dash refuses at run time, in a service that is meant to
# be starting the container.
check_sh() {
    if out="$(sh -n "$1" 2>&1)"; then
        ok "sh      $(printf '%s' "$1" | sed "s#^$ROOT/##")"
    else
        bad "sh      $(printf '%s' "$1" | sed "s#^$ROOT/##")"
        printf '%s\n' "$out" | sed 's/^/       /'
    fi
}

# __pycache__ is pruned rather than filtered: a stale .pyc left by an earlier run
# of another suite is a binary file with no readable first "line".
# Unquoted to split the list. No path in the tree has a space.
for f in $(find "$ROOT/rootfs" \
                -name __pycache__ -prune -o -type f -print | sort); do
    case "$(sed -n 1p "$f")" in
        '#!/bin/sh'|'#!/usr/bin/env sh')
            check_sh "$f"
            continue
            ;;
        '#!/bin/bash'|'#!/usr/bin/env bash')
            # startapp.sh is the only intended bash script. Check it with bash
            # when there is one, and report a skip with a message.
            if command -v bash >/dev/null 2>&1; then
                if out="$(bash -n "$f" 2>&1)"; then
                    ok "bash    $(printf '%s' "$f" | sed "s#^$ROOT/##")"
                else
                    bad "bash    $(printf '%s' "$f" | sed "s#^$ROOT/##")"
                    printf '%s\n' "$out" | sed 's/^/       /'
                fi
            else
                printf 'SKIP bash    %s (no bash on this machine)\n' \
                    "$(printf '%s' "$f" | sed "s#^$ROOT/##")"
            fi
            continue
            ;;
    esac
    # The bb-doctor drop-ins are sourced fragments with no shebang.
    # Dockerfile.beta runs sh -n over these at build time. This is the
    # same check, before a build is spent finding out.
    case "$f" in
        */usr/local/lib/*.sh) check_sh "$f" ;;
    esac
done

# ---- the suites themselves ----------------------------------------------------------
# Each shell suite works in a folder from mktemp. When that failed, the suites
# carried on with paths that started at /, and wrote over programs in /bin. Only
# the lines up to the mktemp are run here, with a mktemp that fails.
mkdir -p "$TMP/bin"
printf '#!/bin/sh\nexit 1\n' > "$TMP/bin/mktemp"
chmod +x "$TMP/bin/mktemp"
for f in "$HERE"/test-*.sh; do
    { awk '{print} /^[A-Z]+="\$\(mktemp/{exit}' "$f"; echo 'echo carried-on'; } > "$TMP/start.sh"
    rel="tests/$(basename "$f")"
    if ! grep -q '="$(mktemp' "$TMP/start.sh"; then
        bad "suite   $rel: no mktemp line was found to check"
    elif PATH="$TMP/bin:$PATH" bash "$TMP/start.sh" 2>/dev/null | grep -q carried-on; then
        bad "suite   $rel carries on without its temporary folder"
    else
        ok "suite   $rel stops without its temporary folder"
    fi
done

# ---- the inline page scripts ------------------------------------------------------
# The pages are built as Python strings, so a broken script block is a valid
# Python file that serves a page which does nothing. The blocks must also stay
# ES5-ish (no arrow functions, no let/const) for older browsers. node does not
# check that, but it does report a parse error.
JSDIR="$TMP/js"
mkdir -p "$JSDIR"
# The blocks are lifted from the page strings as Python evaluates them, not
# from the source text. The difference is every backslash escape: a \' that
# reads as an escaped quote in the source is a bare quote in the served page,
# and one of those took the whole Status tab down on 2026-09-21 while this
# test, reading the source, passed.
BLOCKS="$(python3 - "$ROOT/rootfs/usr/local/bin/bb-monitor-web" "$JSDIR" <<'PY'
import ast, re, sys
src = open(sys.argv[1], encoding="utf-8").read()
tree = ast.parse(src)
# The pages are assembled from literals and shared pieces (THEME_CSS, PAGE_CSS)
# by concatenation, so each module-level string assignment is evaluated in
# turn with the ones before it in scope. Anything that is not a string
# expression over those is skipped. The pages are such expressions.
env, n = {}, 0
for node in tree.body:
    if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
        continue
    name = node.targets[0].id
    try:
        val = eval(compile(ast.Expression(node.value), "<page>", "eval"), {"__builtins__": {}}, dict(env))
    except Exception:
        continue
    if not isinstance(val, str):
        continue
    env[name] = val
    if not name.endswith("_HTML"):
        continue
    for m in re.finditer(r"<script>(.*?)</script>", val, re.S):
        n += 1
        line = node.lineno + val.count("\n", 0, m.start())
        with open("%s/block%02d_%s_line%d.js" % (sys.argv[2], n, name, line), "w", encoding="utf-8") as fh:
            fh.write(m.group(1))
print(n)
PY
)"
if [ "$BLOCKS" = "0" ]; then
    bad "no <script> blocks were extracted from bb-monitor-web, which cannot be right"
elif command -v node >/dev/null 2>&1; then
    for f in "$JSDIR"/*.js; do
        if out="$(node --check "$f" 2>&1)"; then
            ok "node    $(basename "$f")"
        else
            bad "node    $(basename "$f")"
            printf '%s\n' "$out" | sed 's/^/       /'
        fi
    done
else
    printf 'SKIP node    %s script blocks from bb-monitor-web (node is not installed)\n' "$BLOCKS"
fi

printf '\n%d checked, %d failures\n' "$CHECKED" "$FAILED"
[ "$FAILED" -eq 0 ] || exit 1
exit 0
