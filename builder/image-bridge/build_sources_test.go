package main

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"encoding/json"
	"strings"
	"testing"
)

type contextEntry struct {
	name, content string
	kind          byte
}

func buildArchive(t *testing.T, entries ...contextEntry) []byte {
	t.Helper()
	var buf bytes.Buffer
	w := tar.NewWriter(&buf)
	for _, e := range entries {
		h := tar.Header{Name: e.name, Typeflag: e.kind, Mode: 0600, Size: int64(len(e.content))}
		if e.kind == tar.TypeSymlink {
			h.Linkname = "elsewhere"
		}
		if err := w.WriteHeader(&h); err != nil {
			t.Fatal(err)
		}
		if _, err := w.Write([]byte(e.content)); err != nil {
			t.Fatal(err)
		}
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

func TestBuildSourcesFromGzipContext(t *testing.T) {
	archive := buildArchive(t, contextEntry{"./input/Dockerfile", `ARG BASE=elsewhere.example/other
FROM ${BASE} AS build
FROM scratch
COPY --from=build /one /one
COPY --from=busybox:1 /two /two
`, tar.TypeReg})
	var gzipData, out bytes.Buffer
	gz := gzip.NewWriter(&gzipData)
	_, _ = gz.Write(archive)
	if err := gz.Close(); err != nil {
		t.Fatal(err)
	}
	if err := buildSources(&gzipData, strings.NewReader(`{"dockerfile":"input/Dockerfile","args":{"BASE":"registry.test:5000/team/base:v1"}}`), &out); err != nil {
		t.Fatal(err)
	}
	var result []string
	if err := json.Unmarshal(out.Bytes(), &result); err != nil {
		t.Fatal(err)
	}
	if strings.Join(result, ",") != "registry.test:5000/team/base:v1,docker.io/library/busybox:1" {
		t.Fatal(result)
	}
}

func TestBuildContextRequiresUniqueRegularDockerfile(t *testing.T) {
	file := contextEntry{"Dockerfile", "FROM scratch", tar.TypeReg}
	for _, entries := range [][]contextEntry{
		{file, file}, {{name: "Dockerfile", kind: tar.TypeSymlink}},
		{file, {name: "../Dockerfile", content: "FROM other", kind: tar.TypeReg}},
		{{name: "Dockerfile", content: strings.Repeat("x", maxDockerfileSize+1), kind: tar.TypeReg}},
		{{name: "other", content: "FROM scratch", kind: tar.TypeReg}},
	} {
		if _, err := contextDockerfile(bytes.NewReader(buildArchive(t, entries...)), "Dockerfile"); err == nil {
			t.Fatal("ambiguous or unsafe context accepted")
		}
	}
	if _, err := contextDockerfile(bytes.NewReader(buildArchive(t, contextEntry{name: "sub", kind: tar.TypeSymlink},
		contextEntry{name: "sub/Dockerfile", content: "FROM scratch", kind: tar.TypeReg})), "sub/Dockerfile"); err == nil {
		t.Fatal("linked ancestor accepted")
	}
}

func TestBuildSourcesKeepTaggedDigest(t *testing.T) {
	name := "registry.test:5000/base:image@sha256:" + strings.Repeat("a", 64)
	archive := buildArchive(t, contextEntry{"Dockerfile", "FROM " + name, tar.TypeReg})
	var out bytes.Buffer
	if err := buildSources(bytes.NewReader(archive), strings.NewReader("{}"), &out); err != nil {
		t.Fatal(err)
	}
	var names []string
	if err := json.Unmarshal(out.Bytes(), &names); err != nil || len(names) != 1 || names[0] != name {
		t.Fatalf("names=%v err=%v", names, err)
	}
}
