#!/usr/bin/env sh
# Build and (re)start the MCP servers (bundles, reports and alerts) for one environment, then show their startup lines.
# Usage: ./deploy/up.sh development|staging|production
set -eu

env_name="${1:-}"
case "$env_name" in
  development|staging|production) ;;
  *) echo "Usage: $0 development|staging|production" >&2; exit 2 ;;
esac

deploy_dir="$(cd "$(dirname "$0")" && pwd)"
compose="docker compose --env-file $deploy_dir/$env_name.env -f $deploy_dir/compose.yaml"

$compose up -d --build --wait
echo
echo "Startup lines (check the environment and the sign-in address):"
docker logs "bundles-$env_name" 2>&1 | grep -E "Portal environment|Sign-in" | tail -n 2
docker logs "reports-$env_name" 2>&1 | grep -E "Portal environment|Sign-in" | tail -n 2
docker logs "alerts-$env_name" 2>&1 | grep -E "Portal environment|Sign-in" | tail -n 2
