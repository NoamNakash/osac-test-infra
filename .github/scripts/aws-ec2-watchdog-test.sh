#!/bin/bash

# Which instances aws-ec2-watchdog.sh terminates, with the aws and gh commands replaced by stubs.

set -euo pipefail

SCRIPT="$(cd "$(dirname "$0")/../.." && pwd)/scripts/ec2-runner/aws-ec2-watchdog.sh"
WORK=$(mktemp -d)
trap 'rm -rf "${WORK}"' EXIT
mkdir "${WORK}/bin"

cat > "${WORK}/bin/aws" <<'STUB'
#!/bin/bash
case "$2" in
  describe-instances) cat "${WORK}/instances.json" ;;
  terminate-instances) echo "$4" >> "${WORK}/terminated" ;;
esac
STUB

# Runs 1 and 2 are in repo o/infra, runs 3 and 4 in o/osac. Even ones are completed.
cat > "${WORK}/bin/gh" <<'STUB'
#!/bin/bash
case "$*" in
  "api --paginate repos/o/osac/actions/runners") echo '{"runners":[{"id":44,"labels":[{"name":"ec2-4-bmaas-netris-1"}]}]}'; exit ;;
  "api --paginate "*) echo '{"runners":[]}'; exit ;;
  "api --method DELETE "*) echo "$4" >> "${WORK}/deregistered"; exit ;;
esac
case "$3 $5" in
  "1 o/infra" | "3 o/osac") echo in_progress ;;
  "2 o/infra" | "4 o/osac") echo completed ;;
  *) exit 1 ;;
esac
STUB
chmod +x "${WORK}/bin/aws" "${WORK}/bin/gh"

instance() { # name, age in minutes, run tag
  jq -n --arg id "$1" --arg launched "$(date -u -d "-$2 minutes" +%Y-%m-%dT%H:%M:%SZ)" --arg run "$3" \
    '[$id, $launched, [{Key: "osac-ephemeral", Value: "true"}, {Key: "osac-run-id", Value: $run}]]'
}

{
  instance i-infra-running 60 1-1
  instance i-infra-done 60 2-vmaas-netris-1
  instance i-osac-running 60 3-vmaas-netris-1
  instance i-osac-done 60 4-bmaas-netris-1
  instance i-no-such-run 60 5-1
  instance i-no-such-run-old 721 5-1
  instance i-osac-running-old 721 3-1
} | jq -s . > "${WORK}/instances.json"

check() { # description, expected instances; the rest is the environment of the run
  local description=$1 expected=$2
  shift 2
  : > "${WORK}/terminated"
  : > "${WORK}/deregistered"
  env WORK="${WORK}" PATH="${WORK}/bin:${PATH}" GH_TOKEN=x GITHUB_REPOSITORY=o/infra "$@" \
    bash "${SCRIPT}" > "${WORK}/out" 2>&1 || { cat "${WORK}/out"; echo "FAIL ${description}: exit code"; exit 1; }
  local actual
  actual=$(sort "${WORK}/terminated" | xargs)
  [ "${actual}" = "${expected}" ] || { cat "${WORK}/out"; echo "FAIL ${description}: terminated '${actual}'"; exit 1; }
  echo "ok ${description}"
}

check "finished runs of both repositories, and anything over 12 hours" \
  "i-infra-done i-no-such-run-old i-osac-done i-osac-running-old" RUN_REPOSITORIES="o/infra o/osac"
[ "$(cat "${WORK}/deregistered")" = "repos/o/osac/actions/runners/44" ] || { echo "FAIL runner of the osac run"; exit 1; }
echo "ok the runner is removed from the repository of its run"
check "only its own repository by default" \
  "i-infra-done i-no-such-run-old i-osac-running-old"
check "a dry run terminates nothing" "" RUN_REPOSITORIES="o/infra o/osac" DRY_RUN=true
