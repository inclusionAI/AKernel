#!/bin/sh
# Buildx's default client can send a solve straight to a remote builder.
# Select Docker's tar/Engine transport for simple builds in strict sessions.
if [ -S /run/akernel-image-bridge/docker.sock ]; then
    case "$1:$2" in
        build:*|image:build|builder:build) export DOCKER_BUILDKIT=0 ;;
    esac
fi
exec /usr/local/libexec/akernel/docker "$@"
