package buildx

import (
	"bytes"
	"crypto/rand"
	_ "crypto/sha256" // register sha256 for OCI digests
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"regexp"
	"slices"
	"strings"
	"syscall"

	"github.com/distribution/reference"
	"github.com/opencontainers/go-digest"
)

type docker func(...string) ([]byte, error)

func unique() string {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		panic(err)
	}
	return fmt.Sprintf("%x", b)
}

func validDigest(s string) bool {
	d := digest.Digest(s)
	return d.Validate() == nil && d.Algorithm() == digest.SHA256
}

// Use the same directory inode for every client of the local Docker daemon.
func lock(dir string, mode int) (*os.File, error) {
	f, err := os.Open(dir)
	if err != nil {
		return nil, err
	}
	if err = syscall.Flock(int(f.Fd()), mode); err != nil {
		f.Close()
		return nil, err
	}
	return f, nil
}

var managedImage = regexp.MustCompile(`/[0-9a-f]{32}/service-0@sha256:[0-9a-f]{64}$`)

func (d docker) images(repo string) (map[string]string, map[string]bool, error) {
	raw, err := d("image", "ls", "-aq", "--no-trunc")
	if err != nil {
		return nil, nil, err
	}
	ids := strings.Fields(string(raw))
	slices.Sort(ids)
	aliases, pulled := map[string]string{}, map[string]bool{}
	for batch := range slices.Chunk(slices.Compact(ids), 128) {
		data, err := d(append([]string{"image", "inspect", "--format", `{"digest":{{json .Descriptor.digest}},"tags":{{json .RepoTags}}}`}, batch...)...)
		if err != nil {
			return nil, nil, err
		}
		dec := json.NewDecoder(bytes.NewReader(data))
		for dec.More() {
			var row struct {
				Digest string
				Tags   []string
			}
			if err := dec.Decode(&row); err != nil {
				return nil, nil, err
			}
			if !validDigest(row.Digest) {
				return nil, nil, errors.New("expected the containerd image store")
			}
			ref := repo + "@" + row.Digest
			for _, name := range row.Tags {
				if managedImage.MatchString(name) && strings.HasSuffix(name, "@"+row.Digest) {
					ref = name
					break
				}
			}
			for _, name := range row.Tags {
				if name == ref {
					pulled[ref] = true
				}
				if strings.Contains(name, "@") {
					continue
				}
				tag, err := reference.ParseNormalizedNamed(name)
				if err != nil {
					return nil, nil, err
				}
				key := reference.TagNameOnly(tag).String()
				if old := aliases[key]; old != "" && old != ref {
					return nil, nil, fmt.Errorf("local tag changed: %s", key)
				}
				aliases[key] = ref
			}
		}
	}
	return aliases, pulled, nil
}

type sourcePolicy map[string]string

func (d docker) policy(dir, repo string) (sourcePolicy, error) {
	f, err := lock(dir, syscall.LOCK_SH)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	aliases, pulled, err := d.images(repo)
	if err != nil {
		return nil, err
	}
	for name, ref := range aliases {
		if !pulled[ref] {
			delete(aliases, name)
		}
	}
	return aliases, nil
}

func (p sourcePolicy) write(path string) error {
	var rules []map[string]any
	for name, ref := range p {
		rules = append(rules, map[string]any{
			"action":   "CONVERT",
			"selector": map[string]string{"identifier": "docker-image://" + name, "matchType": "EXACT"},
			"updates":  map[string]string{"identifier": "docker-image://" + ref},
		})
	}
	data, err := json.Marshal(map[string]any{"rules": rules})
	if err != nil {
		return err
	}
	return os.WriteFile(path, data, 0600)
}

type receipt struct {
	Digest string `json:"containerimage.digest"`
}

func (p *plan) receipts(data []byte) (map[string]receipt, error) {
	receipts := map[string]receipt{}
	if p.bake != nil {
		if err := json.Unmarshal(data, &receipts); err != nil {
			return nil, err
		}
	} else {
		var r receipt
		if err := json.Unmarshal(data, &r); err != nil {
			return nil, err
		}
		receipts["single"] = r
	}
	return receipts, nil
}

func (d docker) importImages(p *plan, repo string, data []byte) (string, map[string]string, error) {
	receipts, err := p.receipts(data)
	if err != nil {
		return "", nil, err
	}
	aliases := map[string]string{}
	refs := map[string]bool{}
	for key, names := range p.targets {
		sum := receipts[key].Digest
		if !validDigest(sum) {
			return "", nil, fmt.Errorf("invalid build digest for %s", key)
		}
		out := repo
		if tag := p.outputs[key]; tag != "" {
			out = tag[:strings.LastIndexByte(tag, ':')]
		}
		ref := out + "@" + sum
		refs[ref] = true
		for _, name := range names {
			if prev := aliases[name]; prev != "" && prev != ref {
				return "", nil, fmt.Errorf("conflicting tag %q", name)
			}
			aliases[name] = ref
		}
	}
	var id string
	for ref := range refs {
		if _, err := d("pull", "--quiet", ref); err != nil {
			return "", nil, err
		}
		raw, err := d("image", "inspect", ref)
		if err != nil {
			return "", nil, err
		}
		var images []struct {
			ID          string
			RepoDigests []string
		}
		if err := json.Unmarshal(raw, &images); err != nil {
			return "", nil, err
		}
		if len(images) != 1 || !slices.Contains(images[0].RepoDigests, ref) || !validDigest(images[0].ID) {
			return "", nil, fmt.Errorf("Docker did not register %s", ref)
		}
		id = images[0].ID
	}
	return id, aliases, nil
}

// Hold the write lock only while committing local names. A tag operation may
// fail after Docker writes it, so include the failing operation in rollback.
func (d docker) tag(dir, repo string, aliases map[string]string) error {
	if len(aliases) == 0 {
		return nil
	}
	f, err := lock(dir, syscall.LOCK_EX)
	if err != nil {
		return err
	}
	defer f.Close()
	if len(aliases) == 1 {
		for name, ref := range aliases {
			_, err = d("tag", ref, name)
		}
		return err
	}
	existing, _, err := d.images(repo)
	if err != nil {
		return err
	}
	backups := map[string]string{}
	defer func() {
		for _, b := range backups {
			d("image", "rm", b)
		}
	}()
	for name := range aliases {
		if existing[name] != "" {
			backup := "akernel-rollback:" + unique()
			backups[name] = backup
			if _, err := d("tag", name, backup); err != nil {
				return err
			}
		}
	}
	var attempted []string
	for name, ref := range aliases {
		attempted = append(attempted, name)
		if _, err := d("tag", ref, name); err != nil {
			for _, n := range attempted {
				if b := backups[n]; b != "" {
					if _, e := d("tag", b, n); e != nil {
						delete(backups, n)
						err = errors.Join(err, fmt.Errorf("restore %s from retained backup %s: %w", n, b, e))
					}
				} else if _, e := d("image", "rm", n); e != nil {
					if _, check := d("image", "inspect", n); check == nil {
						err = errors.Join(err, fmt.Errorf("remove %s: %w", n, e))
					}
				}
			}
			return err
		}
	}
	return nil
}
