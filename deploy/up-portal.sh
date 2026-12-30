#!/usr/bin/env sh
# Build and (re)start the Olympia Portal server for IRIS Chat, then show its startup lines. With
# IRIS_CONNECT_CLIENT_SECRET in the secrets file, the one for Claude and ChatGPT is started as well.
# Without that secret, a running one is stopped.
# Usage: ./deploy/up-portal.sh development|staging|production
set -eu

env_name="${1:-}"
case "$env_name" in
  development|staging|production) ;;
  *) echo "Usage: $0 development|staging|production" >&2; exit 2 ;;
esac

deploy_dir="$(cd "$(dirname "$0")" && pwd)"
secrets="$deploy_dir/$env_name.secrets"
[ -f "$secrets" ] || { echo "Missing $secrets. It needs one line: IRIS_CLIENT_SECRET=<from IRIS>" >&2; exit 1; }

chmod 600 "$secrets"  # only this account may read it

containers="portal-$env_name"
profile=""
if grep -Eq '^IRIS_CONNECT_CLIENT_SECRET=.+' "$secrets"; then
  containers="$containers portal-connect-$env_name"
  profile="--profile connect"
fi

compose() {
  docker compose --env-file "$deploy_dir/$env_name.env" --env-file "$secrets" -f "$deploy_dir/compose.portal.yaml" "$@"
}

if [ -z "$profile" ]; then
  # Leaving out the profile does not stop a server that is already running.
  compose --profile connect rm --stop --force connect
fi
# shellcheck disable=SC2086  # $profile is empty or two words
compose $profile up -d --build --wait
echo
echo "Startup lines (check the portal environment and which IRIS signs people in):"
for container in $containers; do
  echo "$container"
  docker logs "$container" 2>&1 | grep -E "Portal environment|Sign-in|Claude and ChatGPT" | tail -n 3
done
