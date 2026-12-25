package buildx

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
)

func TestCacheInputs(t *testing.T) {
	dir := t.TempDir()
	write := func(name, value string) {
		t.Helper()
		if err := os.WriteFile(filepath.Join(dir, name), []byte(value), 0644); err != nil {
			t.Fatal(err)
		}
	}
	write("Dockerfile", "FROM scratch\nCOPY msg /msg\n")
	write("msg", "data")
	key := func(flags ...string) string {
		t.Helper()
		p, err := parse("build", append(flags, dir), repo, publication, nil)
		if err != nil {
			t.Fatal(err)
		}
		return p.cacheKey(context.Background(), sourcePolicy{})
	}
	first := key("-t", "one")
	if first == "" || first != key("--progress=plain", "--output=type=docker,name=two") {
		t.Fatal("local alias should not affect the result")
	}
	t.Run("implicit epoch", func(t *testing.T) {
		const arg = "--build-arg=SOURCE_DATE_EPOCH=99"
		t.Setenv("SOURCE_DATE_EPOCH", "1234")
		implicit, explicit := key(), key(arg)
		t.Setenv("SOURCE_DATE_EPOCH", "5678")
		if implicit == "" || implicit == key() || explicit == "" || explicit != key(arg) {
			t.Fatal("cache key does not respect Buildx epoch precedence")
		}
	})
	if key("--label=version=2") == first || key("--build-arg=arg=2") == first {
		t.Fatal("ignored build input")
	}
	for _, flag := range []string{"--pull", "--no-cache", "--metadata-file=m", "--build-arg=FROM_ENV"} {
		if key(flag) != "" {
			t.Errorf("cached %s", flag)
		}
	}
	write("msg", "edit")
	if key() == first {
		t.Fatal("stale context")
	}
	write("Dockerfile", "FROM busybox@"+sum+"\nCOPY msg /msg\n")
	if key() == "" {
		t.Fatal("pinned base skipped")
	}
	write("Dockerfile", "FROM busybox\nRUN date\n")
	if key() != "" {
		t.Fatal("unsafe external input")
	}
}

func TestCacheHitSkipsSolverAndUsesOriginalRepository(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "Dockerfile"), []byte("FROM scratch\nCOPY . /app\n"), 0644); err != nil {
		t.Fatal(err)
	}
	p, err := parse("build", []string{"--progress=quiet", "-t", "local", dir}, repo, publication, nil)
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/builds/claim" || r.Header.Get("Authorization") != "Bearer fixture" {
			t.Errorf("unexpected request %s", r.URL.Path)
		}
		var req map[string]string
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil || len(req["writer"]) != 32 {
			t.Error("missing build writer")
		}
		json.NewEncoder(w).Encode(claim{Tag: "registry.a/output:build-1", Reference: "registry.a/output@" + sum})
	}))
	defer srv.Close()
	client := cacheClient{URL: srv.URL, Token: "fixture"}
	data, err := client.build(context.Background(), p, nil, func(sourcePolicy) ([]byte, error) { t.Fatal("unexpected solve"); return nil, nil })
	if err != nil {
		t.Fatal(err)
	}
	receipts, err := p.receipts(data)
	if err != nil || receipts["single"].Digest != sum || p.outputs["single"] != "registry.a/output:build-1" {
		t.Fatal(string(data), p.outputs, err)
	}
	if !p.quiet {
		t.Fatal("a quiet hit must print the local image ID just like -q")
	}
}
