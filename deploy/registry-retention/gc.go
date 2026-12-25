package main

import (
	"context"
	"encoding/json"
	"errors"
	"log"
)

const batchSize = 256

type image struct {
	id, state, digest string
	used              int64
	work              []byte
}

func (m *manager) evict(ctx context.Context, slot string) error {
	now := m.now()
	rows, err := m.db.QueryContext(ctx, `SELECT id,state,digest,last_used_at,worklist FROM images
 WHERE slot=? AND retry_at<=? AND (state='deleting' OR
  (state='ready' AND last_used_at<=? AND EXISTS
    (SELECT 1 FROM volumes WHERE name=? AND state='draining' AND pressure AND blocked AND sampled BETWEEN ? AND ?)))
 ORDER BY state,last_used_at,id LIMIT ?`, slot, now, now-m.Capacity.Idle, slot, now-m.Capacity.MaxAge, now, batchSize)
	if err != nil {
		return err
	}
	defer rows.Close()
	var candidates []image
	for rows.Next() {
		var i image
		if err = rows.Scan(&i.id, &i.state, &i.digest, &i.used, &i.work); err != nil {
			return err
		}
		candidates = append(candidates, i)
	}
	if err = rows.Err(); err != nil {
		return err
	}
	for _, i := range candidates {
		if err = ctx.Err(); err != nil {
			return err
		}
		if err = m.reclaim(ctx, slot, i); err != nil {
			log.Printf("deferring image %s: %v", i.id, err)
			if _, err = m.db.ExecContext(ctx, "UPDATE images SET retry_at=? WHERE id=?", m.now()+60, i.id); err != nil {
				return err
			}
		}
	}
	return nil
}

func (m *manager) reclaim(ctx context.Context, slot string, i image) error {
	r := m.Registries[slot]
	var work []string
	if i.state == "deleting" {
		if err := json.Unmarshal(i.work, &work); err != nil {
			return err
		}
	} else {
		var err error
		work, err = r.worklist(ctx, i.id, i.digest)
		if err != nil {
			return err
		}
		// Registry I/O can outlive the sample or a concurrent pull. Check both
		// in the same write that makes this image unavailable to builders.
		now := m.now()
		data, _ := json.Marshal(work)
		result, err := m.db.ExecContext(ctx, `UPDATE images SET state='deleting',worklist=?,cache_key=NULL
    WHERE id=? AND state='ready' AND last_used_at=? AND last_used_at<=?
    AND EXISTS(SELECT 1 FROM volumes WHERE name=images.slot AND state='draining'
     AND pressure AND blocked AND writable AND sampled BETWEEN ? AND ?)`,
			data, i.id, i.used, now-m.Capacity.Idle, now-m.Capacity.MaxAge, now)
		if err != nil {
			return err
		}
		if n, _ := result.RowsAffected(); n == 0 {
			return nil
		}
	}
	for _, digest := range work {
		if err := r.remove(ctx, i.id, digest); err != nil {
			return err
		}
	}
	_, err := m.db.Exec("DELETE FROM images WHERE id=? AND state='deleting'", i.id)
	return err
}

// Reconcile incomplete pushes only after fencing. An interrupted finish
// may have published a complete tag. Give that image the same idle grace.
func (m *manager) collect(ctx context.Context, slot string) error {
	r := m.Registries[slot]
	rows, err := m.db.QueryContext(ctx, `SELECT id FROM images WHERE slot=? AND state IN ('building','unconfirmed')
 ORDER BY retry_at,last_used_at LIMIT ?`, slot, batchSize)
	if err != nil {
		return err
	}
	defer rows.Close()
	var pending []string
	for rows.Next() {
		var id string
		if err = rows.Scan(&id); err != nil {
			return err
		}
		pending = append(pending, id)
	}
	if err = rows.Err(); err != nil {
		return err
	}
	abandoned := map[string]string{}
	var paths []string
	for _, id := range pending {
		digest, err := r.resolve(ctx, id)
		if err != nil {
			return err
		}
		if digest != "" {
			if _, err = m.db.Exec("UPDATE images SET state='ready',digest=?,last_used_at=? WHERE id=?", digest, m.now(), id); err != nil {
				return err
			}
		} else {
			paths = append(paths, r.repo(id))
			abandoned[r.repo(id)] = id
			if _, err = m.db.Exec("UPDATE images SET state='unconfirmed',retry_at=?,cache_key=NULL WHERE id=?", m.now(), id); err != nil {
				return err
			}
		}
	}
	var data []byte
	if len(paths) > 0 {
		data, _ = json.Marshal(plan{paths})
	}
	out, err := m.driver(ctx, "gc", slot, data)
	if err != nil || len(paths) == 0 {
		return err
	}
	var ack receipt
	if json.Unmarshal(out, &ack) != nil || ack.Cleaned == nil {
		return errors.New("missing cleanup receipt")
	}
	tx, err := m.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	for _, path := range ack.Cleaned {
		id, ok := abandoned[path]
		if !ok {
			return errors.New("unexpected repository in cleanup receipt")
		}
		delete(abandoned, path)
		if _, err = tx.Exec("DELETE FROM images WHERE id=? AND state='unconfirmed'", id); err != nil {
			return err
		}
	}
	return tx.Commit()
}
