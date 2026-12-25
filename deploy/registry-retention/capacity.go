package main

import (
	"context"
	"database/sql"
	"errors"
	"log"
	"net/http"
	"time"
)

type policy struct {
	Idle         int64 `json:"min_idle_seconds"`
	High         int64 `json:"high_watermark_percent"`
	Low          int64 `json:"low_watermark_percent"`
	Poll         int64 `json:"poll_seconds"`
	BuildTimeout int64 `json:"build_timeout_seconds"`
	MaxBuilds    int   `json:"max_in_flight_builds"`
}

func (p policy) validate() error {
	if p.Low < 1 || p.Low >= p.High || p.High > 100 || p.Idle <= 0 || p.Poll <= 0 || p.BuildTimeout <= 0 || p.MaxBuilds <= 0 {
		return errors.New("invalid capacity settings")
	}
	return nil
}

func (m *manager) maintain(ctx context.Context) {
	tick := time.NewTicker(time.Duration(m.Capacity.Poll) * time.Second)
	defer tick.Stop()
	for {
		if err := m.cycle(ctx); err != nil && ctx.Err() == nil {
			log.Printf("Harbor maintenance: %v", err)
		}
		select {
		case <-ctx.Done():
			return
		case <-tick.C:
		}
	}
}

// A failed build can leave a published tag. A restart can interrupt a
// DELETE after Harbor accepted it but before the ledger was updated.
func (m *manager) reconcile(ctx context.Context) error {
	if _, err := m.db.ExecContext(ctx, "UPDATE images SET state='abandoned',cache_key=NULL WHERE state='building' AND last_used_at<=?", m.now()-m.Capacity.BuildTimeout); err != nil {
		return err
	}
	rows, err := m.db.QueryContext(ctx, "SELECT id,state,digest FROM images WHERE state IN ('abandoned','deleting') LIMIT 64")
	if err != nil {
		return err
	}
	type pending struct{ id, state, digest string }
	var list []pending
	defer rows.Close()
	for rows.Next() {
		var i pending
		if err = rows.Scan(&i.id, &i.state, &i.digest); err != nil {
			return err
		}
		list = append(list, i)
	}
	if err = rows.Err(); err != nil {
		return err
	}
	for _, i := range list {
		ref := i.digest
		if i.state == "abandoned" {
			ref = "build-" + i.id
		}
		a, e := m.Harbor.inspect(ctx, i.id, ref)
		switch {
		case errors.Is(e, missing):
			_, err = m.db.ExecContext(ctx, "DELETE FROM images WHERE id=?", i.id)
		case e != nil:
			return e
		default:
			_, err = m.db.ExecContext(ctx, "UPDATE images SET state='ready',digest=?,last_used_at=max(last_used_at,?) WHERE id=?", a.Digest, a.PullTime.Unix(), i.id)
		}
		if err != nil {
			return err
		}
	}
	return nil
}

// Harbor may keep reporting the same quota after successful deletes.
// Bound a batch by artifact bytes, even across restarts. Shared layers
// make this a conservative estimate until Harbor reports a new usage.
func (m *manager) budget(ctx context.Context) (int64, int64, error) {
	q, err := m.Harbor.usage(ctx)
	if err != nil {
		return 0, 0, err
	}
	high := int64(float64(q.limit) * float64(m.Capacity.High) / 100)
	low := int64(float64(q.limit) * float64(m.Capacity.Low) / 100)
	if q.used >= high {
		m.pressure = true
	}
	if q.used <= low {
		m.pressure = false
	}
	var reported, removed int64
	if err = m.db.QueryRowContext(ctx, "SELECT reported,removed FROM cache").Scan(&reported, &removed); err != nil {
		return 0, 0, err
	}
	if reported != q.used && removed > 0 {
		if _, err = m.db.ExecContext(ctx, "UPDATE cache SET removed=0"); err != nil {
			return 0, 0, err
		}
		removed = 0
	}
	if !m.pressure {
		return 0, 0, nil
	}
	return q.used, q.used - low - removed, nil
}

func (m *manager) recordDelete(ctx context.Context, id string, reported, size int64) error {
	tx, err := m.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if _, err = tx.Exec("UPDATE cache SET reported=?,removed=removed+?", reported, size); err != nil {
		return err
	}
	if _, err = tx.Exec("DELETE FROM images WHERE id=?", id); err != nil {
		return err
	}
	return tx.Commit()
}

// Check Harbor only under pressure. The oldest local timestamp is a lower
// bound: a newer manifest pull moves that candidate back in the queue.
func (m *manager) cycle(ctx context.Context) error {
	if err := m.reconcile(ctx); err != nil {
		return err
	}
	p := m.Capacity
	_, remaining, err := m.budget(ctx)
	if err != nil || remaining <= 0 {
		return err
	}
	for n := 0; n < 256; n++ {
		var id, digest string
		var last int64
		err = m.db.QueryRowContext(ctx, `SELECT id,digest,last_used_at FROM images
   WHERE state='ready' AND last_used_at<=? AND retry_at<=?
   ORDER BY last_used_at LIMIT 1`, m.now()-p.Idle, m.now()).Scan(&id, &digest, &last)
		if errors.Is(err, sql.ErrNoRows) {
			return nil
		}
		if err != nil {
			return err
		}
		a, err := m.Harbor.inspect(ctx, id, digest)
		switch {
		case errors.Is(err, missing):
			_, err = m.db.ExecContext(ctx, "DELETE FROM images WHERE id=? AND last_used_at=?", id, last)
		case err != nil:
			return err
		case a.Digest != digest || a.Size <= 0 || len(a.Tags) != 1 || a.Tags[0].Name != "build-"+id || a.Tags[0].Immutable:
			_, err = m.db.ExecContext(ctx, "UPDATE images SET retry_at=? WHERE id=?", m.now()+3600, id)
		case a.PullTime.Unix() > last:
			_, err = m.db.ExecContext(ctx, "UPDATE images SET last_used_at=max(last_used_at,?) WHERE id=?", a.PullTime.Unix(), id)
		default:
			// Capacity and cache hits may change while the metadata request is in flight.
			before, budget, e := m.budget(ctx)
			if e != nil || budget <= 0 {
				return e
			}
			result, e := m.db.ExecContext(ctx, "UPDATE images SET state='deleting' WHERE id=? AND state='ready' AND last_used_at=?", id, last)
			if e != nil {
				return e
			}
			if changed, _ := result.RowsAffected(); changed == 0 {
				continue
			}
			e = m.Harbor.call(ctx, http.MethodDelete, artifactPath(id, digest), nil)
			if e != nil && !errors.Is(e, missing) {
				return e
			}
			if e = m.recordDelete(ctx, id, before, a.Size); e != nil {
				return e
			}
			if budget <= a.Size {
				return nil
			}
		}
		if err != nil {
			return err
		}
	}
	return nil
}
