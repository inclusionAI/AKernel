FROM --platform=$BUILDPLATFORM golang:1.25.5-bookworm AS build
ARG TARGETARCH
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY *.go ./
COPY cmd ./cmd
RUN CGO_ENABLED=0 GOOS=linux GOARCH="$TARGETARCH" go build -trimpath -o /docker-buildx ./cmd/docker-buildx

FROM scratch
COPY --from=build /docker-buildx /usr/local/lib/docker/cli-plugins/docker-buildx
