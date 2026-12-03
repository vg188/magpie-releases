#!/usr/bin/env bash
set -euo pipefail
config="${1:?release configuration}"
version="${2:?version}"
key=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["signing_key"])' "$config")
source_repo=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["source_repository"])' "$config")
release_repo=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["release_repository"])' "$config")
branch=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["update_branch"])' "$config")
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$ ]]
[[ "$key" =~ ^[A-Za-z0-9+/]{43}=$ ]]
[[ "$(tr -d '\r\n' < build/fork/update-key.pub)" == "$key" ]] || { echo 'The source and release verification keys differ' >&2; exit 1; }
printf '%s' "-s -w -X main.version=$version -X github.com/yetone/magpie/internal/update.ForkRepository=$source_repo -X github.com/yetone/magpie/internal/update.ForkReleaseRepository=$release_repo -X github.com/yetone/magpie/internal/update.ForkSigningKey=$key -X github.com/yetone/magpie/internal/update.ForkUpdateBranch=$branch"
