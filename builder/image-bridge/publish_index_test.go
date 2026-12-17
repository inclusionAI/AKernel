package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"testing"

	"github.com/opencontainers/go-digest"
	oci "github.com/opencontainers/image-spec/specs-go/v1"
)

type copiedManifests map[digest.Digest][]byte

func (m copiedManifests) Fetch(_ context.Context, d oci.Descriptor) (io.ReadCloser, error) {
	if len(d.URLs) > 0 {
		return nil, errors.New("unexpected remote URL")
	}
	b, ok := m[d.Digest]
	if !ok {
		return nil, errors.New("missing child")
	}
	return io.NopCloser(bytes.NewReader(b)), nil
}
func TestVerifyEveryCopiedPlatformBeforeIndexPublication(t *testing.T) {
	store := copiedManifests{}
	index := oci.Index{MediaType: oci.MediaTypeImageIndex}
	index.SchemaVersion = 2
	for _, arch := range []string{"amd64", "arm64"} {
		raw := []byte(`{"schemaVersion":2,"annotation":"` + arch + `"}`)
		d := oci.Descriptor{Digest: digest.FromBytes(raw), Size: int64(len(raw)), MediaType: oci.MediaTypeImageManifest,
			Platform: &oci.Platform{OS: "linux", Architecture: arch}}
		store[d.Digest] = raw
		index.Manifests = append(index.Manifests, d)
	}
	payload, _ := json.MarshalIndent(index, "", "  ")
	budget := 256
	if err := verifyIndexChildren(context.Background(), store, payload, 0, &budget); err != nil {
		t.Fatal(err)
	}
	second := index.Manifests[1].Digest
	store[second] = store[index.Manifests[0].Digest]
	if err := verifyIndexChildren(context.Background(), store, payload, 0, &budget); err == nil {
		t.Fatal("accepted different arm64 manifest")
	}
	delete(store, second)
	if err := verifyIndexChildren(context.Background(), store, payload, 0, &budget); err == nil {
		t.Fatal("accepted missing arm64 manifest")
	}
}
