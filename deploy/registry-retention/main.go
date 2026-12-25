// Registry manager for shared build outputs. One process owns a pair of
// volumes. Neither sandbox lifetimes nor the source of a build affect GC.
package main

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

type config struct {
	Tenant       string
	Initial      string `json:"initial_slot"`
	BuilderToken string `json:"build_token_file"`
	EventsToken  string `json:"registry_events_token_file"`
	Registries   map[string]*registry
	Capacity     policy
}

func readConfig(path string) (config, error) {
	c := config{Initial: "a", Capacity: policy{
		High: 80, Low: 65, Idle: 86400, Poll: 10, MaxAge: 60,
		Drain: 1800, MaxBuilds: 16, Rotation: 21600, Timeout: 3600,
	}}
	f, err := os.Open(path)
	if err != nil {
		return c, err
	}
	defer f.Close()
	d := json.NewDecoder(f)
	d.DisallowUnknownFields()
	if err = d.Decode(&c); err != nil {
		return c, err
	}
	if d.Decode(new(any)) != io.EOF {
		return c, errors.New("expected one configuration object")
	}
	if c.Tenant == "" || len(c.Registries) != 2 || c.Registries[c.Initial] == nil {
		return c, errors.New("configure a tenant, two registries and an initial slot")
	}
	if err = c.Capacity.validate(); err != nil {
		return c, err
	}
	var first *registry
	for name, r := range c.Registries {
		if name == "" || r == nil || c.Capacity.Storage[name] == "" {
			return c, errors.New("missing registry or storage identity")
		}
		if err = r.init(); err != nil {
			return c, fmt.Errorf("registry %s: %w", name, err)
		}
		if first != nil && (first.host == r.host || first.Profile == r.Profile) {
			return c, errors.New("use distinct Registry endpoints and profiles")
		}
		first = r
	}
	return c, nil
}

func token(path string) (string, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return "", err
	}
	t := strings.TrimSpace(string(data))
	if t == "" || strings.ContainsAny(t, " \r\n\t") {
		return "", errors.New("invalid token file")
	}
	return "Bearer " + t, nil
}

var (
	invalid  = errors.New("invalid build request")
	conflict = errors.New("build reservation conflict")
	busy     = errors.New("registry capacity unavailable")
)

func (m *manager) handler() (http.Handler, error) {
	builder, err := token(m.BuilderToken)
	if err != nil {
		return nil, err
	}
	events, err := token(m.EventsToken)
	if err != nil {
		return nil, err
	}
	if builder == events {
		return nil, errors.New("use separate builder and event credentials")
	}
	mux := http.NewServeMux()
	register := func(path, auth string, limit int64, fn func(context.Context, []byte) (any, error)) {
		mux.HandleFunc("POST /v1/"+path, func(w http.ResponseWriter, r *http.Request) {
			if subtle.ConstantTimeCompare([]byte(auth), []byte(r.Header.Get("Authorization"))) != 1 {
				http.Error(w, "unauthorized", 401)
				return
			}
			body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, limit))
			if err != nil {
				http.Error(w, "invalid JSON", 400)
				return
			}
			reply, err := fn(r.Context(), body)
			if err != nil {
				switch {
				case errors.Is(err, invalid):
					http.Error(w, invalid.Error(), 400)
				case errors.Is(err, conflict):
					http.Error(w, conflict.Error(), 409)
				case errors.Is(err, busy):
					http.Error(w, busy.Error(), 503)
				default:
					log.Printf("%s: %v", path, err)
					http.Error(w, "registry unavailable", 503)
				}
				return
			}
			w.Header().Set("Content-Type", "application/json")
			json.NewEncoder(w).Encode(reply)
		})
	}
	for _, prefix := range []string{"builds/", "dind/"} { // Also accept the previous Buildx adapter.
		register(prefix+"claim", builder, 8192, m.claim)
		register(prefix+"finish", builder, 8192, m.finish)
	}
	register("registry/events", events, 1<<20, m.events)
	return mux, nil
}

func run() error {
	if len(os.Args) > 1 && os.Args[1] == "cleanup" {
		return cleanup(os.Args[2:])
	}
	file := flag.String("config", "", "Registry configuration")
	database := flag.String("database", "", "SQLite ledger")
	listen := flag.String("listen", "127.0.0.1:8080", "HTTP listen address")
	cert := flag.String("tls-cert", "", "TLS certificate")
	key := flag.String("tls-key", "", "TLS key")
	flag.Parse()
	if *database == "" || flag.NArg() != 0 || (*cert == "") != (*key == "") {
		return errors.New("expected -config, -database and optionally both TLS flags")
	}
	c, err := readConfig(*file)
	if err != nil {
		return err
	}
	path, err := filepath.Abs(*database)
	if err != nil {
		return err
	}
	lock, err := os.OpenFile(path+".maintenance.lock", os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return err
	}
	defer lock.Close()
	if err = syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		return fmt.Errorf("ledger in use: %w", err)
	}
	m, err := openManager(c, path)
	if err != nil {
		return err
	}
	defer m.db.Close()
	h, err := m.handler()
	if err != nil {
		return err
	}
	ln, err := net.Listen("tcp", *listen)
	if err != nil {
		return err
	}
	defer ln.Close()
	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer cancel()
	srv := &http.Server{Handler: h, ReadTimeout: 15 * time.Second, WriteTimeout: 45 * time.Second, IdleTimeout: 60 * time.Second}
	done := make(chan error, 1)
	go func() {
		if *cert != "" {
			done <- srv.ServeTLS(ln, *cert, *key)
		} else {
			done <- srv.Serve(ln)
		}
	}()
	stopped := make(chan struct{})
	go func() { m.maintain(ctx); close(stopped) }()
	select {
	case <-ctx.Done():
		drain, stop := context.WithTimeout(context.Background(), 15*time.Second)
		defer stop()
		err = srv.Shutdown(drain)
		if err != nil {
			srv.Close()
		}
	case err = <-done:
		cancel()
	}
	<-stopped
	return err
}
func main() {
	if err := run(); err != nil {
		log.Fatal(err)
	}
}
