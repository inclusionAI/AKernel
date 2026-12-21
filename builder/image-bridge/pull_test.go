package main

import (
	"context"
	"net/http"
	"net/http/httptest"
	"slices"
	"testing"

	"github.com/containerd/containerd/errdefs"
	"github.com/containerd/containerd/mount"
	"github.com/containerd/containerd/snapshots"
)

func TestFirstPrepareAfterRestoreUsesFreshConnection(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Peer", r.RemoteAddr)
		w.WriteHeader(http.StatusNoContent)
	}))
	defer server.Close()

	client := http.Client{Transport: bridgeTransport}
	prepare := func() string {
		t.Helper()
		resp, err := client.Post(server.URL+"/snapshot/prepare", "", nil)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		return resp.Header.Get("Peer")
	}
	before := prepare()
	if prepare() == before {
		t.Fatal("first prepare after restore reused the source connection")
	}
}

func TestRemoteLowerdirs(t *testing.T) {
	m := []mount.Mount{{Type: "overlay", Options: []string{"upperdir=/rw", "lowerdir=/init:/two:/one"}}}
	got, err := withImageRoot(m, 1, "/image")
	if err != nil || got[0].Options[0] != "upperdir=/rw" || got[0].Options[1] != "lowerdir=/init:/image" {
		t.Fatalf("Docker init mount: %v %v", got, err)
	}
	got, err = withImageRoot([]mount.Mount{{Type: "bind", Source: "/prefix", Options: []string{"ro"}}}, 0, "/image")
	if err != nil || got[0].Source != "/image" || got[0].Options[0] != "ro" {
		t.Fatalf("readonly view: %v %v", got, err)
	}
}

func TestDirectImageRoot(t *testing.T) {
	m := []mount.Mount{{Type: "overlay", Options: []string{"lowerdir=/two:/one"}}}
	got, err := withImageRoot(m, 0, "/image")
	if err != nil || got[0].Type != "bind" || got[0].Source != "/image" || !slices.Equal(got[0].Options, []string{"ro", "rbind"}) {
		t.Fatalf("view: %v %v", got, err)
	}
	m[0].Options = append(m[0].Options, "upperdir=/rw")
	got, err = withImageRoot(m, 0, "/image")
	if err != nil || got[0].Type != "overlay" || got[0].Options[0] != "lowerdir=/image" {
		t.Fatalf("writable: %v %v", got, err)
	}
}

func TestInvalidChain(t *testing.T) {
	b := &dindSnapshotter{}
	_, err := b.Prepare(context.Background(), "layer", "", snapshots.WithLabels(map[string]string{targetLabel: "bad"}))
	if !errdefs.IsInvalidArgument(err) {
		t.Fatalf("invalid chain: %v", err)
	}
}
