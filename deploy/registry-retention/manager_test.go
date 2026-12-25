package main

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func fixture(t *testing.T) (config, string) {
	t.Helper()
	c, err := readConfig("config.example.json")
	check(t, err)
	dir := t.TempDir()
	c.BuilderToken = filepath.Join(dir, "build")
	c.EventsToken = filepath.Join(dir, "events")
	check(t, os.WriteFile(c.BuilderToken, []byte("builder"), 0600))
	check(t, os.WriteFile(c.EventsToken, []byte("events"), 0600))
	return c, filepath.Join(dir, "ledger")
}
func newManager(t *testing.T) *manager {
	t.Helper()
	c, path := fixture(t)
	m, err := openManager(c, path)
	check(t, err)
	t.Cleanup(func() { m.db.Close() })
	m.now = func() int64 { return 1800000000 }
	_, err = m.db.Exec("UPDATE volumes SET sampled=?,writable=1,maintained=?", m.now(), m.now())
	check(t, err)
	return m
}

const id = "aabbccddaabbccddaabbccddaabbccdd"
const key = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

func post(h http.Handler, action, token, data string) *httptest.ResponseRecorder {
	r := httptest.NewRequest("POST", "/v1/"+action, strings.NewReader(data))
	r.Header.Set("Authorization", "Bearer "+token)
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	return w
}

func TestConcurrentBuildAndPull(t *testing.T) {
	m := newManager(t)
	h, err := m.handler()
	check(t, err)
	claim := fmt.Sprintf(`{"writer":%q,"key":%q}`, id, key)
	if post(h, "builds/claim", "events", claim).Code != 401 {
		t.Fatal("wrong credential")
	}
	var writers atomic.Int32
	var group sync.WaitGroup
	var buildID string
	for range 16 {
		group.Go(func() {
			w := post(h, "builds/claim", "builder", claim)
			var b struct {
				ID   string
				Wait bool
			}
			if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &b) != nil {
				t.Error(w.Body.String())
				return
			}
			if !b.Wait && writers.Add(1) == 1 {
				buildID = b.ID
			}
		})
	}
	group.Wait()
	if writers.Load() != 1 || buildID == "" {
		t.Fatal("expected one build reservation")
	}
	var slot string
	check(t, m.db.QueryRow("SELECT slot FROM images WHERE id=?", buildID).Scan(&slot))
	ref := m.Registries[slot].ref(buildID, key)
	_, err = m.db.Exec("UPDATE images SET state='ready',digest=?,last_used_at=1000", key)
	check(t, err)
	w := post(h, "dind/claim", "builder", claim)
	if w.Code != 200 || !strings.Contains(w.Body.String(), ref) {
		t.Fatal(w.Body)
	}
	_, err = m.db.Exec("UPDATE images SET last_used_at=1000")
	check(t, err)
	event := fmt.Sprintf(`{"action":"pull","target":{"repository":"builds/%s/service-0"},"timestamp":"2026-12-25T09:38:40.976409564Z"}`, buildID)
	for range 16 {
		group.Go(func() {
			w := post(h, "registry/events", "events", `{"events":[`+event+","+event+`]}`)
			if w.Code != 200 {
				t.Error(w.Code)
			}
		})
	}
	group.Wait()
	var last int64
	check(t, m.db.QueryRow("SELECT last_used_at FROM images").Scan(&last))
	if last != 1798191540 {
		t.Fatal("lost pull event", last)
	}
}

const manifestBody = `{"schemaVersion":2}`

func TestEvictionClaim(t *testing.T) {
	for _, test := range []string{"recovered", "stale", "pull", "retry"} {
		t.Run(test, func(t *testing.T) {
			m := newManager(t)
			now := m.now()
			digest := fmt.Sprintf("sha256:%x", sha256.Sum256([]byte(manifestBody)))
			var inspections, deletes atomic.Int32
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch {
				case r.UserAgent() != collector:
					t.Error("missing collector identity")
					w.WriteHeader(400)
				case r.Method == "DELETE":
					if deletes.Add(1) == 1 {
						w.WriteHeader(503)
					} else {
						w.WriteHeader(202)
					}
				case strings.HasSuffix(r.URL.Path, "/tags/list"):
					inspections.Add(1)
					pub := strings.Split(r.URL.Path, "/")[3]
					fmt.Fprintf(w, `{"tags":["build-%s"]}`, pub)
					var err error
					switch test {
					case "recovered":
						_, err = m.db.Exec("UPDATE volumes SET blocked=0")
					case "stale":
						_, err = m.db.Exec("UPDATE volumes SET sampled=sampled-61")
					case "pull":
						err = m.touch(map[access]int64{{"a", pub}: now})
					}
					if err != nil {
						t.Error(err)
					}
				case deletes.Load() > 1:
					w.WriteHeader(404)
				default:
					io.WriteString(w, manifestBody)
				}
			}))
			defer srv.Close()
			r := &registry{Origin: srv.URL, Profile: "a", Prefix: "builds"}
			check(t, r.init())
			m.Registries["a"] = r
			ctx := t.Context()
			got, err := m.claim(ctx, []byte(fmt.Sprintf(`{"writer":%q}`, id)))
			check(t, err)
			pub := got.(map[string]string)["id"]
			finish := fmt.Sprintf(`{"writer":%q,"publication":%q,"reference":%q}`, id, pub, r.ref(pub, digest))
			if _, err = m.finish(ctx, []byte(finish)); err != nil {
				t.Fatal(err)
			}
			_, err = m.db.Exec("UPDATE images SET last_used_at=1")
			check(t, err)
			check(t, m.evict(ctx, "a"))
			if deletes.Load() != 0 {
				t.Fatal("no pressure")
			}
			_, err = m.db.Exec("UPDATE volumes SET state='draining',pressure=1,blocked=1 WHERE name='a'")
			check(t, err)
			check(t, m.evict(ctx, "a"))
			if inspections.Load() != 1 {
				t.Fatal("expected one inspection under pressure")
			}
			if test != "retry" {
				if deletes.Load() != 0 {
					t.Fatal("obsolete deletion claim")
				}
				return
			}
			if deletes.Load() != 1 {
				t.Fatal("delete was not attempted")
			}
			_, err = m.db.Exec("UPDATE volumes SET blocked=0; UPDATE images SET retry_at=0")
			check(t, err)
			check(t, m.evict(ctx, "a"))
			var count int
			check(t, m.db.QueryRow("SELECT count(*) FROM images").Scan(&count))
			if count != 0 || deletes.Load() != 2 {
				t.Fatal("did not resume an already claimed deletion")
			}
		})
	}
}

func TestVolumeRotation(t *testing.T) {
	m := newManager(t)
	full, fenced, fail := true, false, true
	collections := 0
	m.driver = func(ctx context.Context, action, slot string, data []byte) ([]byte, error) {
		switch action {
		case "measure":
			available := 50
			if full {
				available = 15
			}
			return []byte(fmt.Sprintf(`{"storage_id":%q,"total_bytes":100,"available_bytes":%d,"writable":%t}`, m.Capacity.Storage[slot], available, !fenced)), nil
		case "fence":
			fenced = true
		case "gc":
			if !fenced {
				t.Fatal("GC while writable")
			}
			full = false
			collections++
		case "restore":
			if fail {
				return nil, errors.New("restore failed")
			}
			fenced = false
		}
		return nil, nil
	}
	ctx := t.Context()
	_, err := m.measure(ctx, "a")
	check(t, err)
	if err = m.cycle(ctx); err == nil {
		t.Fatal("expected restore failure")
	}
	got, err := m.claim(ctx, []byte(fmt.Sprintf(`{"writer":%q}`, id)))
	check(t, err)
	if !strings.HasPrefix(got.(map[string]string)["tag"], m.Registries["b"].host+"/") {
		t.Fatal("writer not switched")
	}
	fail = false
	check(t, m.cycle(ctx))
	if fenced || collections != 1 {
		t.Fatal("restore must not repeat GC")
	}
}

func TestLedgerUpgrade(t *testing.T) {
	c, path := fixture(t)
	db, err := sql.Open("sqlite3", path)
	check(t, err)
	_, err = db.Exec(`CREATE TABLE ledger_owner(tenant);
 INSERT INTO ledger_owner VALUES('default');
 CREATE TABLE slots(name,origin,repository_prefix,profile,state);
 CREATE TABLE publications(id,slot,tag,reference,state,terminal_at,last_used_at,ttl,pressure_evictable);
 CREATE TABLE dind_builds(publication,cache_key,writer);
 CREATE TABLE holds(id);
 CREATE TABLE snapshot_sources(id);
 INSERT INTO snapshot_sources VALUES(1);`)
	check(t, err)
	for slot, r := range c.Registries {
		state := "active"
		if slot == "b" {
			state = "ready"
		}
		_, err = db.Exec("INSERT INTO slots VALUES(?,?,?,?,?)", slot, r.Origin, r.Prefix, r.Profile, state)
		check(t, err)
		pub := strings.Repeat(slot, 32)
		_, err = db.Exec("INSERT INTO publications VALUES(?,?,?,?,'published',NULL,1000,?,0)", pub, slot, r.tag(pub), r.ref(pub, key), map[string]int{"a": 3600, "b": 0}[slot])
		check(t, err)
		if slot == "b" {
			_, err = db.Exec("INSERT INTO dind_builds VALUES(?,?,?)", pub, key, id)
			check(t, err)
		}
	}
	if m, err := openManager(c, path); err == nil {
		m.db.Close()
		t.Fatal("unprotected snapshot")
	}
	_, err = db.Exec("DELETE FROM snapshot_sources")
	check(t, err)
	check(t, db.Close())
	m, err := openManager(c, path)
	check(t, err)
	defer m.db.Close()
	var n int
	check(t, m.db.QueryRow("SELECT count(*) FROM images WHERE state='ready' AND last_used_at=1000").Scan(&n))
	if n != 2 {
		t.Fatal("both publication types must participate")
	}
	_, err = m.db.Exec("DELETE FROM images")
	check(t, err)
	check(t, m.db.Close())
	reopened, err := openManager(c, path)
	check(t, err)
	defer reopened.db.Close()
	check(t, reopened.db.QueryRow("SELECT count(*) FROM images").Scan(&n))
	if n != 0 {
		t.Fatal("evicted entries were imported again")
	}
}

func TestCleanup(t *testing.T) {
	root := t.TempDir()
	repo := "builds/" + id + "/service-0"
	current := filepath.Join(root, "docker/registry/v2/repositories", repo, "_manifests/tags/build/current")
	check(t, os.MkdirAll(current, 0700))
	link := filepath.Join(current, "link")
	check(t, os.WriteFile(link, []byte(key), 0600))
	ack, err := clean(root, "builds", []string{repo})
	check(t, err)
	if len(ack.Cleaned) != 0 {
		t.Fatal("removed tagged repository")
	}
	if _, err = clean(root, "builds", []string{"other/" + id + "/service-0"}); err == nil {
		t.Fatal("accepted unrelated repository")
	}
	check(t, os.Remove(link))
	ack, err = clean(root, "builds", []string{repo})
	check(t, err)
	if len(ack.Cleaned) != 1 {
		t.Fatal("abandoned repository left behind")
	}
}

func TestRestoresTakeTurns(t *testing.T) {
	m := newManager(t)
	_, err := m.db.Exec("UPDATE volumes SET state='restoring', maintained=1")
	check(t, err)
	first, err := m.schedule()
	check(t, err)
	second, err := m.schedule()
	check(t, err)
	if first.name == second.name {
		t.Fatal("stuck retrying the same volume")
	}
}
