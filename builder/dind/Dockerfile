# syntax=docker/dockerfile:1
# Build from the repository root: docker build -f builder/dind/Dockerfile .
ARG GO_BUILD_IMAGE=golang:1.25.5-bookworm
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
ARG DIND_IMAGE=docker:28.3.3-dind

FROM --platform=$BUILDPLATFORM ${GO_BUILD_IMAGE} AS bridge
ARG TARGETARCH
WORKDIR /src/image-bridge
COPY builder/image-bridge/go.mod builder/image-bridge/go.sum ./
COPY builder/dind/buildx/go.mod ../dind/buildx/
RUN go mod download
COPY builder/image-bridge/ ./
COPY builder/dind/buildx/*.go ../dind/buildx/
RUN CGO_ENABLED=0 GOOS=linux GOARCH="$TARGETARCH" go build -trimpath -o /out/akernel-image-bridge .

FROM ${PYTHON_IMAGE} AS runner
COPY --from=bridge /out/akernel-image-bridge /usr/local/bin/akernel-image-bridge
RUN --mount=type=bind,source=sdk/python,target=/src/sdk,rw \
    python -m pip install --no-cache-dir /src/sdk
COPY builder/dind/runner.py /usr/local/lib/akernel/dind-runner.py
ENTRYPOINT ["python", "-u", "/usr/local/lib/akernel/dind-runner.py"]

FROM ${DIND_IMAGE} AS guest
COPY --from=bridge /out/akernel-image-bridge /opt/akernel-image-bridge
ENTRYPOINT []
CMD ["/bin/sh"]

# Only the pre-registration runner uses the SDK's Python bootstrap.
FROM guest AS runner-guest
RUN apk add --no-cache bash python3 coreutils util-linux shadow tar xz

FROM guest AS dind
# Some Docker images ship ctr and the shim without the standalone daemon.
RUN command -v containerd || apk add --no-cache containerd
COPY builder/dind/containerd.toml /etc/containerd/config.toml
COPY builder/dind/daemon.json /etc/docker/daemon.json
COPY --chmod=0755 builder/dind/start-docker /usr/local/bin/start-docker
