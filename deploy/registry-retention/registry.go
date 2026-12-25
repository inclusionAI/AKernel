package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strings"
	"sync"
	"time"
)

const collector = "akernel-registry-retention"
const accept = "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, " +
	"application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json"
const component = `[a-z0-9]+(?:(?:__?|-+)[a-z0-9]+)*`

var prefixPattern = regexp.MustCompile("^" + component + "(?:/" + component + ")*$")
var metadata = &http.Client{Timeout: 15 * time.Second, Transport: &http.Transport{MaxIdleConnsPerHost: 16},
	CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}

type registry struct {
	probe           sync.Mutex
	Origin, Profile string
	Prefix          string `json:"repository_prefix"`
	Realm           string `json:"token_realm"`
	Service         string `json:"token_service"`
	Credentials     string `json:"credentials_file"`
	host            string
}

func validURL(u *url.URL) bool {
	return u != nil && (u.Scheme == "http" || u.Scheme == "https") && u.Hostname() != "" && u.User == nil && u.RawQuery == "" && u.Fragment == ""
}
func (r *registry) init() error {
	r.Origin = strings.TrimSuffix(r.Origin, "/")
	u, err := url.Parse(r.Origin)
	if err != nil || !validURL(u) || u.Path != "" || r.Profile == "" || !prefixPattern.MatchString(r.Prefix) || len(r.Prefix) > 212 {
		return errors.New("invalid origin, profile or repository prefix")
	}
	r.host = u.Host
	if r.Realm != "" || r.Service != "" || r.Credentials != "" {
		realm, err := url.Parse(r.Realm)
		if err != nil || !validURL(realm) || r.Service == "" || r.Credentials == "" {
			return errors.New("configure realm, service and credential file together")
		}
	}
	return nil
}
func (r *registry) repo(id string) string        { return r.Prefix + "/" + id + "/service-0" }
func (r *registry) tag(id string) string         { return r.host + "/" + r.repo(id) + ":build-" + id }
func (r *registry) ref(id, digest string) string { return r.host + "/" + r.repo(id) + "@" + digest }

func request(req *http.Request) (int, http.Header, []byte, error) {
	req.Header.Set("User-Agent", collector)
	resp, err := metadata.Do(req)
	if err != nil {
		return 0, nil, nil, err
	}
	defer resp.Body.Close()
	const limit = 16 << 20
	data, err := io.ReadAll(io.LimitReader(resp.Body, limit+1))
	if len(data) > limit {
		err = errors.New("oversized Registry response")
	}
	return resp.StatusCode, resp.Header, data, err
}

func (r *registry) bearer(ctx context.Context, repository, method string) (string, error) {
	data, err := os.ReadFile(r.Credentials)
	if err != nil {
		return "", err
	}
	var creds struct{ Username, Password string }
	if json.Unmarshal(data, &creds) != nil || creds.Username == "" || creds.Password == "" {
		return "", errors.New("invalid Registry credentials")
	}
	actions := "pull"
	if method == "DELETE" {
		actions = "pull,delete"
	}
	q := url.Values{"service": {r.Service}, "scope": {"repository:" + repository + ":" + actions}}
	req, err := http.NewRequestWithContext(ctx, "GET", r.Realm+"?"+q.Encode(), nil)
	if err != nil {
		return "", err
	}
	req.SetBasicAuth(creds.Username, creds.Password)
	code, _, data, err := request(req)
	if err != nil {
		return "", err
	}
	var result struct {
		Token  string
		Access string `json:"access_token"`
	}
	if code != 200 || json.Unmarshal(data, &result) != nil {
		return "", fmt.Errorf("registry token exchange: HTTP %d", code)
	}
	if result.Token == "" {
		result.Token = result.Access
	}
	if result.Token == "" {
		return "", errors.New("empty Registry token")
	}
	return "Bearer " + result.Token, nil
}

// All paths are derived from the configured origin and a server-issued ID.
func (r *registry) call(ctx context.Context, id, method, path string) (int, http.Header, []byte, error) {
	if !identity.MatchString(id) {
		return 0, nil, nil, invalid
	}
	repo := r.repo(id)
	req, err := http.NewRequestWithContext(ctx, method, r.Origin+"/v2/"+repo+"/"+path, nil)
	if err != nil {
		return 0, nil, nil, err
	}
	if r.Realm != "" {
		bearer, err := r.bearer(ctx, repo, method)
		if err != nil {
			return 0, nil, nil, err
		}
		req.Header.Set("Authorization", bearer)
	}
	req.Header.Set("Accept", accept)
	return request(req)
}

type manifest struct {
	SchemaVersion int
	Manifests     []struct{ Digest string }
}

func (r *registry) manifest(ctx context.Context, id, target string) (string, manifest, error) {
	var m manifest
	if !sha.MatchString(target) && target != "build-"+id {
		return "", m, invalid
	}
	code, h, data, err := r.call(ctx, id, "GET", "manifests/"+target)
	if err != nil || code == 404 {
		return "", m, err
	}
	if code != 200 {
		return "", m, fmt.Errorf("manifest %s: HTTP %d", id, code)
	}
	digest := fmt.Sprintf("sha256:%x", sha256.Sum256(data))
	if header := h.Get("Docker-Content-Digest"); header != "" && header != digest || sha.MatchString(target) && target != digest {
		return "", m, errors.New("Registry digest mismatch")
	}
	if json.Unmarshal(data, &m) != nil || m.SchemaVersion != 2 {
		return "", m, errors.New("invalid manifest")
	}
	return digest, m, nil
}
func (r *registry) resolve(ctx context.Context, id string) (string, error) {
	digest, _, err := r.manifest(ctx, id, "build-"+id)
	return digest, err
}

// Validate the entire publication before starting an irreversible delete.
// A shared layer may still be referenced by a different repository.
func (r *registry) worklist(ctx context.Context, id, digest string) ([]string, error) {
	root, index, err := r.manifest(ctx, id, "build-"+id)
	if err != nil {
		return nil, err
	}
	if root != digest || root == "" {
		return nil, errors.New("build tag changed or missing")
	}
	code, h, data, err := r.call(ctx, id, "GET", "tags/list?n=2")
	if err != nil {
		return nil, err
	}
	var tags struct{ Tags []string }
	if code != 200 || h.Get("Link") != "" || json.Unmarshal(data, &tags) != nil || len(tags.Tags) != 1 || tags.Tags[0] != "build-"+id {
		return nil, errors.New("expected one immutable tag")
	}
	list := []string{root}
	seen := map[string]bool{root: true}
	todo := index.Manifests
	for len(todo) > 0 {
		child := todo[0].Digest
		todo = todo[1:]
		if seen[child] {
			continue
		}
		if !sha.MatchString(child) || len(seen) >= 4096 {
			return nil, errors.New("invalid manifest graph")
		}
		got, m, err := r.manifest(ctx, id, child)
		if err != nil {
			return nil, err
		}
		if got == "" {
			return nil, errors.New("missing manifest")
		}
		seen[child] = true
		list = append(list, child)
		todo = append(todo, m.Manifests...)
	}
	return list, nil
}
func (r *registry) remove(ctx context.Context, id, digest string) error {
	if !sha.MatchString(digest) {
		return invalid
	}
	code, _, _, err := r.call(ctx, id, "DELETE", "manifests/"+digest)
	if err != nil {
		return err
	}
	if code != 202 && code != 404 {
		return fmt.Errorf("manifest delete: HTTP %d", code)
	}
	got, _, err := r.manifest(ctx, id, digest)
	if err != nil {
		return err
	}
	if got != "" {
		return errors.New("manifest still present")
	}
	return nil
}
