package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

const writer = "aabbccddaabbccddaabbccddaabbccdd"
const digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

type project struct {
	usage     int
	pulled    time.Time
	tag       string
	protected bool
	deletes   int
	inspect   func()
}

func (p *project) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	u, pw, ok := r.BasicAuth()
	if !ok || u != "robot" || pw != "secret" {
		http.Error(w, "credentials", 401)
		return
	}
	const base = "/api/v2.0/projects/akernel-cache/"
	switch {
	case r.URL.Path == base+"summary":
		fmt.Fprintf(w, `{"quota":{"hard":{"storage":100},"used":{"storage":%d}}}`, p.usage)
	case strings.HasPrefix(r.RequestURI, base+"repositories/") && strings.Contains(r.RequestURI, "%252Fservice-0/artifacts/"):
		if r.Method == "DELETE" {
			if !strings.HasSuffix(r.URL.Path, digest) {
				http.Error(w, "invalid digest", 400)
				return
			}
			p.deletes++
			// Keep returning the old usage, like asynchronous quota accounting.
			return
		}
		if p.inspect != nil {
			p.inspect()
		}
		fmt.Fprintf(w, `{"size":26,"digest":%q,"pull_time":%q,"tags":[{"name":%q,"immutable":%t}]}`, digest, p.pulled.Format(time.RFC3339Nano), p.tag, p.protected)
	default:
		http.NotFound(w, r)
	}
}

func fixture(t *testing.T) (*manager, *project) {
	t.Helper()
	c, err := readConfig("config.example.json")
	check(t, err)
	p := &project{usage: 50}
	server := httptest.NewServer(p)
	t.Cleanup(server.Close)
	dir := t.TempDir()
	c.BuilderToken = filepath.Join(dir, "token")
	c.Harbor.Credentials = filepath.Join(dir, "robot")
	check(t, os.WriteFile(c.BuilderToken, []byte("builder"), 0600))
	check(t, os.WriteFile(c.Harbor.Credentials, []byte(`{"username":"robot","password":"secret"}`), 0600))
	c.Harbor.Origin = server.URL
	check(t, c.Harbor.init())
	m, err := openManager(c, filepath.Join(dir, "cache"))
	check(t, err)
	t.Cleanup(func() { m.db.Close() })
	m.now = func() int64 { return 1800000000 }
	return m, p
}

func TestBuild(t *testing.T) {
	m, p := fixture(t)
	h, err := m.handler()
	check(t, err)
	post := func(action string, b build, code int) map[string]any {
		t.Helper()
		data, _ := json.Marshal(b)
		r := httptest.NewRequest("POST", "/v1/builds/"+action, strings.NewReader(string(data)))
		r.Header.Set("Authorization", "Bearer builder")
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != code {
			t.Fatalf("%s: %d %s", action, w.Code, w.Body)
		}
		if code != 200 {
			return nil
		}
		var out map[string]any
		check(t, json.Unmarshal(w.Body.Bytes(), &out))
		return out
	}
	claim := build{Writer: writer, Key: digest}
	id := post("claim", claim, 200)["id"].(string)
	if post("claim", claim, 200)["wait"] != true {
		t.Fatal("duplicate writer")
	}
	p.tag = "build-" + id
	finish := build{Writer: writer, Publication: id, Reference: m.Harbor.ref(id, digest)}
	wrong := finish
	wrong.Reference = m.Harbor.ref(id, "sha256:"+strings.Repeat("b", 64))
	post("finish", wrong, 409)
	post("finish", finish, 200)
	post("finish", finish, 200)
	m.now = func() int64 { return 1800100000 }
	if post("claim", claim, 200)["reference"] != finish.Reference {
		t.Fatal("missed cache")
	}
	p.usage = 90
	check(t, m.cycle(t.Context()))
	if p.deletes != 0 {
		t.Fatal("cache hit was evicted")
	}
}

func TestHarborEviction(t *testing.T) {
	for _, test := range []string{"cold", "healthy", "recent manifest", "pinned", "cache hit during inspection", "pressure cleared", "interrupted delete"} {
		t.Run(test, func(t *testing.T) {
			m, p := fixture(t)
			p.tag = "build-" + writer
			p.usage = 85
			ctx := context.Background()
			_, err := m.db.Exec("INSERT INTO images(id,writer,cache_key,state,last_used_at,digest) VALUES(?,?,?,'ready',?,?)", writer, writer, digest, m.now()-2*m.Capacity.Idle, digest)
			check(t, err)
			want := 0
			switch test {
			case "cold":
				want = 1
			case "healthy":
				p.usage = 79
			case "recent manifest":
				p.pulled = time.Unix(m.now()-60, 123456789)
			case "pinned":
				p.protected = true
			case "cache hit during inspection":
				p.inspect = func() {
					if _, err := m.claim(ctx, []byte(fmt.Sprintf(`{"writer":%q,"key":%q}`, writer, digest))); err != nil {
						t.Error(err)
					}
				}
			case "pressure cleared":
				p.inspect = func() { p.usage = 40 }
			case "interrupted delete":
				_, err = m.db.Exec("UPDATE images SET state='deleting'")
				check(t, err)
				p.usage = 30
			}
			check(t, m.cycle(ctx))
			var n int
			check(t, m.db.QueryRow("SELECT count(*) FROM images WHERE state='ready'").Scan(&n))
			if p.deletes != want || n != 1-want {
				t.Fatalf("%d deletes, %d ready", p.deletes, n)
			}
		})
	}
}

func TestUnchangedQuota(t *testing.T) {
	m, p := fixture(t)
	p.usage = 90
	p.tag = "build-" + writer
	ctx := t.Context()
	_, err := m.db.Exec("INSERT INTO images(id,writer,state,last_used_at,digest) VALUES(?,?,'ready',1,?)", writer, writer, digest)
	check(t, err)
	check(t, m.cycle(ctx))
	if p.deletes != 1 {
		t.Fatal("first deletion missing")
	}
	_, remaining, err := m.budget(ctx)
	check(t, err)
	if remaining > 0 {
		t.Fatal("stale quota could trigger another eviction")
	}
	p.usage = 63
	check(t, m.cycle(ctx))
	if m.pressure {
		t.Fatal("pressure persisted below low watermark")
	}
	p.usage = 90
	_, remaining, err = m.budget(ctx)
	check(t, err)
	if remaining != 25 {
		t.Fatalf("reused deletion credit across samples: %d", remaining)
	}
}
