package main

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"slices"
	"strings"
	"sync"

	"github.com/containerd/containerd/errdefs"
	"github.com/containerd/containerd/mount"
	"github.com/containerd/containerd/snapshots"
	"github.com/containerd/containerd/snapshots/overlay"
	"github.com/opencontainers/go-digest"
)

const targetLabel = "containerd.io/snapshot.ref"
const remotePrefix = "remote-"

type dindSnapshotter struct {
	snapshots.Snapshotter
	endpoint string
	ready    sync.Map // Chain IDs acknowledged by sandboxd for this collection.
}

func serveDinD(socket, root, endpoint string) error {
	sn, err := overlay.NewSnapshotter(root)
	if err != nil {
		return err
	}
	defer sn.Close()
	return listen(socket, &dindSnapshotter{Snapshotter: sn, endpoint: endpoint})
}

// Send the collection token only to the bridge, without proxies or redirects.
// An idle connection saved in a checkpoint belongs to the source sandboxd.
var bridgeTransport = &http.Transport{DisableKeepAlives: true}

func (b *dindSnapshotter) prepare(ctx context.Context, chain string) error {
	if _, ok := b.ready.Load(chain); ok {
		return nil
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, b.endpoint+"/snapshot/prepare?chain="+chain, nil)
	if err != nil {
		return err
	}
	// Restore installs a fresh collection at the same guest path.
	token, err := os.ReadFile("/opt/akernel-images/.metadata/token")
	if os.IsNotExist(err) {
		token, err = os.ReadFile("/run/akernel-build/token")
	}
	if err != nil {
		return err
	}
	req.Header.Set("X-Akernel-Token", string(token))
	res, err := bridgeTransport.RoundTrip(req)
	if err != nil {
		return err
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusNoContent {
		return fmt.Errorf("prepare image %s: %s", chain, res.Status)
	}
	b.ready.Store(chain, struct{}{})
	return nil
}

func (b *dindSnapshotter) Prepare(ctx context.Context, key, parent string, opts ...snapshots.Opt) ([]mount.Mount, error) {
	var info snapshots.Info
	for _, opt := range opts {
		if err := opt(&info); err != nil {
			return nil, err
		}
	}
	target := info.Labels[targetLabel]
	if target == "" {
		m, err := b.Snapshotter.Prepare(ctx, key, parent, opts...)
		if err != nil {
			return nil, err
		}
		return b.finishMounts(ctx, key, parent, m)
	}
	chain, err := digest.Parse(target)
	if err != nil || chain.Algorithm() != digest.SHA256 {
		return nil, errdefs.ErrInvalidArgument
	}
	// Keep containerd's parent chain. Only the complete image needs a root.
	if !strings.Contains(info.Labels["containerd.io/snapshot/cri.image-layers"], ",") {
		if err := b.prepare(ctx, target); err != nil {
			return nil, err
		}
	}
	if _, err := b.Snapshotter.Prepare(ctx, key, parent); err != nil {
		return nil, err
	}
	if err := b.Snapshotter.Commit(ctx, remotePrefix+target, key, snapshots.WithLabels(map[string]string{targetLabel: target})); err != nil {
		_ = b.Snapshotter.Remove(context.WithoutCancel(ctx), key)
		return nil, err
	}
	return nil, errdefs.ErrAlreadyExists
}

func (b *dindSnapshotter) remoteMounts(ctx context.Context, parent string, m []mount.Mount) ([]mount.Mount, error) {
	// Docker's init layer remains above the read-only image root.
	for local := 0; parent != ""; local++ {
		if chain, ok := strings.CutPrefix(parent, remotePrefix); ok {
			id, err := digest.Parse(chain)
			if err != nil || id.Algorithm() != digest.SHA256 {
				return nil, errdefs.ErrInvalidArgument
			}
			root := "/opt/akernel-images/" + id.Encoded()
			// A cached prefix can become a standalone image. Even an empty
			// directory on the collection would pass the read-only check.
			if err := b.prepare(ctx, chain); err != nil {
				return nil, err
			}
			if err := checkReadOnly(root); err != nil {
				b.ready.Delete(chain)
				return nil, err
			}
			return withImageRoot(m, local, root)
		}
		info, err := b.Stat(ctx, parent)
		if err != nil {
			return nil, err
		}
		parent = info.Parent
	}
	return m, nil
}

func withImageRoot(m []mount.Mount, local int, root string) ([]mount.Mount, error) {
	if len(m) != 1 {
		return nil, fmt.Errorf("expected one image mount, got %d", len(m))
	}
	if m[0].Type == "bind" && local == 0 {
		m[0].Source = root
		return m, nil
	}
	for i, opt := range m[0].Options {
		if lower, ok := strings.CutPrefix(opt, "lowerdir="); ok {
			// runsc rejects a read-only overlay with a single lower.
			if local == 0 && !slices.ContainsFunc(m[0].Options, func(o string) bool { return strings.HasPrefix(o, "upperdir=") }) {
				return []mount.Mount{{Type: "bind", Source: root, Options: []string{"ro", "rbind"}}}, nil
			}
			dirs := strings.SplitN(lower, ":", local+1)
			if len(dirs) <= local {
				break
			}
			dirs[local] = root
			m[0].Options[i] = "lowerdir=" + strings.Join(dirs, ":")
			return m, nil
		}
	}
	return nil, fmt.Errorf("unexpected image mounts: %v", m)
}

func (b *dindSnapshotter) Mounts(ctx context.Context, key string) ([]mount.Mount, error) {
	m, err := b.Snapshotter.Mounts(ctx, key)
	if err != nil {
		return m, err
	}
	info, err := b.Stat(ctx, key)
	if err != nil {
		return nil, err
	}
	return b.remoteMounts(ctx, info.Parent, m)
}

func (b *dindSnapshotter) View(ctx context.Context, key, parent string, opts ...snapshots.Opt) ([]mount.Mount, error) {
	m, err := b.Snapshotter.View(ctx, key, parent, opts...)
	if err != nil {
		return nil, err
	}
	return b.finishMounts(ctx, key, parent, m)
}

func (b *dindSnapshotter) finishMounts(ctx context.Context, key, parent string, m []mount.Mount) ([]mount.Mount, error) {
	m, err := b.remoteMounts(ctx, parent, m)
	if err != nil {
		_ = b.Snapshotter.Remove(context.WithoutCancel(ctx), key)
	}
	return m, err
}
