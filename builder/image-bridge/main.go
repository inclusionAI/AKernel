// image-bridge connects sandboxd-mounted immutable images to Docker/containerd.
// Only OCI metadata is registered locally; image filesystem data stays mounted.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"log"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"

	containerd "github.com/containerd/containerd"
	snapshotsapi "github.com/containerd/containerd/api/services/snapshots/v1"
	"github.com/containerd/containerd/content"
	"github.com/containerd/containerd/contrib/snapshotservice"
	"github.com/containerd/containerd/errdefs"
	"github.com/containerd/containerd/images"
	"github.com/containerd/containerd/mount"
	"github.com/containerd/containerd/namespaces"
	"github.com/containerd/containerd/snapshots"
	"github.com/containerd/containerd/snapshots/overlay"
	"github.com/opencontainers/go-digest"
	ocispec "github.com/opencontainers/image-spec/specs-go/v1"
	"golang.org/x/sys/unix"
	"google.golang.org/grpc"
)

const rootLabel = "containerd.io/snapshot/agent-service.image-root"

type Blob struct {
	Descriptor ocispec.Descriptor `json:"descriptor"`
	File       string             `json:"file"`
}
type Image struct {
	Reference string             `json:"reference"`
	Root      string             `json:"root"`
	ChainID   string             `json:"chain_id"`
	Target    ocispec.Descriptor `json:"target"`
	Config    ocispec.Descriptor `json:"config"`
	Blobs     []Blob             `json:"blobs"`
}

const dockerImages = "docker-images"

type Plan struct {
	Kind      string  `json:"kind,omitempty"`
	Images    []Image `json:"images"`
	Automatic bool    `json:"automatic,omitempty"`
}
type Seed struct {
	Source string `json:"source"`
	Target string `json:"target"`
}

type bridge struct {
	snapshots.Snapshotter
	mu               sync.Mutex
	allowed          map[string]bool
	seeds            []Seed
	state            string
	planPath         string
	allowNativePulls bool
}

// rootAllowed reloads only the runtime-owned metadata plan when a newly built
// artifact appears. It never authorizes arbitrary layer extraction or a path
// supplied by Docker; mounted roots still require immutable references and RO.
func (b *bridge) rootAllowed(source string) (bool, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.allowed[source] {
		return true, nil
	}
	if b.planPath == "" {
		return false, nil
	}
	plan, err := readPlan(b.planPath)
	if err != nil {
		return false, err
	}
	for _, image := range plan.Images {
		b.allowed[image.Root] = true
	}
	return b.allowed[source], nil
}

func (b *bridge) Prepare(ctx context.Context, key, parent string, opts ...snapshots.Opt) ([]mount.Mount, error) {
	info := snapshots.Info{}
	for _, opt := range opts {
		if err := opt(&info); err != nil {
			return nil, err
		}
	}
	source := info.Labels[rootLabel]
	if source == "" {
		if !b.allowNativePulls && info.Labels["containerd.io/snapshot.ref"] != "" {
			return nil, fmt.Errorf("image layer is not registered by the sandboxd mount plan: %w", errdefs.ErrFailedPrecondition)
		}
		return b.Snapshotter.Prepare(ctx, key, parent, opts...)
	}
	allowed, err := b.rootAllowed(source)
	if err != nil {
		return nil, fmt.Errorf("invalid runtime image plan: %v: %w", err, errdefs.ErrInvalidArgument)
	}
	if !allowed || parent != "" {
		return nil, fmt.Errorf("unregistered image root or nonempty parent: %w", errdefs.ErrInvalidArgument)
	}
	var stat unix.Statfs_t
	if err := unix.Statfs(source, &stat); err != nil {
		return nil, err
	}
	if stat.Flags&unix.ST_RDONLY == 0 {
		return nil, fmt.Errorf("image root must be read-only: %s", source)
	}
	mounts, err := b.Snapshotter.Prepare(ctx, key, parent, opts...)
	if err != nil {
		return nil, err
	}
	if len(mounts) != 1 || mounts[0].Type != "bind" {
		_ = b.Snapshotter.Remove(context.WithoutCancel(ctx), key)
		return nil, fmt.Errorf("unexpected root snapshot mounts: %+v", mounts)
	}
	target := mounts[0].Source
	if err := bindReadOnly(source, target); err != nil {
		// Drop a bind left by a failed read-only remount before dropping its
		// private snapshot. Never remove a directory with a live mount on it.
		if undo := unix.Unmount(target, 0); undo == nil || errors.Is(undo, unix.EINVAL) {
			_ = b.Snapshotter.Remove(context.WithoutCancel(ctx), key)
		}
		return nil, err
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	if err = b.storeSeeds(append(b.seeds, Seed{source, target})); err != nil {
		if undo := unix.Unmount(target, 0); undo == nil {
			_ = b.Snapshotter.Remove(context.WithoutCancel(ctx), key)
		}
		return nil, err
	}
	log.Printf("seed mounted: key=%s source=%s target=%s", key, source, target)
	return mounts, nil
}

func (b *bridge) storeSeeds(seeds []Seed) error {
	data, err := json.Marshal(seeds)
	if err != nil {
		return err
	}
	if err = os.WriteFile(b.state+".new", data, 0600); err != nil {
		return err
	}
	if err = os.Rename(b.state+".new", b.state); err != nil {
		return err
	}
	b.seeds = seeds
	return nil
}

func bindReadOnly(source, target string) error {
	if err := unix.Mount(source, target, "", unix.MS_BIND|unix.MS_REC, ""); err != nil {
		return err
	}
	if err := unix.Mount("", target, "", unix.MS_BIND|unix.MS_REMOUNT|unix.MS_RDONLY, ""); err != nil {
		return err
	}
	return nil
}

func (b *bridge) Remove(ctx context.Context, key string) error {
	info, err := b.Stat(ctx, key)
	if err != nil {
		return err
	}
	if source := info.Labels[rootLabel]; source != "" {
		// Containerd GC may reclaim an interrupted, uncommitted registration.
		// Only unmount this seed's private bind; the collection root is owned
		// by sandboxd. Committed seeds remain pinned across container removal.
		if info.Kind == snapshots.KindActive {
			return b.removeActiveSeed(ctx, key, source)
		}
		// Pinned mounts live until the outer Sandbox is deleted. Image GC must not
		// detach a shared root behind a running container or a saved checkpoint.
		return fmt.Errorf("mounted image is pinned to this Sandbox: %w", errdefs.ErrFailedPrecondition)
	}
	return b.Snapshotter.Remove(ctx, key)
}

func (b *bridge) removeActiveSeed(ctx context.Context, key, source string) error {
	b.mu.Lock()
	defer b.mu.Unlock()
	mounts, err := b.Snapshotter.Mounts(ctx, key)
	if err != nil {
		return err
	}
	if len(mounts) != 1 || mounts[0].Type != "bind" || mounts[0].Source == source {
		return errors.New("invalid active seed mount")
	}
	target := mounts[0].Source
	if err = unix.Unmount(target, 0); err != nil && !errors.Is(err, unix.EINVAL) {
		return err
	}
	seeds := make([]Seed, 0, len(b.seeds))
	for _, s := range b.seeds {
		if s.Target != target {
			seeds = append(seeds, s)
		}
	}
	if err = b.storeSeeds(seeds); err != nil {
		return err
	}
	return b.Snapshotter.Remove(ctx, key)
}

func readPlan(path string) (Plan, error) {
	var plan Plan
	data, err := os.ReadFile(path)
	if err != nil {
		return plan, err
	}
	err = json.Unmarshal(data, &plan)
	if err != nil {
		return plan, err
	}
	if plan.Kind != "" && plan.Kind != "compose" && plan.Kind != dockerImages {
		return plan, fmt.Errorf("unknown image plan kind %q", plan.Kind)
	}
	if len(plan.Images) == 0 && !plan.Automatic {
		return plan, errors.New("empty image plan")
	}
	for _, image := range plan.Images {
		if !strings.Contains(image.Reference, "@sha256:") || !filepath.IsAbs(image.Root) {
			return plan, errors.New("images require immutable references and absolute mount paths")
		}
		if _, err := digest.Parse(image.ChainID); err != nil {
			return plan, err
		}
		suffix := strings.SplitN(image.Reference, "@", 2)[1]
		if suffix != image.Target.Digest.String() || image.Root != "/opt/akernel-images/"+image.Target.Digest.Encoded() {
			return plan, errors.New("image digest, target and mount path disagree")
		}
	}
	return plan, nil
}

func serve(plan Plan, root, socket, planPath string) error {
	sn, err := overlay.NewSnapshotter(root)
	if err != nil {
		return err
	}
	defer sn.Close()
	b := &bridge{Snapshotter: sn, allowed: map[string]bool{}, state: filepath.Join(root, "mounted-seeds.json"), planPath: planPath, allowNativePulls: plan.Kind == dockerImages}
	for _, image := range plan.Images {
		b.allowed[image.Root] = true
	}
	if data, err := os.ReadFile(b.state); err == nil {
		if err = json.Unmarshal(data, &b.seeds); err != nil {
			return err
		}
		for _, seed := range b.seeds {
			if !b.allowed[seed.Source] {
				return errors.New("saved seed not in current image plan")
			}
			// Existing mounts survive Sandbox reload. On a daemon-only restart they
			// also remain present; compare mountinfo before adding a bind.
			data, err := os.ReadFile("/proc/self/mountinfo")
			if err != nil {
				return err
			}
			mounted := false
			for _, line := range strings.Split(string(data), "\n") {
				fields := strings.Fields(line)
				if len(fields) > 4 && fields[4] == seed.Target {
					mounted = true
					break
				}
			}
			if !mounted {
				if err = bindReadOnly(seed.Source, seed.Target); err != nil {
					return err
				}
			}
		}
	} else if !os.IsNotExist(err) {
		return err
	}
	if err = os.MkdirAll(filepath.Dir(socket), 0700); err != nil {
		return err
	}
	listener, err := net.Listen("unix", socket)
	if err != nil {
		return err
	}
	server := grpc.NewServer()
	snapshotsapi.RegisterSnapshotsServer(server, snapshotservice.FromSnapshotter(b))
	log.Printf("image bridge snapshotter ready: %s", socket)
	return server.Serve(listener)
}

type registrationError struct {
	image string
	cause error
}

func (e *registrationError) Error() string {
	return fmt.Sprintf("register %s: %v", e.image, e.cause)
}

func (e *registrationError) Unwrap() error { return e.cause }

func register(plan Plan, planDir, address string) error {
	client, err := containerd.New(address)
	if err != nil {
		return err
	}
	defer client.Close()
	ctx := namespaces.WithNamespace(context.Background(), "moby")
	ctx, done, err := client.WithLease(ctx)
	if err != nil {
		return err
	}
	defer done(ctx)
	roots := make(map[string]map[string]bool)
	for _, image := range plan.Images {
		if roots[image.ChainID] == nil {
			roots[image.ChainID] = make(map[string]bool)
		}
		roots[image.ChainID][image.Root] = true
	}
	for _, image := range plan.Images {
		if err := registerImage(ctx, client, image, planDir, roots[image.ChainID]); err != nil {
			return &registrationError{image: image.Reference, cause: err}
		}
	}
	return nil
}

func registerImage(ctx context.Context, client *containerd.Client, image Image, planDir string, roots map[string]bool) error {
	cs := client.ContentStore()
	for _, blob := range image.Blobs {
		if filepath.Base(blob.File) != blob.File {
			return errors.New("invalid metadata file name")
		}
		data, err := os.ReadFile(filepath.Join(planDir, blob.File))
		if err != nil {
			return err
		}
		labels := map[string]string{}
		var object struct {
			Config    *ocispec.Descriptor  `json:"config"`
			Manifests []ocispec.Descriptor `json:"manifests"`
		}
		if err = json.Unmarshal(data, &object); err != nil {
			return err
		}
		if object.Config != nil {
			labels["containerd.io/gc.ref.content.config"] = object.Config.Digest.String()
		}
		for n, d := range object.Manifests {
			labels[fmt.Sprintf("containerd.io/gc.ref.content.m.%d", n)] = d.Digest.String()
		}
		if blob.Descriptor.Digest == image.Config.Digest {
			labels["containerd.io/gc.ref.snapshot.akernel"] = image.ChainID
		}
		if err = content.WriteBlob(ctx, cs, blob.Descriptor.Digest.String(), bytes.NewReader(data), blob.Descriptor, content.WithLabels(labels)); err != nil {
			return err
		}
	}
	if err := ensureSeed(ctx, client.SnapshotService("akernel"), image, roots); err != nil {
		return err
	}
	existing, err := client.ImageService().Get(ctx, image.Reference)
	if errdefs.IsNotFound(err) {
		_, err = client.ImageService().Create(ctx, images.Image{Name: image.Reference, Target: image.Target})
	} else if err == nil && existing.Target.Digest != image.Target.Digest {
		return errors.New("image reference changed")
	}
	if err != nil {
		return err
	}
	log.Printf("registered mounted image without layer transfer: %s chain=%s", image.Reference, image.ChainID)
	return nil
}

// Resume a completed Prepare after an interrupted registration. An existing
// seed is shareable only when the plan binds its root to this exact chain.
func ensureSeed(ctx context.Context, sn snapshots.Snapshotter, image Image, roots map[string]bool) error {
	check := func(info snapshots.Info, kind snapshots.Kind) error {
		if info.Kind != kind || info.Parent != "" || !roots[info.Labels[rootLabel]] {
			return errors.New("snapshot identity differs from authorized image chain")
		}
		return nil
	}
	info, err := sn.Stat(ctx, image.ChainID)
	if err == nil {
		return check(info, snapshots.KindCommitted)
	}
	if !errdefs.IsNotFound(err) {
		return err
	}
	key := "seed-" + strings.TrimPrefix(image.ChainID, "sha256:")
	source := image.Root
	if _, err = sn.Prepare(ctx, key, "", snapshots.WithLabels(map[string]string{rootLabel: source})); errdefs.IsAlreadyExists(err) {
		info, err = sn.Stat(ctx, key)
		if err != nil {
			return err
		}
		if err = check(info, snapshots.KindActive); err != nil {
			return err
		}
		source = info.Labels[rootLabel]
	} else if err != nil {
		return err
	}
	if err = sn.Commit(ctx, image.ChainID, key, snapshots.WithLabels(map[string]string{rootLabel: source})); err != nil {
		// A concurrent commit or response loss can leave the requested result
		// already visible. Never remove a committed seed on an ambiguous error.
		state, lookup := sn.Stat(ctx, image.ChainID)
		if lookup == nil {
			return check(state, snapshots.KindCommitted)
		}
		return err
	}
	return nil
}

func main() {
	mode := flag.String("mode", "serve", "serve, register, normalize-images or discover")
	planPath := flag.String("plan", "", "mounted image plan JSON")
	root := flag.String("root", "/var/lib/docker/akernel-snapshotter", "snapshot metadata and writable layers")
	socket := flag.String("socket", "/run/akernel-image-bridge/snapshotter.sock", "snapshotter socket")
	address := flag.String("containerd", "/run/akernel-image-bridge/containerd.sock", "containerd socket")
	archive := flag.String("context-archive", "", "local Engine build context for source discovery")
	publicationTag := flag.String("publication-tag", "", "invocation tag for a verified session index")
	flag.Parse()
	if *mode == "publish-index" {
		if err := publishIndex(*publicationTag, os.Stdin); err != nil {
			log.Fatal(err)
		}
		return
	}
	if *mode == "build-sources" {
		f, err := os.Open(*archive)
		if err != nil {
			log.Fatal(err)
		}
		defer f.Close()
		if err = buildSources(f, os.Stdin, os.Stdout); err != nil {
			log.Fatal(err)
		}
		return
	}
	if *mode == "engine-proxy" {
		log.Fatal(serveEngine(*socket))
	}
	if *mode == "capabilities" {
		returnErr := json.NewEncoder(os.Stdout).Encode(map[string]any{"discover_schema": 2, "docker_images_schema": 1})
		if returnErr != nil {
			log.Fatal(returnErr)
		}
		return
	}
	if *mode == "normalize-images" {
		if err := normalizeImages(os.Stdin, os.Stdout); err != nil {
			log.Fatal(err)
		}
		return
	}
	if *mode == "discover" {
		if err := discover(os.Stdin, os.Stdout); err != nil {
			log.Fatal(err)
		}
		return
	}
	plan, err := readPlan(*planPath)
	if err != nil {
		log.Fatal(err)
	}
	if *mode == "serve" {
		err = serve(plan, *root, *socket, *planPath)
	} else if *mode == "register" {
		err = register(plan, filepath.Dir(*planPath), *address)
	} else {
		err = errors.New("unknown mode")
	}
	if err != nil {
		var failure *registrationError
		if plan.Kind == dockerImages && errors.As(err, &failure) {
			// Machine-readable identity for the guest bootstrap. Diagnostics go to stderr.
			_ = json.NewEncoder(os.Stdout).Encode(map[string]string{"reference": failure.image})
		}
		log.Fatal(err)
	}
}
