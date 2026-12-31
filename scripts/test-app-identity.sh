#!/bin/sh
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
. "$root/scripts/macos-signing.sh"
export HEX_TEAM_ID=TESTTEAM00
temporary=$(mktemp -d "${TMPDIR:-/tmp}/hex-app-identity.XXXXXX")
trap 'rm -rf "$temporary"' EXIT HUP INT TERM
bundle="$temporary/Hex.app"
mkdir -p "$bundle/Contents"
plist="$bundle/Contents/Info.plist"
cp "$root/app/Info.plist" "$plist"

[ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$plist")" = anomaly.hex ]
[ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleExecutable' "$plist")" = hex ]
[ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleDisplayName' "$plist")" = Hex ]
[ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleName' "$plist")" = Hex ]

expect_rejection() {
  if output=$(sh "$root/scripts/validate-app.sh" "$bundle" Hex.app 2.1.0 20100 2>&1); then
    echo "Unexpectedly accepted an incompatible app." >&2
    exit 1
  fi
  printf '%s\n' "$output" | grep -Fq "$1"
}

/usr/libexec/PlistBuddy -c 'Set :CFBundleIdentifier com.kitlangton.Hex' "$plist"
expect_rejection 'wrong bundle identifier'
/usr/libexec/PlistBuddy -c 'Set :CFBundleIdentifier com.kitlangton.hex.agent' "$plist"
expect_rejection 'wrong bundle identifier'
/usr/libexec/PlistBuddy -c 'Set :CFBundleIdentifier ly.anoma.Hex' "$plist"
expect_rejection 'wrong bundle identifier'
/usr/libexec/PlistBuddy -c 'Set :CFBundleIdentifier com.kitlangton.hex2' "$plist"
expect_rejection 'wrong bundle identifier'
/usr/libexec/PlistBuddy -c 'Set :CFBundleIdentifier anomaly.hex' "$plist"
/usr/libexec/PlistBuddy -c 'Set :CFBundleExecutable hex-watch' "$plist"
expect_rejection 'wrong executable name'
/usr/libexec/PlistBuddy -c 'Set :CFBundleExecutable hex' "$plist"
/usr/libexec/PlistBuddy -c 'Set :CFBundleShortVersionString 2.1.0' "$plist"
/usr/libexec/PlistBuddy -c 'Set :CFBundleVersion 20100' "$plist"
mkdir -p "$bundle/Contents/MacOS"
printf '#!/bin/sh\n' >"$bundle/Contents/MacOS/hex"
chmod +x "$bundle/Contents/MacOS/hex"
expect_rejection 'scrawl-helper is missing'

for script in build-app.sh build-service-app.sh release-app.sh; do
  if output=$(env -u HEX_TEAM_ID sh "$root/scripts/$script" 2>&1); then
    echo "Unexpectedly allowed $script without an explicit signing team." >&2
    exit 1
  fi
  printf '%s\n' "$output" | grep -Fq 'Set HEX_TEAM_ID to the Apple Developer signing team'
done

for script in build-app.sh build-service-app.sh; do
  for identity in 'Developer ID Application: Fixture (WRONGTEAM0)' 'Apple Development: Fixture (TESTTEAM00)'; do
    if output=$(HEX_CODESIGN_IDENTITY="$identity" sh "$root/scripts/$script" 2>&1); then
      echo "Unexpectedly allowed an incompatible signing identity in $script." >&2
      exit 1
    fi
    printf '%s\n' "$output" | grep -Fq 'Signing identity is not a Developer ID Application identity for team TESTTEAM00'
  done
done

# Local signing: an explicitly configured local identity is accepted only
# with HEX_LOCAL_BUILD=1, and the strict Developer ID helper still refuses
# it there. Fixture names only; nothing here signs a real app.
local_identity='Fixture Local Signing'
output=$(HEX_LOCAL_BUILD=1 HEX_LOCAL_CODESIGN_IDENTITY="$local_identity" hex_local_codesign_identity)
[ "$output" = "$local_identity" ]
for local_build in unset 0 2; do
  if [ "$local_build" = unset ]; then
    if output=$(HEX_LOCAL_CODESIGN_IDENTITY="$local_identity" hex_local_codesign_identity 2>&1); then
      echo "Unexpectedly accepted a local identity without HEX_LOCAL_BUILD=1." >&2
      exit 1
    fi
  elif output=$(HEX_LOCAL_BUILD="$local_build" HEX_LOCAL_CODESIGN_IDENTITY="$local_identity" hex_local_codesign_identity 2>&1); then
    echo "Unexpectedly accepted a local identity with HEX_LOCAL_BUILD=$local_build." >&2
    exit 1
  fi
done
if output=$(HEX_LOCAL_BUILD=1 HEX_CODESIGN_IDENTITY="$local_identity" hex_codesign_identity "$HEX_TEAM_ID" 2>&1); then
  echo "Unexpectedly allowed a local identity as a Developer ID identity." >&2
  exit 1
fi
printf '%s\n' "$output" | grep -Fq 'Signing identity is not a Developer ID Application identity for team TESTTEAM00'

# build-app.sh alone never lets the local name stand in for a team: without
# HEX_LOCAL_BUILD=1 the strict path still demands HEX_TEAM_ID before cargo.
if output=$(env -u HEX_TEAM_ID HEX_LOCAL_CODESIGN_IDENTITY="$local_identity" sh "$root/scripts/build-app.sh" 2>&1); then
  echo "Unexpectedly allowed build-app.sh with only a local identity configured." >&2
  exit 1
fi
printf '%s\n' "$output" | grep -Fq 'Set HEX_TEAM_ID to the Apple Developer signing team'

# With HEX_LOCAL_BUILD=1 the local identity carries build-app.sh past the
# signing-team gate to its cargo build (a stub cargo stops it there, so
# nothing is compiled or signed).
mkdir -p "$temporary/bin"
cat >"$temporary/bin/cargo" <<'FIXTURE_EOF'
#!/bin/sh
echo "fixture cargo reached" >&2
exit 42
FIXTURE_EOF
chmod +x "$temporary/bin/cargo"
if output=$(HEX_VERSION=2.1.0 HEX_LOCAL_BUILD=1 HEX_LOCAL_CODESIGN_IDENTITY="$local_identity" PATH="$temporary/bin:$PATH" sh "$root/scripts/build-app.sh" 2>&1); then
  echo "Unexpectedly completed build-app.sh past the fixture cargo." >&2
  exit 1
fi
printf '%s\n' "$output" | grep -Fq 'fixture cargo reached'

# The microphone driver signs with the same choice, proved with a stub
# codesign that only records its arguments: the local identity with no
# timestamp or hardened runtime locally, the Developer ID flags otherwise.
mkdir -p "$temporary/stub-bin"
cat >"$temporary/stub-bin/codesign" <<'FIXTURE_EOF'
#!/bin/sh
printf '%s\n' "$*" >>"$HEX_FIXTURE_CODESIGN_LOG"
FIXTURE_EOF
chmod +x "$temporary/stub-bin/codesign"
codesign_log="$temporary/codesign.log"
: >"$codesign_log"
env HEX_LOCAL_BUILD=1 HEX_LOCAL_CODESIGN_IDENTITY="$local_identity" HEX_FIXTURE_CODESIGN_LOG="$codesign_log" PATH="$temporary/stub-bin:$PATH" \
  bash "$root/scripts/build-hex-microphone-driver.sh" "$temporary/driver-out" >/dev/null 2>&1
grep -Fq "$local_identity" "$codesign_log"
if grep -Fq -- '--timestamp' "$codesign_log" || grep -Fq -- '--options runtime' "$codesign_log"; then
  echo "Local driver signing asked for a timestamp or hardened runtime." >&2
  exit 1
fi
: >"$codesign_log"
env -u HEX_LOCAL_BUILD HEX_LOCAL_CODESIGN_IDENTITY="$local_identity" HEX_CODESIGN_IDENTITY='Developer ID Application: Fixture (TESTTEAM00)' HEX_FIXTURE_CODESIGN_LOG="$codesign_log" PATH="$temporary/stub-bin:$PATH" \
  bash "$root/scripts/build-hex-microphone-driver.sh" "$temporary/driver-out-2" >/dev/null 2>&1
grep -Fq 'Developer ID Application: Fixture (TESTTEAM00)' "$codesign_log"
grep -Fq -- '--timestamp' "$codesign_log"
grep -Fq -- '--options runtime' "$codesign_log"

if output=$(env -u HEX_NOTARY_PROFILE sh "$root/scripts/prepare-service-app.sh" 2>&1); then
  echo "Unexpectedly allowed helper notarization without an explicit profile." >&2
  exit 1
fi
printf '%s\n' "$output" | grep -Fq 'Set HEX_NOTARY_PROFILE to the matching notarization profile'

echo "Rust app identity guards passed."
