package main

import (
	"context"
	"encoding/json"
	"strings"
	"time"
)

type event struct {
	Action    string
	Timestamp string
	Request   struct{ UserAgent string }
	Target    struct{ Repository string }
}
type access struct{ slot, id string }
type batch struct {
	hits map[access]int64
	done chan struct{}
	err  error
}

// Group concurrent requests into one durable write. A successful webhook
// response means SQLite has committed the read, even if the process exits.
func (m *manager) events(ctx context.Context, body []byte) (any, error) {
	var envelope struct{ Events []event }
	if json.Unmarshal(body, &envelope) != nil || envelope.Events == nil {
		return nil, invalid
	}
	hits := map[access]int64{}
	now := m.now()
	window := min(m.Capacity.Idle, int64(60))
	for _, e := range envelope.Events {
		if e.Action != "pull" || e.Request.UserAgent == collector {
			continue
		}
		for slot, r := range m.Registries {
			id, ok := strings.CutPrefix(e.Target.Repository, r.Prefix+"/")
			if !ok {
				continue
			}
			id, ok = strings.CutSuffix(id, "/service-0")
			if !ok || !identity.MatchString(id) {
				continue
			}
			t, err := time.Parse(time.RFC3339Nano, e.Timestamp)
			if err != nil {
				return nil, invalid
			}
			// Round up, never shorten the idle grace or regress on late delivery.
			at := (min(t.Unix(), now) + window - 1) / window * window
			k := access{slot, id}
			hits[k] = max(hits[k], at)
		}
	}
	if len(hits) == 0 {
		return struct{}{}, nil
	}
	m.mu.Lock()
	b := m.pending
	if b == nil {
		b = &batch{hits: hits, done: make(chan struct{})}
		m.pending = b
		if !m.flushing {
			m.flushing = true
			go m.flush()
		}
	} else {
		for k, v := range hits {
			b.hits[k] = max(b.hits[k], v)
		}
	}
	m.mu.Unlock()
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-b.done:
		return struct{}{}, b.err
	}
}

// Start the first transaction immediately. Events arriving during a
// write share the next transaction without a fixed batching delay.
func (m *manager) flush() {
	for {
		m.mu.Lock()
		b := m.pending
		if b == nil {
			m.flushing = false
			m.mu.Unlock()
			return
		}
		m.pending = nil
		m.mu.Unlock()
		b.err = m.touch(b.hits)
		close(b.done)
	}
}

func (m *manager) touch(hits map[access]int64) error {
	tx, err := m.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	stmt, err := tx.Prepare(`UPDATE images SET last_used_at=? WHERE id=? AND slot=? AND state='ready' AND last_used_at<?`)
	if err != nil {
		return err
	}
	defer stmt.Close()
	for k, at := range hits {
		if _, err = stmt.Exec(at, k.id, k.slot, at); err != nil {
			return err
		}
	}
	return tx.Commit()
}
