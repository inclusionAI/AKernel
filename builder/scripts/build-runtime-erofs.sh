#!/bin/sh
# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0

set -eu

image=$1
rootfs=$2

# runsc rejects EROFS inodes with any xattrs, including the builder's SELinux labels.
mkfs.erofs -x -1 -E noinline_data "$image" "$rootfs"
fsck.erofs "$image"
