#!/usr/bin/env bash
# Prints the build matrix of the platforms given, comma-separated
# ("macosarm64,linux64"), as .github/workflows/build.yml takes it:
# [{"platform": "macosarm64", "runner": "xcode-27"}, ...], from platforms.json.
# Fails on a platform that platforms.json or scripts/platforms does not have.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

matrix="$(jq -c --arg list "${1:-}" '
  . as $all
  | ($all | keys | join(", ")) as $known
  | [$list | split(",")[] | gsub("^\\s+|\\s+$"; "") | select(. != "")] as $wanted
  | if ($wanted | length) == 0 then error("No platform given; known: \($known).") else . end
  | reduce $wanted[] as $name ([]; if index([$name]) then . else . + [$name] end)
  | map(if $all[.] then {platform: ., runner: $all[.].runner}
        else error("Unknown platform \(.); known: \($known).") end)
' "$root/platforms.json")"

for platform in $(echo "$matrix" | jq -r '.[].platform'); do
  if [[ ! -f "$root/scripts/platforms/$platform.sh" ]]; then
    echo "platforms.json has $platform, scripts/platforms/$platform.sh is missing." >&2
    exit 1
  fi
done

echo "$matrix"
