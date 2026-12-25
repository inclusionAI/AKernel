package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strings"
	"time"
)

type registry struct {
	Origin, Project string
	Credentials     string `json:"credentials_file"`
	host            string
}

var projectName = regexp.MustCompile(`^[a-z][a-z0-9._-]*$`)
var metadata = &http.Client{
	Timeout:       15 * time.Second,
	CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
}

func (r *registry) init() error {
	r.Origin = strings.TrimSuffix(r.Origin, "/")
	u, err := url.Parse(r.Origin)
	if err != nil || u.Hostname() == "" || (u.Scheme != "http" && u.Scheme != "https") || u.User != nil || u.Path != "" || u.RawQuery != "" || u.Fragment != "" || !projectName.MatchString(r.Project) || r.Credentials == "" {
		return errors.New("configure a Harbor origin, cache project and project credentials file")
	}
	r.host = u.Host
	return nil
}

func (r *registry) repo(id string) string        { return r.host + "/" + r.Project + "/" + id + "/service-0" }
func (r *registry) tag(id string) string         { return r.repo(id) + ":build-" + id }
func (r *registry) ref(id, digest string) string { return r.repo(id) + "@" + digest }

var missing = errors.New("Harbor artifact not found")

// The manager uses Core's project API. Reading artifact metadata here must
// not produce a pull event for the very image being considered for eviction.
func (r *registry) call(ctx context.Context, method, path string, out any) error {
	data, err := os.ReadFile(r.Credentials)
	if err != nil {
		return err
	}
	var creds struct{ Username, Password string }
	if json.Unmarshal(data, &creds) != nil || creds.Username == "" || creds.Password == "" {
		return errors.New("invalid Harbor credential file")
	}
	req, err := http.NewRequestWithContext(ctx, method, r.Origin+"/api/v2.0/projects/"+r.Project+"/"+path, nil)
	if err != nil {
		return err
	}
	req.SetBasicAuth(creds.Username, creds.Password)
	resp, err := metadata.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusNotFound {
		return missing
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return fmt.Errorf("Harbor %s %s: %s", method, path, resp.Status)
	}
	if out == nil {
		return nil
	}
	return json.NewDecoder(io.LimitReader(resp.Body, 16<<20)).Decode(out)
}

type quota struct{ used, limit int64 }

func (r *registry) usage(ctx context.Context) (quota, error) {
	type size struct{ Storage *int64 }
	var summary struct{ Quota struct{ Hard, Used size } }
	if err := r.call(ctx, http.MethodGet, "summary", &summary); err != nil {
		return quota{}, err
	}
	hard, used := summary.Quota.Hard.Storage, summary.Quota.Used.Storage
	if hard == nil || *hard <= 0 || used == nil || *used < 0 {
		return quota{}, errors.New("Harbor cache needs a finite project quota and quota read permission")
	}
	return quota{*used, *hard}, nil
}

type artifact struct {
	Size     int64
	Digest   string
	PullTime time.Time `json:"pull_time"`
	Tags     []struct {
		Name      string
		Immutable bool
	}
}

func artifactPath(id, reference string) string {
	// Harbor requires the slash in the nested repository name to be escaped twice.
	return "repositories/" + id + "%252Fservice-0/artifacts/" + reference
}

func (r *registry) inspect(ctx context.Context, id, ref string) (artifact, error) {
	var a artifact
	err := r.call(ctx, http.MethodGet, artifactPath(id, ref)+"?with_tag=true&with_immutable_status=true", &a)
	if err == nil && !sha.MatchString(a.Digest) {
		err = errors.New("missing Harbor artifact digest")
	}
	return a, err
}
