#!/usr/bin/env bash
set -euo pipefail

repo=beila/my-collection
site=https://beila.github.io/my-collection/school-term-dates
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
quiet=0
dispatched=false

matches_public_file() {
  local code
  code=$(curl -q --silent --show-error --proto '=https' --connect-timeout 8 \
    --max-time 20 --max-filesize 2097152 --retry 2 --retry-delay 2 \
    -H 'Cache-Control: no-cache' -o "$scratch/public" -w '%{http_code}' "$1") || exit 1
  case "$code" in
    200) cmp -s "$scratch/expected" "$scratch/public" ;;
    404) return 1 ;;
    *) echo "Cannot verify $1 (HTTP $code)." >&2; exit 1 ;;
  esac
}

for ((probe=1; probe<=48; probe++)); do
  git fetch --quiet --no-tags --depth=1 origin refs/heads/main
  head=$(git rev-parse FETCH_HEAD)
  stale=0
  needs_deployment=0
  for feed in lsa bgs lsa-no-school bgs-no-school; do
    git show "$head:school-term-dates/$feed.ics" > "$scratch/expected"
    url="$site/$feed.ics"
    if matches_public_file "$url"; then continue; fi
    echo "$feed differs from the copy on main ($head)."
    stale=1
    # A cached response can outlast a successful deployment.
    if ! matches_public_file "$url?check=$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT-$probe"; then
      needs_deployment=1
    fi
  done
  if ((stale == 0)); then
    echo "All four anonymous downloads match the committed feeds at $head."
    exit 0
  fi

  if ((needs_deployment == 0)); then
    quiet=0
  elif [[ "$dispatched" == false ]]; then
    active=$(gh run list --repo "$repo" --workflow pages.yml --branch main \
      --limit 100 --json status --jq 'any(.[]; .status != "completed")')
    case "$active" in
      true) quiet=0 ;;
      false) quiet=$((quiet + 1)) ;;
      *) echo 'Cannot determine Pages workflow status.' >&2; exit 1 ;;
    esac
    # Allow an existing Pages run and its CDN update to finish.
    if ((quiet >= 3)); then
      gh workflow run pages.yml --repo "$repo" --ref main
      dispatched=true
    fi
  fi
  if ((probe < 48)); then sleep 30; fi
done
echo 'The public feeds still differ from main. Check the Pages run and rerun the refresh.' >&2
exit 1
