package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/binary"
	"io"
	"net"
	"net/http"
	"net/url"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
)

func startRawProxy(t *testing.T, dir, prefix string, backend func(*net.UnixConn)) string {
	t.Helper()
	backSock := filepath.Join(dir, prefix+"b.sock")
	proxySock := filepath.Join(dir, prefix+"p.sock")

	if backend != nil {
		bl, err := net.Listen("unix", backSock)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = bl.Close() })
		go func() {
			for {
				c, err := bl.Accept()
				if err != nil {
					return
				}
				go func(uc *net.UnixConn) {
					defer uc.Close()
					_ = uc.SetDeadline(time.Now().Add(3 * time.Second))
					backend(uc)
				}(c.(*net.UnixConn))
			}
		}()
	}

	pl, err := net.Listen("unix", proxySock)
	if err != nil {
		t.Fatal(err)
	}
	srv := &http.Server{ConnContext: engineConnContext,
		ReadHeaderTimeout: 2 * time.Second,
		Handler: engineHandler(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method == "POST" && rawEnginePath(engineVersion.ReplaceAllString(r.URL.Path, "/")) {
				rawEngine(w, r, backSock)
				return
			}
			w.WriteHeader(418)
		}), func(context.Context, string, url.Values, io.Reader) (engineResult, error) {
			return engineResult{}, nil
		}),
	}
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		_ = srv.Shutdown(ctx)
		_ = pl.Close()
	})
	go func() { _ = srv.Serve(pl) }()
	return proxySock
}

func dialUnix(t *testing.T, sock string) *net.UnixConn {
	t.Helper()
	c, err := net.DialUnix("unix", nil, &net.UnixAddr{Name: sock, Net: "unix"})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = c.Close() })
	_ = c.SetDeadline(time.Now().Add(2 * time.Second))
	return c
}

func TestRawUpgrade(t *testing.T) {
	proxySock := startRawProxy(t, t.TempDir(), "", func(uc *net.UnixConn) {
		br := bufio.NewReader(uc)
		req, err := http.ReadRequest(br)
		if err != nil {
			return
		}
		reqBody, _ := io.ReadAll(req.Body)
		_, _ = uc.Write([]byte("HTTP/1.1 101 UPGRADED\r\nContent-Type: application/vnd.docker.raw-stream\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n"))
		stdin, _ := io.ReadAll(br)
		_, _ = uc.Write([]byte("BODY=" + string(reqBody) + "|STDIN=" + string(stdin)))
		_ = uc.CloseWrite()
	})

	for _, tc := range []struct {
		name, req, want string
	}{
		{
			name: "attach-pipelined-stdin",
			req: "POST /v1.52/containers/c1/attach?stdin=1&stdout=1&stream=1 HTTP/1.1\r\n" +
				"Host: docker\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n" +
				"pipelined-hello\n",
			want: "BODY=|STDIN=pipelined-hello\n",
		},
		{
			name: "exec-body-and-pipelined-stdin",
			req: "POST /v1.52/exec/e1/start HTTP/1.1\r\n" +
				"Host: docker\r\nContent-Type: application/json\r\nContent-Length: 16\r\n" +
				"Connection: Upgrade\r\nUpgrade: tcp\r\n\r\n" +
				`{"Detach":false}` + "exec-stdin-eof",
			want: `BODY={"Detach":false}|STDIN=exec-stdin-eof`,
		},
		{
			name: "attach-empty-stdin-closewrite",
			req: "POST /v1.52/containers/c1/attach?stdin=1&stdout=1&stream=1 HTTP/1.1\r\n" +
				"Host: docker\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n",
			want: "BODY=|STDIN=",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c := dialUnix(t, proxySock)
			if _, err := c.Write([]byte(tc.req)); err != nil {
				t.Fatal(err)
			}
			if err := c.CloseWrite(); err != nil {
				t.Fatal(err)
			}
			raw, err := io.ReadAll(c)
			if err != nil {
				t.Fatalf("read failed: %v (got %q)", err, raw)
			}
			head, body, ok := bytes.Cut(raw, []byte("\r\n\r\n"))
			if !ok {
				t.Fatalf("missing header terminator: %q", raw)
			}
			if !bytes.HasPrefix(head, []byte("HTTP/1.1 101 UPGRADED\r\n")) || !strings.Contains(strings.ToLower(string(head)), "upgrade: tcp") {
				t.Fatalf("unexpected headers: %q", head)
			}
			if string(body) != tc.want {
				t.Fatalf("body=%q want=%q", body, tc.want)
			}
		})
	}
}

func TestRaw200Stream(t *testing.T) {
	payload := make([]byte, 8+len("raw-stdout"))
	payload[0] = 1
	binary.BigEndian.PutUint32(payload[4:8], uint32(len("raw-stdout")))
	copy(payload[8:], "raw-stdout")

	proxySock := startRawProxy(t, t.TempDir(), "", func(uc *net.UnixConn) {
		br := bufio.NewReader(uc)
		req, err := http.ReadRequest(br)
		if err != nil {
			return
		}
		_, _ = io.ReadAll(req.Body)
		_, _ = uc.Write([]byte("HTTP/1.1 200 OK\r\nContent-Type: application/vnd.docker.multiplexed-stream\r\n\r\n"))
		_, _ = uc.Write(payload)
		_ = uc.CloseWrite()
	})

	c := dialUnix(t, proxySock)
	req := "POST /v1.52/exec/e1/start HTTP/1.1\r\n" +
		"Host: docker\r\nContent-Type: application/json\r\nContent-Length: 16\r\n\r\n" +
		`{"Detach":false}`
	if _, err := c.Write([]byte(req)); err != nil {
		t.Fatal(err)
	}
	raw, err := io.ReadAll(c)
	if err != nil {
		t.Fatalf("read failed: %v (got %q)", err, raw)
	}
	head, body, ok := bytes.Cut(raw, []byte("\r\n\r\n"))
	if !ok {
		t.Fatalf("missing header terminator: %q", raw)
	}
	h := strings.ToLower(string(head))
	if !strings.HasPrefix(h, "http/1.1 200 ok\r\n") || !strings.Contains(h, "content-type: application/vnd.docker.multiplexed-stream") {
		t.Fatalf("unexpected headers: %q", head)
	}
	if strings.Contains(h, "transfer-encoding") {
		t.Fatalf("raw stream must not be chunk-encoded: %q", head)
	}
	if !bytes.Equal(body, payload) {
		t.Fatalf("payload=%x want=%x", body, payload)
	}
}

func TestRawDetach(t *testing.T) {
	proxySock := startRawProxy(t, t.TempDir(), "", func(uc *net.UnixConn) {
		br := bufio.NewReader(uc)
		req, err := http.ReadRequest(br)
		if err != nil {
			return
		}
		_, _ = io.ReadAll(req.Body)
		_, _ = uc.Write([]byte("HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"))
	})

	client := &http.Client{
		Timeout: 2 * time.Second,
		Transport: &http.Transport{
			DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
				return (&net.Dialer{}).DialContext(ctx, "unix", proxySock)
			},
		},
	}
	for i := range 2 {
		resp, err := client.Post("http://docker/v1.52/exec/e1/start", "application/json", strings.NewReader(`{"Detach":true}`))
		if err != nil {
			t.Fatalf("detach #%d failed: %v", i, err)
		}
		body, err := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if err != nil {
			t.Fatalf("read detach #%d body failed: %v", i, err)
		}
		if resp.StatusCode != 200 || len(body) != 0 {
			t.Fatalf("detach #%d status=%d body=%q", i, resp.StatusCode, body)
		}
	}
}

func TestRawErrors(t *testing.T) {
	dir := t.TempDir()
	for i, tc := range []struct {
		name    string
		upgrade bool
		status  string
		body    string
		want    int
	}{
		{"404-upgrade", true, "404 Not Found", `{"message":"No such container"}`, 404},
		{"409-plain", false, "409 Conflict", `{"message":"Container is not running"}`, 409},
		{"500-upgrade", true, "500 Internal Server Error", `{"message":"boom"}`, 500},
	} {
		t.Run(tc.name, func(t *testing.T) {
			proxySock := startRawProxy(t, dir, strconv.Itoa(i), func(uc *net.UnixConn) {
				br := bufio.NewReader(uc)
				req, err := http.ReadRequest(br)
				if err != nil {
					return
				}
				_, _ = io.ReadAll(req.Body)
				_, _ = uc.Write([]byte("HTTP/1.1 " + tc.status + "\r\nContent-Type: application/json\r\nContent-Length: " +
					strconv.Itoa(len(tc.body)) + "\r\n\r\n" + tc.body))
				time.Sleep(200 * time.Millisecond)
			})
			c := dialUnix(t, proxySock)
			hdr := "POST /v1.52/containers/missing/attach?stdout=1 HTTP/1.1\r\nHost: docker\r\n"
			if tc.upgrade {
				hdr += "Connection: Upgrade\r\nUpgrade: tcp\r\n"
			} else {
				hdr += "Connection: close\r\n"
			}
			hdr += "\r\n"
			if _, err := c.Write([]byte(hdr)); err != nil {
				t.Fatal(err)
			}
			resp, err := http.ReadResponse(bufio.NewReader(c), nil)
			if err != nil {
				t.Fatalf("read response failed: %v", err)
			}
			gotBody, err := io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			if err != nil {
				t.Fatalf("read error body failed: %v", err)
			}
			if resp.StatusCode != tc.want || string(gotBody) != tc.body {
				t.Fatalf("status=%d body=%q want=%d %q", resp.StatusCode, gotBody, tc.want, tc.body)
			}
		})
	}

	t.Run("eof-before-headers", func(t *testing.T) {
		proxySock := startRawProxy(t, dir, "eof", func(uc *net.UnixConn) {
			_, _ = http.ReadRequest(bufio.NewReader(uc))
		})
		c := dialUnix(t, proxySock)
		_, _ = c.Write([]byte("POST /v1.52/containers/c1/attach HTTP/1.1\r\nHost: docker\r\nConnection: close\r\n\r\n"))
		resp, err := http.ReadResponse(bufio.NewReader(c), nil)
		if err != nil {
			t.Fatalf("read response failed: %v", err)
		}
		_, _ = io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if resp.StatusCode != 502 {
			t.Fatalf("status=%d want=502", resp.StatusCode)
		}
	})

	t.Run("backend-unavailable", func(t *testing.T) {
		proxySock := startRawProxy(t, dir, "down", nil)
		c := dialUnix(t, proxySock)
		_, _ = c.Write([]byte("POST /v1.52/containers/c1/attach HTTP/1.1\r\nHost: docker\r\nConnection: close\r\n\r\n"))
		resp, err := http.ReadResponse(bufio.NewReader(c), nil)
		if err != nil {
			t.Fatalf("read response failed: %v", err)
		}
		_, _ = io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if resp.StatusCode != 502 {
			t.Fatalf("status=%d want=502", resp.StatusCode)
		}
	})
}

func TestRawEarlyClose(t *testing.T) {
	request := "POST /v1.48/containers/x/attach HTTP/1.1\r\nHost: docker\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n"
	dir := t.TempDir()
	t.Run("disconnect during handshake", func(t *testing.T) {
		accepted, closed := make(chan struct{}), make(chan error, 1)
		sock := startRawProxy(t, dir, "cancel", func(back *net.UnixConn) {
			br := bufio.NewReader(back)
			_, err := http.ReadRequest(br)
			close(accepted)
			if err == nil {
				_, err = br.ReadByte()
			}
			closed <- err
		})
		client := dialUnix(t, sock)
		_, _ = io.WriteString(client, request)
		<-accepted
		_ = client.Close()
		select {
		case err := <-closed:
			if err != io.EOF {
				t.Fatalf("backend disconnect: %v", err)
			}
		case <-time.After(2 * time.Second):
			t.Fatal("canceled handshake retained backend connection")
		}
	})
	t.Run("daemon exits before client stdin", func(t *testing.T) {
		sock := startRawProxy(t, dir, "fast", func(back *net.UnixConn) {
			_, _ = http.ReadRequest(bufio.NewReader(back))
			_, _ = io.WriteString(back, "HTTP/1.1 101 UPGRADED\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\nfinished")
			_ = back.CloseWrite()
		})
		client := dialUnix(t, sock)
		_, _ = io.WriteString(client, request+strings.Repeat("x", 32768))
		reader := bufio.NewReader(client)
		resp, err := http.ReadResponse(reader, nil)
		if err != nil || resp.StatusCode != 101 {
			t.Fatal(resp, err)
		}
		payload, err := io.ReadAll(reader)
		if err != nil || string(payload) != "finished" {
			t.Fatalf("received %q: %v", payload, err)
		}
	})
}
