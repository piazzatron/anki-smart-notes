#!/bin/bash
set -e

# Copyright (C) 2024 Michael Piazza
#
# This file is part of Smart Notes.
#
# Smart Notes is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Smart Notes is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Smart Notes.  If not, see <https://www.gnu.org/licenses/>.



build () {
  echo "Building..."
  rm -rf dist
  mkdir -p dist/vendor

  cp *.py dist/
  cp manifest.json dist/
  cp config.json dist/
  cp -r src dist/
  # The add-on downloads its web UI (src/web_loader.py); a development build of
  # it may be sitting here.
  rm -rf dist/src/web/static
  cp LICENSE dist/
  cp changelog.md dist/
  # Anki preserves this directory across add-on upgrades, so the package should
  # include the directory scaffold. Copy only committed scaffold files here:
  # local SQLite DBs and migration backups in user_files/ are runtime data.
  mkdir -p dist/user_files
  cp user_files/README.txt dist/user_files/
  echo "environment = \"PROD\"" > dist/src/env.py
  # Development-only commands that drive Anki's native UI (see local_server.py).
  rm dist/src/dev_commands.py

  # Nuke any pycache
  rm -rf dist/__pycache__

  # Copy deps, synced from requirements.txt first so new ones are there to copy
  ../scripts/install-deps plugin
  vendored=(
    "aiohttp"
    "aiohappyeyeballs"
    "aiosignal"
    "async_timeout"
    "frozenlist"
    "attr"
    "attrs"
    "multidict"
    "propcache"
    "typing_extensions.py"
    "yarl"
    "idna"
    "sentry_sdk"
    "certifi"
    "urllib3"
    "dotenv"
    "yoyo"
    "sqlparse"
    "tabulate"
    "importlib_metadata"
    "zipp"
  )

  # copy them in a loop
  for dep in "${vendored[@]}"; do
    cp -r ".venv/lib/python3.13/site-packages/$dep" dist/vendor/
  done
  # Ship only the pure-Python code paths, which these packages fall back to when their
  # compiled extension doesn't load. An extension built here loads only on this
  # machine's OS, CPU and Python, so it would change behavior for just those users.
  find dist/vendor \( -name '*.so' -o -name '*.pyd' \) -delete

  # Voices
  cp -r eleven_voices.json dist/
  cp -r google_voices.json dist/
  cp -r azure_voices.json dist/
  cp -r voicevox_voices.json dist/

  # Remove Python bytecode produced by local runs before packaging the release.
  find dist -type d -name __pycache__ -prune -exec rm -rf {} +
  find dist -type f -name '*.pyc' -delete

  # Zip it
  cd dist
  zip -9 -r smart-notes.ankiaddon .
  cd ..
}

clean-links () {
  echo "Cleaning links..."
  rm -rf dist
  rm -rf ~/Library/Application\ Support/Anki2/addons21/smart-notes
  rm -rf ~/development/anki-storage/addons21/smart-notes
  rm -rf ~/development/win_shared/smart-notes
}

clean () {
  clean-links
  rm -rf meta.json
}

link-dev () {
  # The live-linked dev source loads its deps from .venv (see __init__.py)
  ../scripts/install-deps plugin
  mkdir -p ~/development/anki-storage/addons21
  # Link for Mac Local Dev
  ln -s "$(pwd)" ~/Library/Application\ Support/Anki2/addons21/smart-notes
  ln -s "$(pwd)" ~/development/anki-storage/addons21/smart-notes
}

win-dist () {
  clean
  build
  rm -rf ~/development/win_shared/smart-notes
  mkdir -p ~/development/win_shared/smart-notes
  # Link for Windows dev thru shared folder
  cp -r "$(pwd)/dist/"* ~/development/win_shared/smart-notes
}

# Symlink the built dist/ into both the main Anki profile and the sandbox
# profile addon folders, so either profile can run the zipped prod build.
link-dist () {
  mkdir -p ~/development/anki-storage/addons21
  ln -s "$(pwd)/dist" ~/Library/Application\ Support/Anki2/addons21/smart-notes
  ln -s "$(pwd)/dist" ~/development/anki-storage/addons21/smart-notes
}

find-anki-main-pids () {
  # Launcher-based installs run Anki through Python's `aqt.run()`; Anki 26.09+
  # runs the app bundle's own binary.
  pgrep -f "sys.argv\\[0\\] = 'Anki'; aqt.run\\(\\)|Anki\\.app/Contents/MacOS/Anki( |$)" || true
}

stop-running-anki () {
  local ANKI_PIDS
  ANKI_PIDS=$(find-anki-main-pids)
  if [ -z "$ANKI_PIDS" ]; then
    return
  fi

  echo "Stopping existing Anki instance..."
  kill $ANKI_PIDS 2>/dev/null || true

  for _ in {1..20}; do
    sleep 0.5
    ANKI_PIDS=$(find-anki-main-pids)
    if [ -z "$ANKI_PIDS" ]; then
      return
    fi
  done

  echo "Existing Anki did not exit after SIGTERM; killing it..."
  kill -9 $ANKI_PIDS 2>/dev/null || true
}

launch-anki-with-logs () {
  # The add-on writes its log to Anki's add-on logs folder in the base Anki runs
  # with: `-b <base>` when given, else the default one.
  local ANKI_BASE=~/Library/Application\ Support/Anki2
  [ "${1:-}" = "-b" ] && ANKI_BASE="$2"
  local SMART_NOTES_LOG="$ANKI_BASE/logs/addons/smart-notes/smart-notes.log"
  local ANKI_STDOUT_LOG="$(pwd)/anki-stdout.log"
  local ANKI_STDERR_LOG="$(pwd)/anki-stderr.log"
  local TAIL_PID=""

  # `open` does not stream app stdout/stderr to this terminal directly. Route
  # those streams into ignored log files, then tail them alongside the Smart
  # Notes app log so local startup failures still show up in `cli/sn up anki --main` output.
  mkdir -p "$(dirname "$SMART_NOTES_LOG")"
  rm -f "$SMART_NOTES_LOG" "$ANKI_STDOUT_LOG" "$ANKI_STDERR_LOG"
  touch "$SMART_NOTES_LOG" "$ANKI_STDOUT_LOG" "$ANKI_STDERR_LOG"

  echo "Tailing Anki stdout at $ANKI_STDOUT_LOG"
  echo "Tailing Anki stderr at $ANKI_STDERR_LOG"
  echo "Tailing Smart Notes log at $SMART_NOTES_LOG"
  tail -n +1 -F "$ANKI_STDOUT_LOG" "$ANKI_STDERR_LOG" "$SMART_NOTES_LOG" &
  TAIL_PID=$!

  # Launch through LaunchServices instead of executing the Python launcher
  # binary directly. Computer Use and macOS window management attach more
  # reliably when Anki is registered as the Anki.app bundle, while `-W` still
  # lets this script block until the app exits.
  open -W -n -a /Applications/Anki.app \
    --stdout "$ANKI_STDOUT_LOG" \
    --stderr "$ANKI_STDERR_LOG" \
    --args "$@" &
  local ANKI_OPEN_PID=$!

  # Ctrl+C tells Anki to quit and stops the tailer without waiting for Anki, so the
  # prompt comes back at once; the next launch's stop-running-anki waits out a slow quit.
  trap "kill \$(find-anki-main-pids) $TAIL_PID 2>/dev/null; exit" INT TERM

  wait "$ANKI_OPEN_PID"
  local EXIT_CODE=$?

  kill "$TAIL_PID" 2>/dev/null || true
  wait "$TAIL_PID" 2>/dev/null || true
  trap - INT TERM

  return "$EXIT_CODE"
}

# Helper: launch the user's main Anki install against the default profile dir.
# The installed add-on (1531888719) is disabled for the run: loaded beside the copy
# under test, its Sentry reports that copy's errors as production events, since both
# log to the "smart_notes" logger and its filter accepts any "smart-notes" path.
# It stays disabled after the run, and the main profile keeps its link to the dev copy,
# so Ctrl+C doesn't wait on cleanup: re-enable it in Anki's add-on manager (and remove
# the smart-notes link) to go back to the released add-on.
launch-anki-main () {
   local MAIN_ADDONS=~/Library/Application\ Support/Anki2/addons21
   local INSTALLED_META="$MAIN_ADDONS/1531888719/meta.json"
   stop-running-anki

   if [ -f "$INSTALLED_META" ] && jq -e '.disabled != true' "$INSTALLED_META" > /dev/null; then
     jq '.disabled = true' "$INSTALLED_META" > /tmp/meta_tmp.json && cat /tmp/meta_tmp.json > "$INSTALLED_META"
     echo "Disabled the installed Smart Notes (1531888719); re-enable it in Anki's add-on manager"
   fi

   # Main and sandbox launches intentionally share the same LaunchServices/log
   # plumbing so manual testing and Computer Use testing see the same behavior.
   launch-anki-with-logs
}

# Helper: launch Anki against the isolated sandbox profile at
# ~/development/anki-storage, injecting the auth token named by $1 from
# .env.local into meta.json once Anki creates it.
launch-anki-sandbox () {
  local TOKEN_VAR="${1:-LOCAL_AUTH_TOKEN}"
  local META_JSON=~/development/anki-storage/addons21/smart-notes/meta.json
  local ENV_LOCAL="$(cd "$(dirname "$0")/.." && pwd)/.env.local"

  stop-running-anki

  # Start Anki in the background so we can inject the sandbox auth token into
  # meta.json as soon as Anki creates it, then wait on the shared launcher below.
  launch-anki-with-logs -b ~/development/anki-storage &
  local ANKI_LAUNCH_PID=$!

  # Ensure Anki is killed on Ctrl+C
  trap "kill \$(find-anki-main-pids) 2>/dev/null; exit" INT TERM

  # Wait for meta.json to appear (Anki creates it on load)
  echo "Waiting for Anki to create meta.json..."
  while [ ! -f "$META_JSON" ]; do
    sleep 1
  done

  # Inject auth token
  if [ -f "$ENV_LOCAL" ]; then
    local AUTH_TOKEN=$(grep "^${TOKEN_VAR}=" "$ENV_LOCAL" | cut -d= -f2-)
    if [ -n "$AUTH_TOKEN" ]; then
      jq --arg token "$AUTH_TOKEN" '.config.auth_token = $token' "$META_JSON" > /tmp/meta_tmp.json && \
        cat /tmp/meta_tmp.json > "$META_JSON"
      echo "Auth token injected into meta.json ($TOKEN_VAR)"
    else
      echo "Warning: $TOKEN_VAR not found in .env.local — skipping auth injection"
    fi
  fi

  # Block until Anki exits — Ctrl+C propagates naturally
  wait "$ANKI_LAUNCH_PID"
}

# Smart Fields live in the add-on's own SQLite DB, not the collection, so a copy of
# the add-on run on the main profile would see none of the user's. Main-profile
# launches refresh the Smart Fields and their defaults from the installed add-on's DB
# (1531888719) every time, so Smart Field changes made during the session don't carry
# over. Everything else in the dev DB stays: the installed add-on doesn't have the
# tutor's tables, so replacing the whole DB reset its quick actions and settings on
# every launch. The first launch, with no dev DB yet, takes the whole snapshot.
SMART_FIELD_TABLES="smart_fields text_smart_field_settings tts_smart_field_settings image_smart_field_settings default_text_generation_settings default_tts_generation_settings default_image_generation_settings"

copy-installed-db () {
  local INSTALLED_DB_PATH=~/Library/Application\ Support/Anki2/addons21/1531888719/user_files/smart_notes.sqlite3
  local TARGET_DB="$1/user_files/smart_notes.sqlite3"
  if [ ! -f "$INSTALLED_DB_PATH" ]; then
    echo "Warning: no installed Smart Notes DB at $INSTALLED_DB_PATH, so no Smart Fields"
    return 0
  fi

  mkdir -p "$1/user_files"
  if [ ! -f "$TARGET_DB" ]; then
    # .backup takes a consistent snapshot even while Anki is running.
    sqlite3 "$INSTALLED_DB_PATH" ".backup '$TARGET_DB'"
  else
    # Only the columns both have, in case the dev add-on's migrations added some.
    local sql="ATTACH '$INSTALLED_DB_PATH' AS installed; BEGIN;"
    local table columns
    for table in $SMART_FIELD_TABLES; do
      columns=$(sqlite3 "$TARGET_DB" "ATTACH '$INSTALLED_DB_PATH' AS installed; SELECT group_concat(name) FROM pragma_table_info('$table') WHERE name IN (SELECT name FROM pragma_table_info('$table', 'installed'));")
      sql+="DELETE FROM main.$table; INSERT INTO main.$table ($columns) SELECT $columns FROM installed.$table;"
    done
    sqlite3 "$TARGET_DB" "$sql COMMIT;"
  fi
  echo "Smart Fields: $(sqlite3 "$TARGET_DB" 'select count(*) from smart_fields'), copied from your installed Smart Notes"
}

# Main profile, live-linked dev source, local backend. The webview loads the
# Vite dev server in dev builds — start it with `cli/sn up web`.
anki-local () {
  clean-links
  link-dev
  copy-installed-db "$(pwd)"
  launch-anki-main
}

# Main profile, built prod zip, prod backend.
# Seeds dist/meta.json's config from the user's installed prod addon (1531888719)
# so auth carries over and we don't have to sign in every run. Only the config:
# the installed name and disabled flag would make this copy indistinguishable from
# the prod one in Anki's add-on list, and disabled whenever the prod one is.
anki-prod () {
  clean
  build
  rm -rf dist/meta.json
  local INSTALLED_META=~/Library/Application\ Support/Anki2/addons21/1531888719/meta.json
  if [ -f "$INSTALLED_META" ]; then
    jq '{config}' "$INSTALLED_META" > dist/meta.json
    echo "Seeded dist/meta.json config from installed prod addon"
  else
    echo "Warning: $INSTALLED_META not found — skipping meta.json seed"
  fi
  link-dist
  copy-installed-db "$(pwd)/dist"
  launch-anki-main
}

# Sandbox profile, live-linked dev source, local backend.
# Injects LOCAL_AUTH_TOKEN from .env.local.
sandbox-local () {
  clean-links
  link-dev
  launch-anki-sandbox LOCAL_AUTH_TOKEN
}

# Sandbox profile, built prod zip, prod backend.
# Injects PROD_AUTH_TOKEN from .env.local so the sandbox profile's auth
# doesn't get clobbered by a local token when flipping between backends.
sandbox-prod () {
  clean
  build
  rm -rf dist/meta.json
  link-dist
  launch-anki-sandbox PROD_AUTH_TOKEN
}

sentry-release () {
  # Write some jq
  version=$(jq '.human_version' manifest.json)
  echo $version
  # sentry-cli releases --org michael-piazza new --finalize ${version}
}

format () {
  echo "Formatting code..."
  python3 -m ruff format .
}

lint () {
  echo "Linting code..."
  python3 -m ruff check .
}

typecheck () {
  echo "Type checking..."
  python3 -m pyright .
}

check () {
  echo "Running all checks..."
  python3 -m ruff format . --check && python3 -m ruff check . && python3 -m pyright .
}

fix () {
  echo "Fixing code issues..."
  python3 -m ruff format . && python3 -m ruff check . --fix
}

version () {
  if [ -z "$1" ]; then
    echo "Usage: $0 <version>"
    exit 1
  fi

  VERSION=$1

  jq --arg version "$VERSION" '.human_version = $version' manifest.json > manifest.tmp && mv manifest.tmp manifest.json

  # Commit the changes
  git add manifest.json
  git add changelog.md
  git commit -m "v$VERSION"
}


if [ "$1" == "build" ]; then
  # build replaces dist/ itself; clean would also unlink dev profiles and drop meta.json
  build
elif [ "$1" == "clean" ]; then
  clean
elif [ "$1" == "win" ]; then
  win-dist
elif [ "$1" == "anki-local" ]; then
  anki-local
elif [ "$1" == "anki-prod" ]; then
  anki-prod
elif [ "$1" == "sandbox-local" ]; then
  sandbox-local
elif [ "$1" == "sandbox-prod" ]; then
  sandbox-prod
elif [ "$1" == "sentry-release" ]; then
  sentry-release
elif [ "$1" == "version" ]; then
  version $2
elif [ "$1" == "format" ]; then
  format
elif [ "$1" == "lint" ]; then
  lint
elif [ "$1" == "typecheck" ]; then
  typecheck
elif [ "$1" == "check" ]; then
  check
elif [ "$1" == "fix" ]; then
  fix
else
  echo "Invalid argument: $1"
  echo "Available commands: build, clean, win, anki-local, anki-prod, sandbox-local, sandbox-prod, sentry-release, version, format, lint, typecheck, check, fix"
  exit 1
fi

# Check if the last command succeeded
if [ $? -eq 0 ]; then
  echo "Done"
fi
