package main

import (
	"bytes"
	"context"
	"encoding/json"
	"testing"

	"github.com/containerd/containerd/mount"
	"github.com/containerd/containerd/snapshots"
	"github.com/opencontainers/go-digest"
)

func TestNormalizeDockerNames(t *testing.T) {
	d := digest.FromString("fixture").String()
	input := map[string]string{"busybox": "localhost:5000/images:old@" + d, "org/task:V1": "base@" + d}
	request, _ := json.Marshal(input)
	var result bytes.Buffer
	if err := normalizeImages(bytes.NewReader(request), &result); err != nil {
		t.Fatal(err)
	}
	var named map[string]string
	if err := json.Unmarshal(result.Bytes(), &named); err != nil {
		t.Fatal(err)
	}
	if named["docker.io/library/busybox:latest"] != "localhost:5000/images@"+d || named["docker.io/org/task:V1"] != "docker.io/library/base@"+d {
		t.Fatalf("unexpected names %v", named)
	}
}

func TestInvalidDockerNames(t *testing.T) {
	ref := "example.test/task@" + digest.FromString("one").String()
	for _, input := range []map[string]string{
		{}, {digest.FromString("id").String(): ref}, {"local": "example.test/task:mutable"}, {ref: ref}, {"--option": ref},
		{"bad": "https://example.test/task@" + digest.FromString("one").String()},
		{"a": ref, "docker.io/library/a:latest": "other@" + digest.FromString("two").String()},
	} {
		request, _ := json.Marshal(input)
		if err := normalizeImages(bytes.NewReader(request), &bytes.Buffer{}); err == nil {
			t.Errorf("accepted %v", input)
		}
	}
}

type nativeSnapshotter struct {
	snapshots.Snapshotter
	key string
}

func (sn *nativeSnapshotter) Prepare(_ context.Context, key, _ string, _ ...snapshots.Opt) ([]mount.Mount, error) {
	sn.key = key
	return nil, nil
}

func TestExplicitImagesForwardNativeLayerPreparation(t *testing.T) {
	sn := &nativeSnapshotter{}
	b := &bridge{Snapshotter: sn, allowNativePulls: true}
	_, err := b.Prepare(context.Background(), "ordinary-layer", "", snapshots.WithLabels(map[string]string{"containerd.io/snapshot.ref": "chain"}))
	if err != nil || sn.key != "ordinary-layer" {
		t.Fatalf("native Prepare key=%q err=%v", sn.key, err)
	}
}
