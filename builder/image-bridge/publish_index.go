package main

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"regexp"
	"strings"
	"time"

	"github.com/containerd/containerd/content"
	"github.com/containerd/containerd/errdefs"
	"github.com/containerd/containerd/images"
	"github.com/containerd/containerd/remotes"
	"github.com/containerd/containerd/remotes/docker"
	"github.com/opencontainers/go-digest"
	oci "github.com/opencontainers/image-spec/specs-go/v1"
)

const indexLimit = 16 << 20

func childManifest(ctx context.Context, fetch remotes.Fetcher, desc oci.Descriptor) ([]byte, error) {
	if desc.Size < 1 || desc.Size > indexLimit || desc.Digest.Validate() != nil || desc.Digest.Algorithm() != digest.SHA256 ||
		(!images.IsManifestType(desc.MediaType) && !images.IsIndexType(desc.MediaType)) || len(desc.URLs) != 0 {
		return nil, errors.New("invalid copied manifest descriptor")
	}
	// Fetch only from the session repo. Never resolve descriptor URL overrides.
	r, err := fetch.Fetch(ctx, oci.Descriptor{Digest: desc.Digest, Size: desc.Size, MediaType: desc.MediaType})
	if err != nil {
		return nil, err
	}
	defer r.Close()
	payload, err := io.ReadAll(io.LimitReader(r, desc.Size+1))
	if err != nil || int64(len(payload)) != desc.Size || digest.FromBytes(payload) != desc.Digest {
		return nil, errors.New("copied child manifest differs from source")
	}
	return payload, nil
}

func verifyIndexChildren(ctx context.Context, fetch remotes.Fetcher, payload []byte, depth int, budget *int) error {
	var index oci.Index
	if err := json.Unmarshal(payload, &index); err != nil {
		return err
	}
	if depth > 4 || index.SchemaVersion != 2 || !images.IsIndexType(index.MediaType) || len(index.Manifests) == 0 {
		return errors.New("expected a supported image index")
	}
	for _, desc := range index.Manifests {
		*budget -= 1
		if *budget < 0 {
			return errors.New("too many child manifests")
		}
		child, err := childManifest(ctx, fetch, desc)
		if err != nil {
			return err
		}
		if images.IsIndexType(desc.MediaType) {
			if err = verifyIndexChildren(ctx, fetch, child, depth+1, budget); err != nil {
				return err
			}
		}
	}
	return nil
}

// Older skopeo releases reserialize a manifest list when copying all of its
// children. Publish the original bytes only after all session-side child
// manifests verify. Destination and credentials come only from the guest's
// runtime-owned profile. No source registry receives this credential.
func publishIndex(tag string, input io.Reader) error {
	if ok, _ := regexp.MatchString("^build-[a-f0-9]{32}$", tag); !ok {
		return errors.New("invalid publication tag")
	}
	var profile struct {
		Registry, Prefix string
		Insecure         bool `json:"registry_insecure"`
	}
	data, err := os.ReadFile("/run/akernel-build/profile.json")
	if err != nil {
		return err
	}
	if err = json.Unmarshal(data, &profile); err != nil {
		return err
	}
	var cfg struct {
		Auths map[string]struct{ Auth string }
	}
	data, err = os.ReadFile("/run/akernel-build/docker-config.json")
	if err != nil {
		return err
	}
	if err = json.Unmarshal(data, &cfg); err != nil {
		return err
	}
	creds := func(host string) (string, string, error) {
		if host != profile.Registry {
			return "", "", errors.New("unexpected registry credential authority")
		}
		value := cfg.Auths[host].Auth
		if value == "" {
			return "", "", nil
		}
		raw, err := base64.StdEncoding.DecodeString(value)
		user, password, ok := strings.Cut(string(raw), ":")
		if err != nil || !ok {
			return "", "", errors.New("invalid session registry credential")
		}
		return user, password, nil
	}
	client := &http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	auth := docker.NewDockerAuthorizer(docker.WithAuthClient(client), docker.WithAuthCreds(creds))
	hosts := func(host string) ([]docker.RegistryHost, error) {
		if host != profile.Registry {
			return nil, errors.New("unexpected registry authority")
		}
		scheme := "https"
		if profile.Insecure {
			scheme = "http"
		}
		return []docker.RegistryHost{{Client: client, Authorizer: auth, Host: host, Scheme: scheme, Path: "/v2",
			Capabilities: docker.HostCapabilityPull | docker.HostCapabilityResolve | docker.HostCapabilityPush}}, nil
	}
	resolver := docker.NewResolver(docker.ResolverOptions{Hosts: hosts})
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Minute)
	defer cancel()
	ref := fmt.Sprintf("%s/%s/engine:%s", profile.Registry, strings.TrimSuffix(profile.Prefix, "/"), tag)
	fetch, err := resolver.Fetcher(ctx, ref)
	if err != nil {
		return err
	}
	payload, err := io.ReadAll(io.LimitReader(input, indexLimit+1))
	if err != nil || len(payload) > indexLimit {
		return errors.New("invalid source index size")
	}
	budget := 256
	if err = verifyIndexChildren(ctx, fetch, payload, 0, &budget); err != nil {
		return err
	}
	var index oci.Index
	if err = json.Unmarshal(payload, &index); err != nil {
		return err
	}
	desc := oci.Descriptor{Digest: digest.FromBytes(payload), Size: int64(len(payload)), MediaType: index.MediaType}
	pusher, err := resolver.Pusher(ctx, ref+"@"+desc.Digest.String())
	if err != nil {
		return err
	}
	writer, err := pusher.Push(ctx, desc)
	if err != nil && !errdefs.IsAlreadyExists(err) {
		return err
	}
	if err == nil {
		defer writer.Close()
		if err = content.Copy(ctx, writer, bytes.NewReader(payload), desc.Size, desc.Digest); err != nil {
			return err
		}
	}
	_, resolved, err := resolver.Resolve(ctx, ref)
	if err != nil {
		return err
	}
	if resolved.Digest != desc.Digest {
		return errors.New("published index digest mismatch")
	}
	_, err = childManifest(ctx, fetch, desc)
	return err
}
