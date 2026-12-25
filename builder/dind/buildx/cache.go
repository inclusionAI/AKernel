package buildx

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/distribution/reference"
)

const cacheFile = "/run/akernel-dind-cache.json"

type cacheClient struct {
	URL, Token string
	writer     string
}

type claim struct {
	ID, Tag, Reference string
	Wait               bool
}

// Neither a sandboxd collection token nor a cache token may follow a redirect.
var cacheHTTP = &http.Client{
	Transport:     &http.Transport{DisableKeepAlives: true},
	Timeout:       15 * time.Second,
	CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
}

func (c cacheClient) post(ctx context.Context, action string, fields map[string]string) (claim, error) {
	var result claim
	fields["writer"] = c.writer
	data, err := json.Marshal(fields)
	if err != nil {
		return result, err
	}
	req, err := http.NewRequestWithContext(ctx, "POST", strings.TrimRight(c.URL, "/")+"/v1/builds/"+action, bytes.NewReader(data))
	if err != nil {
		return result, err
	}
	req.Header.Set("Authorization", "Bearer "+c.Token)
	req.Header.Set("Content-Type", "application/json")
	res, err := cacheHTTP.Do(req)
	if err != nil {
		return result, err
	}
	defer res.Body.Close()
	if res.StatusCode != 200 {
		return result, fmt.Errorf("DinD cache %s: %s", action, res.Status)
	}
	err = json.NewDecoder(res.Body).Decode(&result)
	return result, err
}

func (p *plan) cachedBuild(ctx context.Context, rules sourcePolicy, run func(sourcePolicy) ([]byte, error)) ([]byte, error) {
	cfg, err := os.ReadFile(cacheFile)
	if os.IsNotExist(err) {
		return run(rules)
	}
	if err != nil {
		return nil, err
	}
	var client cacheClient
	if err = json.Unmarshal(cfg, &client); err != nil {
		return nil, err
	}
	return client.build(ctx, p, rules, run)
}

func (c cacheClient) build(ctx context.Context, p *plan, rules sourcePolicy, run func(sourcePolicy) ([]byte, error)) ([]byte, error) {
	c.writer = unique()
	key := ""
	if rules == nil {
		rules = sourcePolicy{}
	}
	if os.Getenv("EXPERIMENTAL_BUILDKIT_SOURCE_POLICY") == "" {
		key = p.cacheKey(ctx, rules)
	}
	pending := map[string]string{}
	defer func() {
		for _, id := range pending {
			c.post(context.WithoutCancel(ctx), "finish", map[string]string{"publication": id})
		}
	}()
	for target, old := range p.outputs {
		var r claim
		for {
			var err error
			r, err = c.post(ctx, "claim", map[string]string{"key": key})
			if err != nil {
				return nil, err
			}
			if !r.Wait {
				break
			}
			select {
			case <-ctx.Done():
				return nil, ctx.Err()
			case <-time.After(time.Second):
			}
		}
		if r.Reference != "" {
			_, digest, ok := strings.Cut(r.Reference, "@")
			if key == "" || !ok || !validDigest(digest) || !strings.Contains(r.Tag, ":build-") {
				return nil, errors.New("invalid cached publication")
			}
			p.outputs[target] = r.Tag
			return json.Marshal(receipt{digest})
		}
		if r.ID == "" || !strings.HasSuffix(r.Tag, ":build-"+r.ID) {
			return nil, errors.New("invalid build reservation")
		}
		pending[target] = r.ID
		p.outputs[target] = r.Tag
		if p.bake != nil {
			p.bake = bytes.ReplaceAll(p.bake, []byte(`"`+old+`"`), []byte(`"`+r.Tag+`"`))
		} else {
			for i, v := range p.args {
				if v == old {
					p.args[i] = r.Tag
				}
			}
		}
	}
	data, err := run(rules)
	if err != nil {
		return nil, err
	}
	receipts, err := p.receipts(data)
	if err != nil {
		return nil, err
	}
	for target, id := range pending {
		digest := receipts[target].Digest
		if !validDigest(digest) {
			return nil, fmt.Errorf("invalid build digest for %s", target)
		}
		ref := strings.TrimSuffix(p.outputs[target], ":build-"+id) + "@" + digest
		if _, err := c.post(ctx, "finish", map[string]string{"publication": id, "reference": ref}); err != nil {
			return nil, err
		}
		delete(pending, target)
	}
	return data, nil
}

// Reuse only simple local COPY builds. BuildKit remains authoritative for
// dynamic Dockerfiles, external inputs and commands requiring full receipts.
func (p *plan) cacheKey(ctx context.Context, rules sourcePolicy) string {
	if p.bake != nil || p.noCache || p.pull || p.metadata != "" || p.contextDir == "-" {
		return ""
	}
	file := filepath.Join(p.contextDir, "Dockerfile")
	if p.file != "" {
		a, _ := filepath.Abs(file)
		b, _ := filepath.Abs(p.file)
		if a != b {
			return ""
		}
	}
	info, err := os.Lstat(file)
	if err != nil || !info.Mode().IsRegular() || info.Size() > 8<<20 {
		return ""
	}
	df, err := os.ReadFile(file)
	if err != nil {
		return ""
	}
	base := ""
	for _, line := range strings.Split(string(df), "\n") {
		f := strings.Fields(line)
		if len(f) == 0 {
			continue
		}
		switch strings.ToUpper(f[0]) {
		case "FROM":
			if base != "" || len(f) != 2 {
				return ""
			}
			base = f[1]
		case "COPY":
			if base == "" || strings.Contains(strings.ToLower(line), "--from") {
				return ""
			}
		default:
			if !strings.HasPrefix(f[0], "#") || strings.Contains(strings.ToLower(line), "syntax") {
				return ""
			}
		}
	}
	if base == "" {
		return ""
	}
	h := sha256.New()
	// Buildx supplies SOURCE_DATE_EPOCH as an implicit build argument. Old
	// keys could already contain an image built with an unrecorded epoch.
	fmt.Fprintf(h, "v2 %s %s\x00", platform, exporter)
	epoch := os.Getenv("SOURCE_DATE_EPOCH")
	for _, arg := range p.args {
		if arg == "--tag" {
			break
		}
		if strings.HasPrefix(arg, "--file=") || strings.HasPrefix(arg, "--progress=") || strings.HasPrefix(arg, "--quiet=") {
			continue
		}
		if strings.HasPrefix(arg, "--build-arg=") && strings.Count(arg, "=") < 2 {
			return ""
		}
		if strings.HasPrefix(arg, "--build-arg=SOURCE_DATE_EPOCH=") {
			epoch = "" // The explicit argument takes precedence and is hashed below.
		}
		fmt.Fprintf(h, "%s\x00", arg)
	}
	fmt.Fprintf(h, "SOURCE_DATE_EPOCH=%s\x00", epoch)
	// Bound guest work. Hash names, modes and contents, never host paths or mtimes.
	remaining := int64(8 << 20)
	err = filepath.WalkDir(p.contextDir, func(path string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		info, err := entry.Info()
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(p.contextDir, path)
		if err != nil {
			return err
		}
		fmt.Fprintf(h, "%s\x00%d\x00", rel, info.Mode())
		if info.IsDir() {
			return nil
		}
		remaining -= info.Size()
		if remaining < 0 || !info.Mode().IsRegular() {
			return errors.New("uncacheable context")
		}
		data, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		fmt.Fprintf(h, "%d\x00", len(data))
		h.Write(data)
		return nil
	})
	if err != nil {
		return ""
	}
	if base != "scratch" {
		src, err := reference.ParseNormalizedNamed(base)
		if err != nil {
			return ""
		}
		if _, pinned := src.(reference.Digested); !pinned {
			src = reference.TagNameOnly(src)
			if rules[src.String()] != "" {
				return ""
			}
			digest := resolveBase(ctx, src)
			if !validDigest(digest) {
				return ""
			}
			fmt.Fprint(h, digest)
			rules[src.String()] = src.Name() + "@" + digest
		}
	}
	return fmt.Sprintf("sha256:%x", h.Sum(nil))
}

// Ask the same authenticated registry bridge as containerd. Pin the answer
// in the solve so a concurrent tag change cannot populate the wrong key.
func resolveBase(ctx context.Context, src reference.Named) string {
	token, err := os.ReadFile("/opt/akernel-images/.metadata/token")
	if err != nil {
		return ""
	}
	endpoint := "http://sandboxd.akernel.internal:15272/v2/" + reference.Path(src) + "/manifests/" + src.(reference.Tagged).Tag() + "?ns=" + url.QueryEscape(reference.Domain(src))
	req, err := http.NewRequestWithContext(ctx, "HEAD", endpoint, nil)
	if err != nil {
		return ""
	}
	req.Header.Set("X-Akernel-Token", string(token))
	res, err := cacheHTTP.Do(req)
	if err != nil {
		return ""
	}
	defer res.Body.Close()
	if res.StatusCode != 200 {
		return ""
	}
	return res.Header.Get("Docker-Content-Digest")
}
