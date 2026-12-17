package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/user"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
)

func TestManagedEngineRoutes(t *testing.T) {
	for _, tc := range []struct {
		method, path, op string
		status           int
	}{
		{"POST", "/v1.48/images/create?fromImage=busybox&tag=latest", "pull", 200},
		{"POST", "/images/create?fromImage=busybox&tag=sha256:" + strings.Repeat("a", 64), "pull", 200},
		{"POST", "/images/create?fromImage=busybox", "", 400},
		{"POST", "/images/create?fromImage=busybox&tag=t&platform=linux/arm64", "", 400},
		{"POST", "/images/create?fromImage=busybox&tag=t&tag=x", "", 400},
		{"POST", "/images/create?fromSrc=-", "", 400},
		{"POST", "/v1.47/build?t=sample", "build", 200},
		{"POST", "/images/load?quiet=0", "load", 200},
		{"POST", "/commit?container=abcd&repo=app&tag=v1", "commit", 201},
		{"POST", "/services/create", "", 403},
		{"POST", "/session", "", 403},
		{"POST", "/grpc", "", 403},
		{"POST", "/v1.48/containers/../images/create?fromImage=busybox&tag=t", "", 400},
		{"POST", "/v1.48//images/create?fromImage=busybox&tag=t", "", 400},
		{"POST", "/containers/x/start", "backend", 204},
		{"GET", "/v1.48/images/foo/json", "backend", 204},
		{"POST", "/networks/x/connect", "backend", 204},
		{"POST", "/exec/x/start", "backend", 204},
	} {
		t.Run(tc.method+tc.path, func(t *testing.T) {
			called := ""
			handle := engineHandler(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				called = "backend"
				w.WriteHeader(204)
			}), func(_ context.Context, op string, q url.Values, body io.Reader) (engineResult, error) {
				called = op
				if op == "pull" && !strings.HasPrefix(q.Get("name"), "docker.io/library/busybox") {
					t.Fatal(q)
				}
				if body != nil {
					data, _ := io.ReadAll(body)
					if string(data) != "payload" {
						t.Fatal(string(data))
					}
				}
				return engineResult{Image: "mounted", ID: "sha256:test", Names: []string{"example:test"}}, nil
			})
			w := httptest.NewRecorder()
			handle.ServeHTTP(w, httptest.NewRequest(tc.method, tc.path, strings.NewReader("payload")))
			if w.Code != tc.status || called != tc.op {
				t.Fatalf("response=%d operation=%q body=%s", w.Code, called, w.Body)
			}
		})
	}
}

func TestManagedCreatePinsVerifiedImage(t *testing.T) {
	const ref = "registry.test/session/app@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	for _, tc := range []struct {
		err    error
		status int
	}{
		{nil, 201}, {engineError{404, "No such image"}, 404}, {engineError{409, "identity conflict"}, 409}, {errors.New("private diagnostic"), 502},
	} {
		calls := 0
		h := engineHandler(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			var data map[string]json.RawMessage
			if json.NewDecoder(r.Body).Decode(&data) != nil || string(data["Image"]) != `"`+ref+`"` ||
				string(data["HostConfig"]) != `{"NetworkMode":"bridge"}` {
				t.Fatal(data)
			}
			if r.URL.Query().Get("name") != "task" {
				t.Fatal(r.URL)
			}
			w.WriteHeader(201)
		}), func(_ context.Context, op string, q url.Values, _ io.Reader) (engineResult, error) {
			calls++
			if op != "verify" || q.Get("name") != "sample:v1" {
				t.Fatalf("%s %v", op, q)
			}
			return engineResult{Image: ref}, tc.err
		})
		w := httptest.NewRecorder()
		h.ServeHTTP(w, httptest.NewRequest("POST", "/containers/create?name=task", strings.NewReader(`{"Image":"sample:v1","HostConfig":{"NetworkMode":"bridge"}}`)))
		if calls != 1 || tc.status != w.Code || strings.Contains(w.Body.String(), "private diagnostic") {
			t.Fatal(calls, w)
		}
	}
}

func TestManagedEngineAccess(t *testing.T) {
	config := filepath.Join(t.TempDir(), "access")
	for _, tc := range []struct {
		mode, gid string
		want      int
		reject    bool
	}{
		{"absent", "", -1, false}, {"root-only\n", "", -1, false},
		{"docker-group\n", "123", 123, false}, {"docker-group", "", -1, true},
		{"docker-group", "0", -1, true}, {"docker-group", "4294967295", -1, true},
		{"docker-group", "4294967296", -1, true}, {"unknown", "", -1, true},
	} {
		if tc.mode != "absent" {
			if err := os.WriteFile(config, []byte(tc.mode), 0600); err != nil {
				t.Fatal(err)
			}
		}
		id, err := engineGroup(config, func(name string) (*user.Group, error) {
			if name != "docker" || strings.TrimSpace(tc.mode) != "docker-group" {
				t.Fatalf("unexpected lookup %s", name)
			}
			if tc.gid == "" {
				return nil, errors.New("group missing")
			}
			return &user.Group{Gid: tc.gid}, nil
		})
		if (err != nil) != tc.reject || id != tc.want {
			t.Fatalf("mode=%q gid=%q result=%d err=%v", tc.mode, tc.gid, id, err)
		}
	}
}

func TestManagedEngineSocketAndMarker(t *testing.T) {
	// Unix socket paths have a 108-byte limit on Linux.
	dir, err := os.MkdirTemp("", "eng-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	socket := filepath.Join(dir, "docker.sock")
	check := func(gid int, want os.FileMode) {
		ln, err := listenEngine(socket, gid)
		if err != nil {
			t.Fatal(err)
		}
		defer ln.Close()
		info, err := os.Stat(socket)
		if err != nil {
			t.Fatal(err)
		}
		if info.Mode().Perm() != want {
			t.Fatal(info.Mode())
		}
		if gid > 0 {
			stat := info.Sys().(*syscall.Stat_t)
			if stat.Uid != 0 || int(stat.Gid) != gid {
				t.Fatal(stat.Uid, stat.Gid)
			}
		}
		marker := filepath.Join(dir, "ready")
		if err := markEngine(marker, socket); err != nil {
			t.Fatal(err)
		}
		info, err = os.Stat(marker)
		if err != nil || info.Mode().Perm() != 0644 {
			t.Fatal(info, err)
		}
		data, err := os.ReadFile(marker)
		if err != nil || string(data) != socket+"\n" {
			t.Fatal(string(data), err)
		}
	}
	check(-1, 0600)
	if os.Geteuid() == 0 {
		check(123, 0660)
	}
}

func TestCreateWithTaggedDigestVerifiesOnlyDigest(t *testing.T) {
	digest := "sha256:" + strings.Repeat("b", 64)
	h := engineHandler(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct{ Image string }
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.Image != "session/app@"+digest {
			t.Fatal(body, err)
		}
		w.WriteHeader(201)
	}), func(_ context.Context, op string, q url.Values, _ io.Reader) (engineResult, error) {
		if op != "verify" || q.Get("name") != "docker.io/library/busybox@"+digest {
			t.Fatal(op, q)
		}
		return engineResult{Image: "session/app@" + digest}, nil
	})
	resp := httptest.NewRecorder()
	h.ServeHTTP(resp, httptest.NewRequest("POST", "/containers/create", strings.NewReader(`{"Image":"busybox:moving@`+digest+`"}`)))
	if resp.Code != 201 {
		t.Fatal(resp)
	}
}

func TestQuietBuildReturnsRunnableIDInStream(t *testing.T) {
	id := "sha256:" + strings.Repeat("a", 64)
	h := engineHandler(nil, func(_ context.Context, op string, q url.Values, body io.Reader) (engineResult, error) {
		if op != "build" || q.Has("t") || q.Get("q") != "1" {
			t.Fatal(op, q)
		}
		return engineResult{ID: id}, nil
	})
	resp := httptest.NewRecorder()
	h.ServeHTTP(resp, httptest.NewRequest("POST", "/v1.48/build?q=1", strings.NewReader("context")))
	var output struct{ Stream string }
	var result struct{ Aux struct{ ID string } }
	dec := json.NewDecoder(resp.Body)
	if resp.Code != 200 || dec.Decode(&output) != nil || dec.Decode(&result) != nil || output.Stream != id+"\n" || result.Aux.ID != id || dec.Decode(new(any)) != io.EOF {
		t.Fatal(output, result)
	}
}
