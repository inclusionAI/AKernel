// The public Engine socket admits only operations implemented by the managed
// runtime or ordinary operations on already prepared containers and volumes.
package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"os/exec"
	"os/user"
	"path"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/distribution/reference"
	"golang.org/x/sync/singleflight"
	"golang.org/x/sys/unix"
)

const privateEngine = "/run/akernel-image-bridge/docker.sock"

var engineVersion = regexp.MustCompile(`^/v[0-9]+\.[0-9]+/`)
var containerOp = regexp.MustCompile(`^/containers/[^/]+/(start|stop|restart|kill|pause|unpause|wait|resize|rename|update|exec|attach|archive)$`)
var execOp = regexp.MustCompile(`^/exec/[^/]+/(start|resize)$`)
var networkOp = regexp.MustCompile(`^/networks/[^/]+/(connect|disconnect)$`)
var imageTagOp = regexp.MustCompile(`^/images/.+/tag$`)

type engineResult struct {
	Image string   `json:"image"`
	ID    string   `json:"id"`
	Names []string `json:"names"`
}

type engineOperation func(context.Context, string, url.Values, io.Reader) (engineResult, error)

type engineError struct {
	code   int
	detail string
}

func (e engineError) Error() string { return e.detail }
func engineReply(w http.ResponseWriter, status int, value any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(value)
}

func runEngineOperation(ctx context.Context, op string, q url.Values, body io.Reader) (engineResult, error) {
	var result engineResult
	query, err := json.Marshal(q)
	if err != nil {
		return result, err
	}
	// Once a commit starts, its cleanup must be able to unpause the container
	// even when the client leaves. Each guest subprocess has its own timeout.
	if op == "commit" {
		ctx = context.WithoutCancel(ctx)
	}
	cmd := exec.CommandContext(ctx, "python3", "/usr/lib/akernel/managed_images.py", op, string(query))
	cmd.Stdin = body
	cmd.Env = append(os.Environ(), "DOCKER_HOST=unix://"+privateEngine)
	out, err := cmd.Output()
	if err != nil {
		var failure *exec.ExitError
		if errors.As(err, &failure) {
			switch failure.ExitCode() {
			case 44:
				return result, engineError{404, "No such image: " + q.Get("name")}
			case 41:
				return result, engineError{401, "Managed collection authorization failed"}
			case 51:
				return result, engineError{502, "Image Manager could not prepare the immutable artifact"}
			case 52:
				return result, engineError{502, "Registry could not resolve the requested image"}
			case 53:
				return result, engineError{502, "Failed to copy image into the session Registry"}
			case 54:
				return result, engineError{502, "Remote BuildKit did not publish the requested image"}
			case 55:
				return result, engineError{502, "Guest image registration or runtime operation failed"}
			case 40:
				return result, engineError{400, "Unsupported managed image request"}
			case 43:
				return result, engineError{403, "Image outside the configured pull scope"}
			case 49:
				return result, engineError{409, "Image identity does not match its mounted snapshot"}
			}
		}
		return result, fmt.Errorf("managed image %s failed; inspect runtime logs", op)
	}
	err = json.Unmarshal(out, &result)
	return result, err
}

func pullName(q url.Values) (string, error) {
	name := q.Get("fromImage")
	tag := q.Get("tag")
	if name == "" {
		return "", errors.New("fromImage is required")
	}
	n, err := reference.ParseNormalizedNamed(name)
	if err != nil {
		return "", err
	}
	if tag != "" {
		if !reference.IsNameOnly(n) {
			return "", errors.New("conflicting tag or digest")
		}
		if strings.HasPrefix(tag, "sha256:") {
			name += "@" + tag
		} else {
			name += ":" + tag
		}
		n, err = reference.ParseNormalizedNamed(name)
		if err != nil {
			return "", err
		}
	} else if reference.IsNameOnly(n) {
		return "", errors.New("pulling all tags is unsupported; select a tag")
	}
	canonical, err := reference.ParseDockerRef(n.String())
	if err != nil {
		return "", err
	}
	return canonical.String(), nil
}

func passEngine(method, p string) bool {
	switch method {
	case "HEAD", "GET":
		return p == "/_ping" || p == "/info" || p == "/version" || p == "/events" ||
			strings.HasPrefix(p, "/containers/") || strings.HasPrefix(p, "/exec/") ||
			(strings.HasPrefix(p, "/images/") && p != "/images/search") || strings.HasPrefix(p, "/networks/") ||
			strings.HasPrefix(p, "/volumes/") || p == "/networks" || p == "/volumes" || p == "/system/df"
	case "POST":
		return containerOp.MatchString(p) || execOp.MatchString(p) || networkOp.MatchString(p) ||
			imageTagOp.MatchString(p) || p == "/networks/create" || p == "/volumes/create" ||
			p == "/containers/prune" || p == "/networks/prune" || p == "/volumes/prune"
	case "PUT":
		return strings.HasPrefix(p, "/containers/") && strings.HasSuffix(p, "/archive")
	case "DELETE":
		return strings.HasPrefix(p, "/containers/") || strings.HasPrefix(p, "/images/") ||
			strings.HasPrefix(p, "/volumes/") || strings.HasPrefix(p, "/networks/")
	}
	return false
}

func engineHandler(backend http.Handler, operation engineOperation) http.Handler {
	// Serialize registration and tag replacement within this guest. Container
	// creation is rewritten to its immutable artifact before releasing the lock.
	lock := make(chan struct{}, 1)
	var pulls singleflight.Group
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fail := func(code int, msg string) { engineReply(w, code, map[string]string{"message": msg}) }
		p := engineVersion.ReplaceAllString(r.URL.Path, "/")
		if r.URL.IsAbs() || path.Clean(r.URL.Path) != r.URL.Path || path.Clean(p) != p || !strings.HasPrefix(p, "/") {
			fail(400, "Invalid Engine path")
			return
		}
		if u := r.Header.Get("Upgrade"); u != "" && !(strings.EqualFold(u, "tcp") && r.Method == "POST" && rawEnginePath(p)) &&
			!(strings.EqualFold(u, "websocket") && r.Method == "GET" && strings.HasSuffix(p, "/attach/ws")) {
			fail(403, "Unsupported protocol upgrade")
			return
		}
		q, err := url.ParseQuery(r.URL.RawQuery)
		if err != nil {
			fail(400, "Invalid Engine query")
			return
		}
		if r.Method != "POST" || (p != "/containers/create" && p != "/images/create" && p != "/images/load" && p != "/build" && p != "/commit") {
			if passEngine(r.Method, p) {
				backend.ServeHTTP(w, r)
			} else {
				fail(403, "Operation unavailable on the managed Engine")
			}
			return
		}
		for k, vs := range q {
			if len(vs) != 1 && !(k == "t" && p == "/build") {
				fail(400, "Duplicate Engine option")
				return
			}
		}
		if v := q.Get("platform"); v != "" && v != "linux/amd64" {
			fail(400, "Managed images require linux/amd64")
			return
		}
		// A verified create pins its backend reference and can proceed while
		// another client publishes or refreshes a different tag.
		if p != "/containers/create" && p != "/images/create" {
			select {
			case lock <- struct{}{}:
			case <-r.Context().Done():
				return
			}
			defer func() { <-lock }()
		}
		var op string
		var create map[string]json.RawMessage
		var body io.Reader
		switch p {
		case "/images/create":
			for k := range q {
				if k != "fromImage" && k != "tag" && k != "platform" {
					fail(400, "Unsupported pull option")
					return
				}
			}
			n, err := pullName(q)
			if err != nil {
				fail(400, "Invalid image pull reference")
				return
			}
			q = url.Values{"name": {n}}
			op = "pull"
		case "/containers/create":
			dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4<<20))
			var name string
			if dec.Decode(&create) != nil || dec.Decode(new(any)) != io.EOF || json.Unmarshal(create["Image"], &name) != nil || name == "" {
				fail(400, "Invalid container creation request")
				return
			}
			for k := range create {
				if k != "Image" && strings.EqualFold(k, "Image") {
					fail(400, "Ambiguous image field")
					return
				}
			}
			var host struct{ Mounts []struct{ Type string } }
			for k, v := range create {
				if strings.EqualFold(k, "HostConfig") {
					if json.Unmarshal(v, &host) != nil {
						fail(400, "Invalid host configuration")
						return
					}
					for _, m := range host.Mounts {
						if strings.EqualFold(m.Type, "image") {
							fail(400, "Image-backed volume mounts are unsupported")
							return
						}
					}
				}
			}
			if strings.Contains(name, "@") {
				ref, err := reference.ParseDockerRef(name)
				if err != nil {
					fail(400, "Invalid image digest reference")
					return
				}
				name = ref.String()
			}
			q = url.Values{"name": {name}}
			op = "verify"
		case "/images/load":
			op = "load"
			body = r.Body
		case "/build":
			op = "build"
			body = r.Body
		case "/commit":
			op = "commit"
			body = r.Body
		}
		var res engineResult
		streaming := false
		if op == "pull" {
			// Separate callers share only an overlapping resolve/prepare. A
			// later explicit pull must resolve a movable tag afresh.
			ch := pulls.DoChan(q.Get("name"), func() (any, error) {
				lock <- struct{}{}
				defer func() { <-lock }()
				return operation(context.WithoutCancel(r.Context()), op, q, nil)
			})
			timer := time.NewTimer(time.Second)
			defer timer.Stop()
			select {
			case v := <-ch:
				res, _ = v.Val.(engineResult)
				err = v.Err
			case <-r.Context().Done():
				return
			case <-timer.C:
				streaming = true
				engineReply(w, 200, map[string]string{"status": "Preparing managed image"})
				_ = http.NewResponseController(w).Flush()
				select {
				case v := <-ch:
					res, _ = v.Val.(engineResult)
					err = v.Err
				case <-r.Context().Done():
					return
				}
			}
		} else {
			res, err = operation(r.Context(), op, q, body)
		}
		if err != nil {
			var e engineError
			if !errors.As(err, &e) {
				e = engineError{502, "Managed " + op + " failed"}
			}
			if streaming {
				_ = json.NewEncoder(w).Encode(map[string]any{"error": e.detail,
					"errorDetail": map[string]string{"message": e.detail}})
			} else {
				fail(e.code, e.detail)
			}
			return
		}
		switch op {
		case "verify":
			create["Image"], _ = json.Marshal(res.Image)
			data, _ := json.Marshal(create)
			r.Body = io.NopCloser(bytes.NewReader(data))
			r.ContentLength = int64(len(data))
			r.TransferEncoding = nil
			backend.ServeHTTP(w, r)
		case "commit":
			engineReply(w, 201, map[string]string{"Id": res.ID})
		case "build":
			w.Header().Set("Content-Type", "application/json")
			enc := json.NewEncoder(w)
			message := "Successfully built " + res.ID
			if q.Get("q") == "1" || q.Get("q") == "true" {
				message = res.ID
			}
			_ = enc.Encode(map[string]string{"stream": message + "\n"})
			_ = enc.Encode(map[string]any{"aux": map[string]string{"ID": res.ID}})
		case "load":
			w.Header().Set("Content-Type", "application/json")
			if len(res.Names) == 0 {
				_ = json.NewEncoder(w).Encode(map[string]string{"stream": "Loaded image ID: " + res.ID + "\n"})
			}
			for _, n := range res.Names {
				_ = json.NewEncoder(w).Encode(map[string]string{"stream": "Loaded image: " + n + "\n"})
			}
		case "pull":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]string{"status": "Prepared mounted image " + res.Image})
		}
	})
}

func rawEnginePath(p string) bool {
	return strings.HasPrefix(p, "/containers/") && strings.HasSuffix(p, "/attach") ||
		strings.HasPrefix(p, "/exec/") && strings.HasSuffix(p, "/start")
}

type engineClientKey struct{}

func engineConnContext(ctx context.Context, conn net.Conn) context.Context {
	return context.WithValue(ctx, engineClientKey{}, conn)
}

// net/http cancels requests on a Unix peer's CloseWrite as well as on full
// disconnect. An attach client may legitimately finish stdin before the
// daemon sends its headers. POLLHUP distinguishes the full disconnect.
func engineClientGone(ctx context.Context) bool {
	client, ok := ctx.Value(engineClientKey{}).(*net.UnixConn)
	if !ok {
		return true
	}
	raw, err := client.SyscallConn()
	if err != nil {
		return true
	}
	gone := true
	err = raw.Control(func(fd uintptr) {
		fds := []unix.PollFd{{Fd: int32(fd), Events: unix.POLLHUP}}
		_, err := unix.Poll(fds, 0)
		gone = err != nil || fds[0].Revents&(unix.POLLHUP|unix.POLLERR|unix.POLLNVAL) != 0
	})
	return err != nil || gone
}

// Docker attach/exec can switch to its raw stream with either HTTP 101 or
// legacy HTTP 200. Keep buffered stdin and propagate the client's half-close.
// Wait for the daemon's response before relaying any post-request bytes.
func rawEngine(w http.ResponseWriter, r *http.Request, socket string) {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(r.Context()), 30*time.Second)
	defer cancel()
	stop := context.AfterFunc(r.Context(), func() {
		if engineClientGone(r.Context()) {
			cancel()
		}
	})
	defer stop()
	conn, err := (&net.Dialer{}).DialContext(ctx, "unix", socket)
	if err != nil {
		http.Error(w, "Engine unavailable", 502)
		return
	}
	back := conn.(*net.UnixConn)
	defer back.Close()
	stopClose := context.AfterFunc(ctx, func() { _ = back.Close() })
	defer stopClose()
	if r.Header.Get("Upgrade") == "" {
		r.Close = true
	}
	if err = r.Write(back); err != nil {
		http.Error(w, "Engine request failed", 502)
		return
	}
	reader := bufio.NewReader(back)
	resp, err := http.ReadResponse(reader, r)
	if err != nil {
		http.Error(w, "Engine response failed", 502)
		return
	}
	raw := resp.StatusCode == 101 && strings.EqualFold(resp.Header.Get("Upgrade"), "tcp") ||
		resp.StatusCode == 200 && strings.HasPrefix(resp.Header.Get("Content-Type"), "application/vnd.docker.") &&
			resp.ContentLength < 0 && len(resp.TransferEncoding) == 0
	if !raw {
		defer resp.Body.Close()
		for k, vs := range resp.Header {
			for _, v := range vs {
				w.Header().Add(k, v)
			}
		}
		w.WriteHeader(resp.StatusCode)
		_, _ = io.Copy(w, resp.Body)
		return
	}
	if !stopClose() {
		return
	}
	stop()
	client, buffer, err := http.NewResponseController(w).Hijack()
	if err != nil {
		return
	}
	defer client.Close()
	_, err = fmt.Fprintf(buffer, "HTTP/1.1 %s\r\n", resp.Status)
	if err != nil || resp.Header.Write(buffer) != nil {
		return
	}
	if _, err = buffer.WriteString("\r\n"); err != nil || buffer.Flush() != nil {
		return
	}
	done := make(chan struct{})
	go func() {
		_, _ = io.Copy(back, buffer.Reader)
		_ = back.CloseWrite()
		// A fast daemon can stop accepting input before the client's write
		// queue is empty. Drain it until EOF or the bounded read deadline.
		_, _ = io.Copy(io.Discard, buffer.Reader)
		close(done)
	}()
	_, _ = io.Copy(client, reader)
	if half, ok := client.(interface{ CloseWrite() error }); ok {
		_ = half.CloseWrite()
	}
	_ = back.Close()
	// Bound a blocked stdin read after the daemon has finished stdout.
	_ = client.SetReadDeadline(time.Now().Add(time.Second))
	<-done
}

// The operator may explicitly delegate the public socket to the existing
// trusted docker group. The private engine directory remains root-only.
func engineGroup(configPath string, lookup func(string) (*user.Group, error)) (int, error) {
	data, err := os.ReadFile(configPath)
	if os.IsNotExist(err) {
		return -1, nil
	}
	if err != nil {
		return -1, err
	}
	switch strings.TrimSpace(string(data)) {
	case "root-only":
		return -1, nil
	case "docker-group":
		group, err := lookup("docker")
		if err != nil {
			return -1, fmt.Errorf("configured docker group unavailable: %w", err)
		}
		gid, err := strconv.ParseUint(group.Gid, 10, 32)
		if err != nil || gid == 0 || gid == 1<<32-1 {
			return -1, errors.New("docker group must have a nonzero GID")
		}
		return int(gid), nil
	default:
		return -1, errors.New("unknown managed Engine access mode")
	}
}

func listenEngine(socket string, gid int) (net.Listener, error) {
	// Protect the socket even during bind, before group ownership is set.
	mask := unix.Umask(0077)
	ln, err := net.Listen("unix", socket)
	unix.Umask(mask)
	if err != nil {
		return nil, err
	}
	mode := os.FileMode(0600)
	if gid >= 0 {
		if err = os.Chown(socket, 0, gid); err != nil {
			ln.Close()
			return nil, err
		}
		mode = 0660
	}
	if err = os.Chmod(socket, mode); err != nil {
		ln.Close()
		return nil, err
	}
	return ln, nil
}

// Publish the public socket path atomically for clients without access to
// the private engine directory. The marker contains no session metadata.
func markEngine(marker, socket string) error {
	f, err := os.CreateTemp(filepath.Dir(marker), ".akernel-managed-engine-")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	if _, err = fmt.Fprintln(f, socket); err == nil {
		err = f.Chmod(0644)
	}
	closeErr := f.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	return os.Rename(f.Name(), marker)
}

func serveEngine(socket string) error {
	upstream := &url.URL{Scheme: "http", Host: "docker"}
	proxy := httputil.NewSingleHostReverseProxy(upstream)
	proxy.FlushInterval = -1
	proxy.Transport = &http.Transport{DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, "unix", privateEngine)
	}}
	gid, err := engineGroup("/etc/akernel/managed-engine-access", user.LookupGroup)
	if err != nil {
		return err
	}
	ln, err := listenEngine(socket, gid)
	if err != nil {
		return err
	}
	defer ln.Close()
	const marker = "/run/akernel-managed-engine.ready"
	if err = markEngine(marker, socket); err != nil {
		return err
	}
	defer os.Remove(marker)
	backend := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == "POST" && rawEnginePath(engineVersion.ReplaceAllString(r.URL.Path, "/")) {
			rawEngine(w, r, privateEngine)
			return
		}
		proxy.ServeHTTP(w, r)
	})
	server := http.Server{ConnContext: engineConnContext, Handler: engineHandler(backend, runEngineOperation), ReadHeaderTimeout: 15 * time.Second}
	return server.Serve(ln)
}
