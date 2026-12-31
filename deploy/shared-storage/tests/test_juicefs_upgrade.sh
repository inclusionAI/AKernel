#!/usr/bin/env bash
# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
# Exercise Helm 3's release history and value coalescing without a cluster.
set -euo pipefail
cd "$(dirname "$0")"
tests=$PWD
base=4b4696300a61bb8ebb2f58e784a0fcc50d213e62
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
git -C "$(git rev-parse --show-toplevel)" archive --format=tar.gz --prefix=juicefs/ "$base:deploy/shared-storage/charts/juicefs" > "$tmp/old.tgz"

# Keep Helm's Go dependencies separate from the product modules.
cp juicefs_upgrade_test.go "$tmp/"
cd "$tmp"
export GOWORK=off
go mod init juicefs-upgrade-test
go mod edit -require=helm.sh/helm/v3@v3.18.4
NEW_CHART="$tests/../charts/juicefs" go test -mod=mod -count=1 -v .
