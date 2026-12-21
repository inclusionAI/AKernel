# syntax=docker/dockerfile:1
# Build from the repository root: docker build -f builder/dind/Dockerfile .
ARG GO_BUILD_IMAGE=golang:1.25.5-bookworm
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
ARG DIND_IMAGE=docker:28.3.3-dind

FROM --platform=$BUILDPLATFORM ${GO_BUILD_IMAGE} AS bridge
ARG TARGETARCH
WORKDIR /src
COPY builder/image-bridge/go.mod builder/image-bridge/go.sum ./
RUN go mod download
COPY builder/image-bridge/ ./
RUN CGO_ENABLED=0 GOOS=linux GOARCH="$TARGETARCH" go build -trimpath -o /out/akernel-image-bridge .

FROM ${PYTHON_IMAGE} AS runner
COPY --from=bridge /out/akernel-image-bridge /usr/local/bin/akernel-image-bridge
RUN --mount=type=bind,source=sdk/python,target=/src/sdk,rw \
    python -m pip install --no-cache-dir /src/sdk
COPY builder/dind/runner.py /usr/local/lib/akernel/dind-runner.py
ENTRYPOINT ["python", "-u", "/usr/local/lib/akernel/dind-runner.py"]

FROM ${DIND_IMAGE} AS dind
RUN apk add --no-cache bash python3 coreutils util-linux shadow tar xz
COPY --from=bridge /out/akernel-image-bridge /opt/akernel-image-bridge
COPY sdk/python/akernel_sdk/_image_bridge_guest.py /usr/lib/akernel/image_bridge_guest.py
COPY sdk/python/akernel_sdk/_docker_network_guest.py /usr/lib/akernel/docker_network_guest.py
COPY builder/managed-docker/compose.py /usr/lib/akernel/compose.py
COPY --chmod=0755 builder/dind/start-docker /usr/local/bin/start-docker
ENTRYPOINT []
CMD ["/bin/sh"]
