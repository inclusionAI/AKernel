package main

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"log"
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

type plan struct {
	Paths []string `json:"abandoned_repositories"`
}
type receipt struct {
	Cleaned []string `json:"cleaned_repositories"`
}

// This helper runs on the filesystem driver host, with writers fenced.
func cleanup(args []string) error {
	f := flag.NewFlagSet("cleanup", flag.ContinueOnError)
	dir := f.String("rootdirectory", "", "Distribution filesystem root")
	prefix := f.String("repository-prefix", "", "build prefix")
	fenced := f.Bool("writers-fenced", false, "confirm all writers are fenced")
	if err := f.Parse(args); err != nil {
		return err
	}
	if !*fenced || !filepath.IsAbs(*dir) || !prefixPattern.MatchString(*prefix) {
		return errors.New("require a fenced volume, absolute root and repository prefix")
	}
	data, err := io.ReadAll(io.LimitReader(os.Stdin, 1<<17))
	var p plan
	if err != nil || json.Unmarshal(data, &p) != nil || p.Paths == nil || len(p.Paths) > batchSize {
		return invalid
	}
	ack, err := clean(*dir, *prefix, p.Paths)
	if err != nil {
		return err
	}
	return json.NewEncoder(os.Stdout).Encode(ack)
}

func clean(dir, prefix string, paths []string) (receipt, error) {
	out := receipt{[]string{}}
	seen := map[string]bool{}
	for _, repo := range paths {
		id := strings.TrimSuffix(strings.TrimPrefix(repo, prefix+"/"), "/service-0")
		if !identity.MatchString(id) || repo != prefix+"/"+id+"/service-0" || seen[repo] {
			return out, invalid
		}
		seen[repo] = true
	}
	resolved, err := filepath.EvalSymlinks(dir)
	if err != nil || resolved != dir {
		return out, errors.New("invalid registry root")
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		return out, err
	}
	defer root.Close()
	info, err := root.Stat(".")
	if err != nil {
		return out, err
	}
	dev := info.Sys().(*syscall.Stat_t).Dev
	for _, repo := range paths {
		path := "docker/registry/v2/repositories/" + repo
		err = removeUntagged(root, path, dev)
		if err != nil {
			log.Printf("deferred %s: %v", repo, err)
			continue
		}
		out.Cleaned = append(out.Cleaned, repo)
	}
	return out, nil
}

func removeUntagged(root *os.Root, path string, dev uint64) error {
	cur := ""
	for _, part := range strings.Split(path, "/") {
		cur = filepath.Join(cur, part)
		info, err := root.Lstat(cur)
		if errors.Is(err, fs.ErrNotExist) {
			return nil
		}
		if err != nil {
			return err
		}
		if !info.IsDir() || info.Sys().(*syscall.Stat_t).Dev != dev {
			return errors.New("unexpected repository path")
		}
	}
	err := fs.WalkDir(root.FS(), path, func(name string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		info, err := entry.Info()
		if err != nil {
			return err
		}
		if (!info.IsDir() && !info.Mode().IsRegular()) || info.Sys().(*syscall.Stat_t).Dev != dev {
			return errors.New("unexpected filesystem entry")
		}
		if filepath.Dir(name) == path {
			switch entry.Name() {
			case "_uploads", "_manifests", "_layers":
			default:
				return fmt.Errorf("unknown metadata %q", name)
			}
		}
		if strings.HasSuffix(name, "/current/link") {
			return errors.New("repository has tags")
		}
		return nil
	})
	if err != nil {
		return err
	}
	if err = root.RemoveAll(path); err != nil {
		return err
	}
	_ = root.Remove(filepath.Dir(path))
	return nil
}
