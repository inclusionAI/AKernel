package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os/exec"
	"path/filepath"
	"sync"
	"time"
)

type policy struct {
	Driver    string
	Storage   map[string]string `json:"storage_ids"`
	Idle      int64             `json:"min_idle_seconds"`
	High      int64             `json:"high_watermark_percent"`
	Low       int64             `json:"low_watermark_percent"`
	Poll      int64             `json:"poll_seconds"`
	MaxAge    int64             `json:"max_sample_age_seconds"`
	Drain     int64             `json:"drain_seconds"`
	MaxBuilds int               `json:"max_in_flight_builds"`
	Rotation  int64             `json:"rotation_interval_seconds"`
	Timeout   int64             `json:"driver_timeout_seconds"`
}

func (p policy) validate() error {
	if !filepath.IsAbs(p.Driver) || len(p.Storage) != 2 {
		return errors.New("configure a maintenance driver and two volumes")
	}
	var prev string
	for _, v := range p.Storage {
		if v == prev || v == "" {
			return errors.New("use independent volumes")
		}
		prev = v
	}
	if p.Low < 1 || p.Low >= p.High || p.High >= 100 || p.Idle <= 0 ||
		p.Poll <= 0 || p.MaxAge <= p.Poll || p.Drain <= 0 ||
		p.MaxBuilds <= 0 || p.Rotation < 0 || p.Timeout <= 0 {
		return errors.New("invalid capacity settings")
	}
	return nil
}

func (m *manager) command(ctx context.Context, action, slot string, input []byte) ([]byte, error) {
	p := m.Capacity
	timeout := p.Timeout
	if action == "measure" {
		timeout = min(p.MaxAge, 10)
	}
	ctx, cancel := context.WithTimeout(ctx, time.Duration(timeout)*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, p.Driver, action, slot, p.Storage[slot])
	cmd.Stdin = bytes.NewReader(input)
	return cmd.Output()
}

type measurement struct {
	Storage  string `json:"storage_id"`
	Total    int64  `json:"total_bytes"`
	Free     *int64 `json:"available_bytes"`
	Writable *bool  `json:"writable"`
}

// Serialize only inspections of the same slot. Sampling remains independent
// of the worker running a potentially long fence or physical GC.
func (m *manager) measure(ctx context.Context, slot string) (bool, error) {
	r := m.Registries[slot]
	r.probe.Lock()
	defer r.probe.Unlock()
	p := m.Capacity
	now := m.now()
	data, err := m.driver(ctx, "measure", slot, nil)
	var s measurement
	if err == nil && (json.Unmarshal(data, &s) != nil || s.Storage != p.Storage[slot] || s.Total <= 0 || s.Free == nil || *s.Free < 0 || *s.Free > s.Total || s.Writable == nil) {
		err = fmt.Errorf("invalid volume sample for %s", slot)
	}
	if err != nil {
		_, dbErr := m.db.Exec("UPDATE volumes SET sampled=0 WHERE name=?", slot)
		return false, errors.Join(err, dbErr)
	}
	used := 100 * float64(s.Total-*s.Free) / float64(s.Total)
	_, err = m.db.Exec(`UPDATE volumes SET sampled=?,writable=?,blocked=(? >= ? OR (blocked AND ? > ?)) WHERE name=?`,
		now, *s.Writable, used, p.High, used, p.Low, slot)
	return *s.Writable, err
}

func (m *manager) maintain(ctx context.Context) {
	var wg sync.WaitGroup
	for slot := range m.Registries {
		wg.Go(func() {
			for {
				if _, err := m.measure(ctx, slot); err != nil {
					log.Printf("sample %s: %v", slot, err)
				}
				select {
				case <-ctx.Done():
					return
				case <-time.After(time.Duration(m.Capacity.Poll) * time.Second):
				}
			}
		})
	}
	for {
		if err := m.cycle(ctx); err != nil {
			log.Printf("maintenance: %v", err)
		}
		select {
		case <-ctx.Done():
			wg.Wait()
			return
		case <-time.After(time.Duration(m.Capacity.Poll) * time.Second):
		}
	}
}

type volume struct {
	name, state              string
	fresh, blocked, writable bool
	maintained, until        int64
	builds                   int
	newest                   int64
}

func (v *volume) available() bool { return v != nil && v.fresh && v.writable && !v.blocked }

// Choose the oldest pressured volume, alternating when both stay full.
// Ordinary rotation only reconciles abandoned builds and unlinked data.
func (m *manager) schedule() (volume, error) {
	tx, err := m.db.Begin()
	if err != nil {
		return volume{}, err
	}
	defer tx.Rollback()
	p, now := m.Capacity, m.now()
	rows, err := tx.Query(`SELECT name,state,sampled BETWEEN ? AND ?,blocked,writable,maintained,drain_until,
   (SELECT count(*) FROM images WHERE slot=name AND state='building'),
   COALESCE((SELECT max(last_used_at) FROM images WHERE slot=name AND state='building'),0)
   FROM volumes ORDER BY maintained,state DESC`, now-p.MaxAge, now)
	if err != nil {
		return volume{}, err
	}
	defer rows.Close()
	var active, ready, retire, restore *volume
	for rows.Next() {
		v := new(volume)
		if err = rows.Scan(&v.name, &v.state, &v.fresh, &v.blocked, &v.writable, &v.maintained, &v.until, &v.builds, &v.newest); err != nil {
			return volume{}, err
		}
		switch v.state {
		case "draining", "sealed":
			return *v, nil
		case "restoring":
			if restore == nil {
				restore = v
			}
			continue
		case "active":
			active = v
		case "ready":
			if v.available() {
				ready = v
			}
		}
		if retire == nil && v.fresh && v.blocked && (v.until == 0 || now >= v.until) {
			retire = v
		}
	}
	if err = rows.Err(); err != nil {
		return volume{}, err
	}
	if retire == nil && active != nil && active.fresh && ready != nil {
		periodic := p.Rotation > 0 && now-active.maintained >= p.Rotation
		stalled := active.builds >= p.MaxBuilds && now-active.newest >= p.Drain
		if periodic || stalled {
			retire = active
		}
	}
	if retire != nil {
		retire.state = "draining"
		retire.until = now + p.Drain
		if _, err = tx.Exec("UPDATE volumes SET state='draining',drain_until=?,pressure=blocked WHERE name=?", retire.until, retire.name); err != nil {
			return volume{}, err
		}
	}
	if ready != nil && (active == nil || retire == active || active.fresh && !active.available()) {
		if _, err = tx.Exec("UPDATE volumes SET state='ready' WHERE state='active'"); err != nil {
			return volume{}, err
		}
		if _, err = tx.Exec("UPDATE volumes SET state='active',maintained=? WHERE name=?", now, ready.name); err != nil {
			return volume{}, err
		}
	}
	if retire != nil {
		return *retire, tx.Commit()
	}
	if restore != nil {
		// Move a retry to the back so one unavailable volume cannot
		// indefinitely prevent the other from returning to service.
		if _, err = tx.Exec("UPDATE volumes SET maintained=? WHERE name=?", now, restore.name); err != nil {
			return volume{}, err
		}
		return *restore, tx.Commit()
	}
	return volume{}, tx.Commit()
}

func (m *manager) cycle(ctx context.Context) error {
	v, err := m.schedule()
	if err != nil || v.name == "" {
		return err
	}
	slot := v.name
	if v.state == "draining" {
		if v.builds > 0 && m.now() < v.until {
			return nil
		}
		writable, err := m.measure(ctx, slot)
		if err != nil {
			return err
		}
		if writable {
			if err = m.evict(ctx, slot); err != nil {
				return err
			}
		}
		// No new commits past this durable boundary, including after a restart.
		if _, err = m.db.Exec("UPDATE volumes SET state='sealed' WHERE name=?", slot); err != nil {
			return err
		}
		v.state = "sealed"
	}
	if v.state == "sealed" {
		if _, err = m.driver(ctx, "fence", slot, nil); err != nil {
			return err
		}
		writable, err := m.measure(ctx, slot)
		if err != nil {
			return err
		}
		if writable {
			return errors.New("registry still writable after fence")
		}
		if err = m.collect(ctx, slot); err != nil {
			return err
		}
		if _, err = m.db.Exec("UPDATE volumes SET state='restoring' WHERE name=?", slot); err != nil {
			return err
		}
	}
	if _, err = m.driver(ctx, "restore", slot, nil); err != nil {
		return err
	}
	writable, err := m.measure(ctx, slot)
	if err != nil {
		return err
	}
	if !writable {
		return errors.New("registry still fenced after restore")
	}
	now := m.now()
	_, err = m.db.Exec(`UPDATE volumes SET state=CASE WHEN NOT blocked AND NOT EXISTS
 (SELECT 1 FROM volumes WHERE state='active') THEN 'active' ELSE 'ready' END,
 maintained=?,drain_until=CASE WHEN blocked THEN ? ELSE 0 END,pressure=0 WHERE name=?`, now, now+300, slot)
	return err
}
