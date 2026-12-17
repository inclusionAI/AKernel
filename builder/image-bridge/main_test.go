package main

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/containerd/containerd/errdefs"
	"github.com/containerd/containerd/mount"
	"github.com/containerd/containerd/snapshots"
	"github.com/opencontainers/go-digest"
	ocispec "github.com/opencontainers/image-spec/specs-go/v1"
)

func TestUnregisteredLayersCannotFallBackToDownload(t *testing.T) {
	// A nil underlying snapshotter proves rejection precedes ordinary Prepare.
	b := &bridge{allowed: map[string]bool{}}
	_, err := b.Prepare(context.Background(), "layer", "", snapshots.WithLabels(map[string]string{"containerd.io/snapshot.ref": "sha256:abc"}))
	if !errdefs.IsFailedPrecondition(err) {
		t.Fatalf("Prepare()=%v, want failed precondition", err)
	}
}

func TestRuntimePlanAuthorizesNewImmutableRoot(t *testing.T) {
	path := filepath.Join(t.TempDir(), "plan.json")
	write := func(plan Plan) {
		t.Helper()
		data, err := json.Marshal(plan)
		if err != nil {
			t.Fatal(err)
		}
		if err = os.WriteFile(path, data, 0600); err != nil {
			t.Fatal(err)
		}
	}
	write(Plan{Automatic: true})
	b := &bridge{allowed: map[string]bool{}, planPath: path}
	d := digest.FromString("built after sandbox startup")
	root := "/opt/akernel-images/" + d.Encoded()
	if allowed, err := b.rootAllowed(root); err != nil || allowed {
		t.Fatalf("unexpected initial permission: %t %v", allowed, err)
	}
	write(Plan{Automatic: true, Images: []Image{{Reference: "registry.test/poc/main@" + d.String(), Root: root, ChainID: d.String(), Target: ocispec.Descriptor{Digest: d}}}})
	if allowed, err := b.rootAllowed(root); err != nil || !allowed {
		t.Fatalf("new runtime root was not authorized: %t %v", allowed, err)
	}
	if allowed, err := b.rootAllowed("/etc"); err != nil || allowed {
		t.Fatalf("foreign root authorized: %t %v", allowed, err)
	}
}

func TestInvalidRuntimePlanCannotAuthorizeRoot(t *testing.T) {
	path := filepath.Join(t.TempDir(), "plan.json")
	d := digest.FromString("artifact")
	data := `{"images":[{"reference":"registry.test/poc/main@` + d.String() + `","root":"/etc","chain_id":"` + d.String() + `","target":{"digest":"` + d.String() + `"}}]}`
	if err := os.WriteFile(path, []byte(data), 0600); err != nil {
		t.Fatal(err)
	}
	b := &bridge{allowed: map[string]bool{}, planPath: path}
	_, err := b.Prepare(context.Background(), "root", "", snapshots.WithLabels(map[string]string{rootLabel: "/etc"}))
	if !errdefs.IsInvalidArgument(err) || !strings.Contains(err.Error(), "invalid runtime image plan") {
		t.Fatalf("invalid plan: %v", err)
	}
}

func TestUnregisteredRootCannotBeMounted(t *testing.T) {
	b := &bridge{allowed: map[string]bool{}}
	_, err := b.Prepare(context.Background(), "layer", "", snapshots.WithLabels(map[string]string{rootLabel: "/etc"}))
	if !errdefs.IsInvalidArgument(err) {
		t.Fatalf("Prepare()=%v, want invalid argument", err)
	}
}

type seedSnapshotter struct {
	snapshots.Snapshotter
	active, committed snapshots.Info
	published         string
}

func (s *seedSnapshotter) Stat(_ context.Context, name string) (snapshots.Info, error) {
	info := s.committed
	if strings.HasPrefix(name, "seed-") {
		info = s.active
	}
	if info.Kind == snapshots.KindUnknown {
		return info, errdefs.ErrNotFound
	}
	return info, nil
}
func (s *seedSnapshotter) Prepare(context.Context, string, string, ...snapshots.Opt) ([]mount.Mount, error) {
	return nil, errdefs.ErrAlreadyExists
}
func (s *seedSnapshotter) Commit(_ context.Context, _, _ string, opts ...snapshots.Opt) error {
	info := snapshots.Info{}
	for _, opt := range opts {
		if err := opt(&info); err != nil {
			return err
		}
	}
	s.published = info.Labels[rootLabel]
	return nil
}
func TestSeedRecoverySharesOnlyVerifiedChain(t *testing.T) {
	im := Image{ChainID: "sha256:chain", Root: "second"}
	roots := map[string]bool{"first": true, "second": true}
	active := snapshots.Info{Kind: snapshots.KindActive, Labels: map[string]string{rootLabel: "first"}}
	fake := &seedSnapshotter{active: active}
	if err := ensureSeed(context.Background(), fake, im, roots); err != nil || fake.published != "first" {
		t.Fatal(fake.published, err)
	}
	for _, state := range []snapshots.Info{
		{Kind: snapshots.KindActive, Labels: map[string]string{rootLabel: "foreign"}},
		{Kind: snapshots.KindActive, Parent: "private", Labels: map[string]string{rootLabel: "first"}},
		{Kind: snapshots.KindCommitted, Labels: map[string]string{rootLabel: "foreign"}},
	} {
		fake = &seedSnapshotter{}
		if state.Kind == snapshots.KindActive {
			fake.active = state
		} else {
			fake.committed = state
		}
		if err := ensureSeed(context.Background(), fake, im, roots); err == nil || fake.published != "" {
			t.Fatal(state, err)
		}
	}
}
