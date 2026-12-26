package buildx

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"testing"
)

const repo = "registry.test:5055/session/dind"
const expectedOutput = "type=image,push=true,push-by-digest=true,compression=nydus,force-compression=true,oci-mediatypes=true,nydus-fs-version=5,name=" + repo

var sum = "sha256:" + strings.Repeat("a", 64)

func TestLocalBuild(t *testing.T) {
	for _, args := range [][]string{
		{"--file=Dockerfile", "--build-arg=A=a,b", "--platform=linux/amd64", "--output=type=docker,name=harbor-prebuilt:abc", "."},
		{"-f", "Dockerfile", "--build-arg", "A=a,b", "--load", "-t", "harbor-prebuilt:abc", "."},
	} {
		p, err := parse("build", args, repo, nil)
		if err != nil {
			t.Fatal(err)
		}
		if !slices.Equal(p.targets["single"], []string{"docker.io/library/harbor-prebuilt:abc"}) {
			t.Fatal(p.targets)
		}
		expected := []string{"--file=Dockerfile", "--build-arg=A=a,b", "--platform=linux/amd64", "--provenance=false", "--output", expectedOutput, "--", "."}
		if !slices.Equal(p.args, expected) {
			t.Fatal(p.args)
		}
	}
	p, err := parse("build", []string{"--pull", "-q", "--metadata-file=m", "--iidfile=i", "."}, repo, nil)
	if err != nil || !p.quiet || !p.pull || p.metadata != "m" || p.iid != "i" {
		t.Fatal(p, err)
	}
	for _, flags := range []string{"--output=type=docker,name=app,dest=out.tar", "--output=type=docker,name=app --load", "--output=type=docker,name=app -t app", "--push", "--builder=local", "--platform=linux/arm64", "-t " + repo + ":v1", "-t app@" + sum} {
		if _, err := parse("build", strings.Fields(flags+" ."), repo, nil); err == nil {
			t.Errorf("accepted %s", flags)
		}
	}
}

func TestRegistry(t *testing.T) {
	for _, bad := range []string{"team", "team/app", "https://registry.test/a", "registry.test/a,push=false", "docker.io/team", "index.docker.io/team", "registry-1.docker.io:443/team"} {
		if _, err := repository(bad); err == nil {
			t.Errorf("accepted %q", bad)
		}
	}
	if got, err := repository("registry.test:5055/session"); err != nil || got != repo {
		t.Fatal(got, err)
	}
}

func TestCompose(t *testing.T) {
	input := `{"group":{"default":{"targets":["a","b"]}},"target":{
 "a":{"tags":["a"],"pull":true,"args":{"BASE":"base:v1"},"output":["type=docker"]},
 "b":{"tags":["b"],"pull":false,"output":["type=docker"]},"ignored":{}}}`
	for _, flag := range []string{"true", "false", "1"} {
		p, err := parse("bake", []string{"--allow=fs.read=.", "-f", "-"}, repo, strings.NewReader(strings.Replace(input, "false", flag, 1)))
		if flag == "1" {
			if err == nil {
				t.Error("accepted invalid pull")
			}
			continue
		}
		if err != nil {
			t.Fatal(err)
		}
		if p.pull != (flag == "true") || p.mixed == p.pull || len(p.targets) != 2 || bytes.Contains(p.bake, []byte("ignored")) || !bytes.Contains(p.bake, []byte("base:v1")) || bytes.Count(p.bake, []byte(expectedOutput)) != 2 {
			t.Fatal(string(p.bake))
		}
	}
}

func TestComposeDuplicateTarget(t *testing.T) {
	input := `{"group":{"default":{"targets":["web_front","web_front"]}},"target":{
 "web_front":{"tags":["web"],"output":["type=docker"]}}}`
	_, err := parse("bake", []string{"-f", "-"}, repo, strings.NewReader(input))
	if err == nil || !strings.Contains(err.Error(), `duplicate Compose target "web_front"`) {
		t.Fatalf("expected duplicate target error, got %v", err)
	}
}

func TestComposeLinkedContextsOutsideDefaultGroup(t *testing.T) {
	input := `{"group":{"default":{"targets":["app"]}},"target":{
 "app":{"contexts":{"base":"target:base","tools":"target:tools"},"tags":["app"],"output":["type=docker"]},
 "base":{"contexts":{"tools":"target:tools"},"tags":["base"],"output":["type=docker"]},
 "tools":{"pull":true,"tags":["tools"],"output":["type=docker"]},"unrelated":{}}}`
	parsePlan := func(s string) (*plan, error) {
		return parse("bake", []string{"-f", "-"}, repo, strings.NewReader(s))
	}
	p, err := parsePlan(input)
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Target map[string]struct{ Output, Tags []string }
	}
	if err := json.Unmarshal(p.bake, &doc); err != nil {
		t.Fatal(err)
	}
	if !p.mixed || len(doc.Target) != 3 || len(p.targets) != 1 ||
		len(doc.Target["app"].Tags) != 0 || !slices.Equal(doc.Target["app"].Output, []string{expectedOutput}) {
		t.Fatal(string(p.bake))
	}
	for _, name := range []string{"base", "tools"} {
		dep := doc.Target[name]
		if len(dep.Tags) != 0 || !slices.Equal(dep.Output, []string{"type=cacheonly"}) {
			t.Fatal(name, dep)
		}
	}
	if _, err := parsePlan(strings.Replace(input, "target:base", "target:missing", 1)); err == nil {
		t.Fatal("accepted a missing build dependency")
	}
}

func TestReceipts(t *testing.T) {
	p := &plan{bake: []byte("{}"), targets: map[string][]string{"a": {"one"}, "b": {"two"}}}
	ref := repo + "@" + sum
	pulls := 0
	d := docker(func(args ...string) ([]byte, error) {
		if slices.Equal(args, []string{"pull", "--quiet", ref}) {
			pulls++
			return nil, nil
		}
		if !slices.Equal(args, []string{"image", "inspect", ref}) {
			t.Fatal(args)
		}
		return json.Marshal([]any{map[string]any{"Id": sum, "RepoDigests": []string{ref}}})
	})
	for _, dig := range []string{"", sum + "x", sum} {
		raw, _ := json.Marshal(map[string]receipt{"a": {sum}, "b": {dig}})
		id, aliases, err := d.importImages(p, repo, raw)
		if dig != sum {
			if err == nil || pulls != 0 {
				t.Fatal("pulled before validating receipts")
			}
			continue
		}
		if err != nil || id != sum || pulls != 1 || aliases["one"] != ref || aliases["two"] != ref {
			t.Fatal(id, aliases, pulls, err)
		}
	}
}

func TestRollbackAndLock(t *testing.T) {
	dir := t.TempDir()
	old := "docker.io/library/old:v1"
	for _, mode := range []string{"before", "after", "backup", "restore", "success"} {
		t.Run(mode, func(t *testing.T) {
			tags := map[string]string{old: "old"}
			aliases := map[string]string{old: "new", "extra": "new"}
			d := docker(func(args ...string) ([]byte, error) {
				if f, e := lock(dir, syscall.LOCK_SH|syscall.LOCK_NB); e == nil {
					f.Close()
					t.Fatal("missing write lock")
				}
				switch args[0] + " " + args[1] {
				case "image ls":
					return []byte("id"), nil
				case "image inspect":
					return []byte(fmt.Sprintf(`{"digest":%q,"tags":[%q]}`, sum, old)), nil
				case "image rm":
					delete(tags, args[2])
					return nil, nil
				}
				if args[0] != "tag" {
					t.Fatal(args)
				}
				src, dst := args[1], args[2]
				fail := errors.New("tag failed")
				if src == old && mode == "backup" || src == "new" && dst == old && mode == "before" || strings.HasPrefix(src, "akernel-rollback:") && mode == "restore" {
					return nil, fail
				}
				if src == "new" {
					tags[dst] = src
				} else {
					tags[dst] = tags[src]
				}
				if src == "new" && dst == old && (mode == "after" || mode == "restore") {
					return nil, fail
				}
				return nil, nil
			})
			err := d.tag(dir, repo, aliases)
			switch mode {
			case "restore":
				if err == nil || !strings.Contains(err.Error(), "retained backup") || len(tags) != 2 {
					t.Fatal(tags, err)
				}
			case "success":
				if err != nil || !maps.Equal(tags, aliases) {
					t.Fatal(tags, err)
				}
			default:
				if err == nil || !maps.Equal(tags, map[string]string{old: "old"}) {
					t.Fatal(tags, err)
				}
			}
		})
	}
}

func TestOfficialBuildx(t *testing.T) {
	root := t.TempDir()
	self := filepath.Join(root, "bridge")
	if err := os.WriteFile(self, nil, 0755); err != nil {
		t.Fatal(err)
	}
	var roots []string
	for _, lib := range []string{"lib", "libexec"} {
		path := filepath.Join(root, lib, "docker/cli-plugins/docker-buildx")
		roots = append(roots, filepath.Join(root, lib))
		if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
			t.Fatal(err)
		}
		if lib == "lib" {
			if err := os.Symlink(self, path); err != nil {
				t.Fatal(err)
			}
			if _, err := official(self, roots...); err == nil {
				t.Fatal("delegation loop")
			}
		} else {
			if err := os.WriteFile(path, nil, 0755); err != nil {
				t.Fatal(err)
			}
			if got, err := official(self, roots...); err != nil || got != path {
				t.Fatal(got, err)
			}
		}
	}
}
