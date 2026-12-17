package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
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
