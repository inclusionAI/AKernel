package main

import (
	"context"
	"crypto/rand"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"regexp"
	"strings"
	"sync"
	"time"

	_ "github.com/mattn/go-sqlite3"
)

const schema = `
CREATE TABLE IF NOT EXISTS volumes (
 name TEXT PRIMARY KEY, tenant TEXT NOT NULL, origin TEXT NOT NULL, prefix TEXT NOT NULL,
 storage TEXT NOT NULL, profile TEXT NOT NULL, state TEXT NOT NULL, maintained INTEGER NOT NULL,
 sampled INTEGER NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0, writable INTEGER NOT NULL DEFAULT 0,
 drain_until INTEGER NOT NULL DEFAULT 0, pressure INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS one_writer ON volumes(state) WHERE state='active';
CREATE TABLE IF NOT EXISTS images (
 id TEXT PRIMARY KEY, slot TEXT NOT NULL REFERENCES volumes(name), cache_key TEXT UNIQUE,
 writer TEXT NOT NULL, state TEXT NOT NULL, last_used_at INTEGER NOT NULL,
 digest TEXT NOT NULL DEFAULT '', worklist TEXT, retry_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idle_images ON images(slot,state,last_used_at);
`

type manager struct {
	config
	db       *sql.DB
	now      func() int64
	driver   func(context.Context, string, string, []byte) ([]byte, error)
	mu       sync.Mutex
	pending  *batch
	flushing bool
}

func openManager(c config, path string) (*manager, error) {
	u := url.URL{Scheme: "file", Path: path, RawQuery: "_journal_mode=WAL&_busy_timeout=10000&_foreign_keys=on&_txlock=immediate&_synchronous=FULL"}
	db, err := sql.Open("sqlite3", u.String())
	if err != nil {
		return nil, err
	}
	// One local writer. Never hold a transaction across a network or driver call.
	db.SetMaxOpenConns(1)
	m := &manager{config: c, db: db, now: func() int64 { return time.Now().Unix() }}
	m.driver = m.command
	if err = m.init(); err != nil {
		db.Close()
		return nil, err
	}
	return m, nil
}

func (m *manager) init() error {
	tx, err := m.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if _, err = tx.Exec(schema); err != nil {
		return err
	}
	var count, legacy int
	if err = tx.QueryRow("SELECT COUNT(*) FROM volumes").Scan(&count); err != nil {
		return err
	}
	if count == 0 {
		if err = tx.QueryRow("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='publications'").Scan(&legacy); err != nil {
			return err
		}
		for name, r := range m.Registries {
			state := "ready"
			if name == m.Initial {
				state = "active"
			}
			if _, err = tx.Exec(`INSERT INTO volumes(name,tenant,origin,prefix,storage,profile,state,maintained)
   VALUES(?,?,?,?,?,?,?,?)`, name, m.Tenant, r.Origin, r.Prefix, m.Capacity.Storage[name], r.Profile, state, m.now()); err != nil {
				return err
			}
		}
		if legacy != 0 {
			if err = m.importLedger(tx); err != nil {
				return fmt.Errorf("previous image ledger: %w", err)
			}
		}
	}
	for name, r := range m.Registries {
		result, err := tx.Exec(`UPDATE volumes SET sampled=0 WHERE name=? AND tenant=? AND origin=? AND prefix=? AND storage=? AND profile=?`,
			name, m.Tenant, r.Origin, r.Prefix, m.Capacity.Storage[name], r.Profile)
		if err != nil {
			return err
		}
		if n, _ := result.RowsAffected(); n != 1 {
			return errors.New("registry or tenant differs from ledger")
		}
	}
	return tx.Commit()
}

// Import only a drained ledger. Keep the old tables untouched and never
// reinterpret an in-flight stop or checkpoint as an evictable cache entry.
func (m *manager) importLedger(tx *sql.Tx) error {
	var safe, sessions bool
	if err := tx.QueryRow("SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='dind_uses')").Scan(&sessions); err != nil {
		return err
	}
	if sessions {
		if err := tx.QueryRow("SELECT NOT EXISTS(SELECT 1 FROM dind_uses)").Scan(&safe); err != nil {
			return err
		}
		if !safe {
			return errors.New("drain legacy build sessions before upgrading")
		}
	}
	if err := tx.QueryRow(`SELECT EXISTS(SELECT 1 FROM ledger_owner WHERE tenant=?)
 AND (SELECT count(*) FROM slots s JOIN volumes v ON s.name=v.name AND s.origin=v.origin
  AND s.repository_prefix=v.prefix AND s.profile=v.profile AND s.state=v.state)=2
 AND NOT EXISTS(SELECT 1 FROM holds)
 AND NOT EXISTS(SELECT 1 FROM snapshot_sources)
 AND NOT EXISTS(SELECT 1 FROM publications WHERE state NOT IN ('published','deleted')
   AND NOT (state='abandoned' AND terminal_at IS NOT NULL))`, m.Tenant).Scan(&safe); err != nil {
		return err
	}
	if !safe {
		return errors.New("drain builds, maintenance and legacy holds and match tenant, active slot and registry settings before upgrading")
	}
	// Old publications may lack a last-use timestamp. Start a full grace
	// period for those rows. No TTL or opt-in flag survives the migration.
	_, err := tx.Exec(`INSERT INTO images(id,slot,cache_key,writer,state,last_used_at,digest)
 SELECT p.id,p.slot,b.cache_key,COALESCE(b.writer,''),'ready',COALESCE(p.last_used_at,?),
 substr(p.reference,instr(p.reference,'@')+1)
 FROM publications p LEFT JOIN dind_builds b ON p.id=b.publication WHERE p.state='published'`, m.now())
	if err != nil {
		return err
	}
	rows, err := tx.Query("SELECT i.id,i.slot,p.tag,p.reference,i.digest FROM images i JOIN publications p USING(id)")
	if err != nil {
		return err
	}
	defer rows.Close()
	for rows.Next() {
		var id, slot, tag, ref, digest string
		if err = rows.Scan(&id, &slot, &tag, &ref, &digest); err != nil {
			return err
		}
		r := m.Registries[slot]
		if r == nil || !identity.MatchString(id) || !sha.MatchString(digest) || tag != r.tag(id) || ref != r.ref(id, digest) {
			return errors.New("unexpected publication scope")
		}
	}
	return rows.Err()
}

var (
	identity = regexp.MustCompile("^[a-f0-9]{32}$")
	sha      = regexp.MustCompile("^sha256:[a-f0-9]{64}$")
)

type build struct {
	Writer, Key, Publication, Reference string
}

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
	p := m.Capacity
	var id, slot, state, digest string
	if b.Key != "" {
		var used int64
		err = tx.QueryRow("SELECT id,slot,state,digest,last_used_at FROM images WHERE cache_key=?", b.Key).Scan(&id, &slot, &state, &digest, &used)
		switch {
		case errors.Is(err, sql.ErrNoRows):
		case err != nil:
			return nil, err
		case state == "ready":
			r := m.Registries[slot]
			if _, err = tx.Exec("UPDATE images SET last_used_at=max(last_used_at,?) WHERE id=?", now, id); err != nil {
				return nil, err
			}
			return map[string]string{"tag": r.tag(id), "reference": r.ref(id, digest)}, tx.Commit()
		case state == "building" && used+p.Drain > now:
			return map[string]bool{"wait": true}, nil
		default:
			if _, err = tx.Exec("UPDATE images SET cache_key=NULL WHERE id=?", id); err != nil {
				return nil, err
			}
		}
	}
	err = tx.QueryRow(`SELECT name FROM volumes WHERE state='active' AND writable AND NOT blocked AND sampled BETWEEN ? AND ?
   AND (SELECT count(*) FROM images WHERE slot=name AND state='building')<?`, now-p.MaxAge, now, p.MaxBuilds).Scan(&slot)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, busy
	}
	if err != nil {
		return nil, err
	}
	var random [16]byte
	rand.Read(random[:])
	id = hex.EncodeToString(random[:])
	if _, err = tx.Exec(`INSERT INTO images (id,slot,cache_key,writer,state,last_used_at)
 VALUES(?,?,nullif(?,''),?,'building',?)`, id, slot, b.Key, b.Writer, now); err != nil {
		return nil, err
	}
	return map[string]string{"id": id, "tag": m.Registries[slot].tag(id)}, tx.Commit()
}

func (m *manager) finish(ctx context.Context, body []byte) (any, error) {
	var b build
	if json.Unmarshal(body, &b) != nil || !identity.MatchString(b.Writer) || !identity.MatchString(b.Publication) {
		return nil, invalid
	}
	id := b.Publication
	var slot, state, digest string
	err := m.db.QueryRowContext(ctx, "SELECT slot,state,digest FROM images WHERE id=? AND writer=?", id, b.Writer).Scan(&slot, &state, &digest)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, conflict
	}
	if err != nil {
		return nil, err
	}
	if b.Reference == "" {
		_, err = m.db.ExecContext(ctx, "UPDATE images SET state='unconfirmed',cache_key=NULL WHERE id=? AND state='building'", id)
		return struct{}{}, err
	}
	r := m.Registries[slot]
	_, want, _ := strings.Cut(b.Reference, "@")
	if !sha.MatchString(want) || r.ref(id, want) != b.Reference {
		return nil, invalid
	}
	if state == "ready" && digest == want {
		return struct{}{}, nil
	}
	if state != "building" {
		return nil, conflict
	}
	got, err := r.resolve(ctx, id)
	if err != nil {
		return nil, err
	}
	if got != want {
		return nil, conflict
	}
	result, err := m.db.ExecContext(ctx, `UPDATE images SET state='ready',digest=?,last_used_at=?
 WHERE id=? AND state='building' AND slot IN (SELECT name FROM volumes WHERE state IN ('active','draining'))`, want, m.now(), id)
	if err != nil {
		return nil, err
	}
	if n, _ := result.RowsAffected(); n != 1 {
		return nil, conflict
	}
	return struct{}{}, nil
}
