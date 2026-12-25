package main

import (
	"context"
	"crypto/rand"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/url"
	"regexp"
	"strings"
	"time"

	_ "github.com/mattn/go-sqlite3"
)

const schema = `
CREATE TABLE IF NOT EXISTS cache (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), tenant TEXT, origin TEXT, project TEXT,
 reported INTEGER NOT NULL DEFAULT 0, removed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS images (
 id TEXT PRIMARY KEY, cache_key TEXT UNIQUE, writer TEXT NOT NULL,
 state TEXT NOT NULL, last_used_at INTEGER NOT NULL, digest TEXT NOT NULL DEFAULT '', retry_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idle_images ON images(state,last_used_at);
`

type manager struct {
	config
	db       *sql.DB
	pressure bool
	now      func() int64
}

func openManager(c config, path string) (*manager, error) {
	u := url.URL{Scheme: "file", Path: path, RawQuery: "_journal_mode=WAL&_busy_timeout=10000&_txlock=immediate&_synchronous=FULL"}
	db, err := sql.Open("sqlite3", u.String())
	if err != nil {
		return nil, err
	}
	// Never hold the SQLite writer while calling Harbor.
	db.SetMaxOpenConns(1)
	m := &manager{config: c, db: db, now: func() int64 { return time.Now().Unix() }}
	if err = m.init(); err != nil {
		db.Close()
		return nil, err
	}
	return m, nil
}

func (m *manager) init() error {
	if _, err := m.db.Exec(schema); err != nil {
		return err
	}
	if _, err := m.db.Exec("INSERT OR IGNORE INTO cache(singleton,tenant,origin,project) VALUES(1,?,?,?)", m.Tenant, m.Harbor.Origin, m.Harbor.Project); err != nil {
		return err
	}
	var ok bool
	if err := m.db.QueryRow("SELECT tenant=? AND origin=? AND project=? FROM cache", m.Tenant, m.Harbor.Origin, m.Harbor.Project).Scan(&ok); err != nil {
		return err
	}
	if !ok {
		return errors.New("tenant or Harbor project differs from ledger")
	}
	return nil
}

var (
	identity = regexp.MustCompile("^[a-f0-9]{32}$")
	sha      = regexp.MustCompile("^sha256:[a-f0-9]{64}$")
)

type build struct{ Writer, Key, Publication, Reference string }

func (m *manager) claim(ctx context.Context, body []byte) (any, error) {
	var b build
	if json.Unmarshal(body, &b) != nil || !identity.MatchString(b.Writer) || b.Key != "" && !sha.MatchString(b.Key) {
		return nil, invalid
	}
	tx, err := m.db.BeginTx(ctx, nil)
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	now := m.now()
	if b.Key != "" {
		var id, state, digest string
		err := tx.QueryRow("SELECT id,state,digest FROM images WHERE cache_key=?", b.Key).Scan(&id, &state, &digest)
		if err == nil {
			if state != "ready" {
				return map[string]bool{"wait": true}, nil
			}
			if _, err = tx.Exec("UPDATE images SET last_used_at=max(last_used_at,?) WHERE id=?", now, id); err != nil {
				return nil, err
			}
			return map[string]string{"tag": m.Harbor.tag(id), "reference": m.Harbor.ref(id, digest)}, tx.Commit()
		}
		if !errors.Is(err, sql.ErrNoRows) {
			return nil, err
		}
	}
	var count int
	if err = tx.QueryRow("SELECT count(*) FROM images WHERE state='building'").Scan(&count); err != nil {
		return nil, err
	}
	if count >= m.Capacity.MaxBuilds {
		return nil, busy
	}
	var random [16]byte
	rand.Read(random[:])
	id := hex.EncodeToString(random[:])
	if _, err = tx.Exec("INSERT INTO images(id,cache_key,writer,state,last_used_at) VALUES(?,nullif(?,''),?,'building',?)", id, b.Key, b.Writer, now); err != nil {
		return nil, err
	}
	return map[string]string{"id": id, "tag": m.Harbor.tag(id)}, tx.Commit()
}

func (m *manager) finish(ctx context.Context, body []byte) (any, error) {
	var b build
	if json.Unmarshal(body, &b) != nil || !identity.MatchString(b.Writer) || !identity.MatchString(b.Publication) {
		return nil, invalid
	}
	id := b.Publication
	var state, digest string
	err := m.db.QueryRowContext(ctx, "SELECT state,digest FROM images WHERE id=? AND writer=?", id, b.Writer).Scan(&state, &digest)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, conflict
	}
	if err != nil {
		return nil, err
	}
	if b.Reference == "" {
		// A push may already have succeeded. Keep the ID for reconciliation.
		_, err = m.db.ExecContext(ctx, "UPDATE images SET state='abandoned',cache_key=NULL WHERE id=? AND state='building'", id)
		return struct{}{}, err
	}
	_, want, _ := strings.Cut(b.Reference, "@")
	if !sha.MatchString(want) || m.Harbor.ref(id, want) != b.Reference {
		return nil, invalid
	}
	if state == "ready" && digest == want {
		return struct{}{}, nil
	}
	if state != "building" {
		return nil, conflict
	}
	got, err := m.Harbor.inspect(ctx, id, "build-"+id)
	if err != nil {
		return nil, err
	}
	if got.Digest != want {
		return nil, conflict
	}
	result, err := m.db.ExecContext(ctx, "UPDATE images SET state='ready',digest=?,last_used_at=? WHERE id=? AND state='building'", want, m.now(), id)
	if err != nil {
		return nil, err
	}
	if n, _ := result.RowsAffected(); n != 1 {
		return nil, conflict
	}
	return struct{}{}, nil
}
