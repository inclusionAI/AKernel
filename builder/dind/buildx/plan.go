// Package buildx adapts local Docker builds to a remote Nydus exporter.
package buildx

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"slices"
	"strings"

	"github.com/distribution/reference"
	"github.com/spf13/pflag"
)

const exporter = "type=image,push=true,compression=nydus,force-compression=true,oci-mediatypes=true,nydus-fs-version=5"
const platform = "linux/amd64"

type plan struct {
	args               []string
	outputs            map[string]string // Buildx receipt key to publication tag
	file, contextDir   string
	noCache            bool
	targets            map[string][]string // Buildx receipt key to local names
	bake               []byte
	metadata, iid      string
	quiet, pull, mixed bool
}

func (p *plan) target(key string, tags []string, repo string) error {
	p.targets[key] = nil
	for _, name := range tags {
		ref, err := reference.ParseNormalizedNamed(name)
		if err != nil || strings.Contains(name, "@") || validDigest(name) || ref.Name() == repo {
			return fmt.Errorf("invalid or reserved local tag %q", name)
		}
		p.targets[key] = append(p.targets[key], reference.TagNameOnly(ref).String())
	}
	return nil
}

// Forward frontend options to Buildx, replacing only the output and receipts.
// Keep each value attached to its flag even when it begins with a dash.
func parse(command string, args []string, repo, publication string, input io.Reader) (*plan, error) {
	p := &plan{targets: map[string][]string{}, outputs: map[string]string{}}
	fs := pflag.NewFlagSet(command, pflag.ContinueOnError)
	fs.SetOutput(io.Discard)
	fs.StringVar(&p.metadata, "metadata-file", "", "")
	progress := fs.String("progress", "", "")
	file := fs.StringP("file", "f", "", "")
	if command == "bake" {
		allow := fs.StringArray("allow", nil, "")
		if err := fs.Parse(args); err != nil {
			return nil, err
		}
		if *file != "-" || fs.NArg() != 0 {
			return nil, errors.New("expected a Compose bake plan on stdin")
		}
		p.args = []string{"-f", "-"}
		if *progress != "" {
			p.args = append(p.args, "--progress="+*progress)
		}
		for _, v := range *allow {
			p.args = append(p.args, "--allow="+v)
		}
		return p, p.compose(input, repo, publication)
	}
	tags := fs.StringArrayP("tag", "t", nil, "")
	outputs := fs.StringArrayP("output", "o", nil, "")
	load := fs.Bool("load", false, "")
	arch := fs.String("platform", platform, "")
	provenance := fs.String("provenance", "false", "")
	network := fs.String("network", "default", "")
	fs.StringVar(&p.iid, "iidfile", "", "")
	fs.BoolVarP(&p.quiet, "quiet", "q", false, "")
	fs.BoolVar(&p.pull, "pull", false, "")
	fs.BoolVar(&p.noCache, "no-cache", false, "")
	fs.String("target", "", "")
	fs.StringArray("build-arg", nil, "")
	fs.StringArray("label", nil, "")
	if err := fs.ParseAll(args, func(f *pflag.Flag, v string) error {
		switch f.Name {
		case "file", "progress", "target", "build-arg", "label", "no-cache", "pull", "quiet", "network":
			p.args = append(p.args, "--"+f.Name+"="+v)
		}
		return fs.Set(f.Name, v)
	}); err != nil {
		return nil, err
	}
	if p.iid != "" && p.iid == p.metadata {
		return nil, errors.New("use separate metadata and image ID files")
	}
	// Buildx prints the image ID for both forms. Use the verified local ID
	// on hits and misses, suppressing the exporter's own stdout on a miss.
	p.quiet = p.quiet || *progress == "quiet"
	if fs.NArg() != 1 || *arch != platform || *provenance != "false" || (*network != "default" && *network != "none") {
		return nil, errors.New("expected one linux/amd64 build context with default or none networking and provenance disabled")
	}
	if len(*outputs) > 0 {
		// Harbor requests a local tag using a named Docker exporter.
		tag, ok := strings.CutPrefix((*outputs)[0], "type=docker,name=")
		if !ok || len(*outputs) != 1 || len(*tags) != 0 || *load || strings.Contains(tag, ",") {
			return nil, errors.New("use one --output=type=docker,name=<tag> without -t or --load")
		}
		*tags = []string{tag}
	}
	p.file, p.contextDir = *file, fs.Arg(0)
	p.outputs["single"] = publication
	p.args = append(p.args, "--platform="+platform, "--provenance=false", "--tag", publication, "--output", exporter, "--", fs.Arg(0))
	return p, p.target("single", *tags, repo)
}

// Compose can leave a build context outside the default group when its image
// already exists locally. Follow target: links without exporting those services.
func (p *plan) compose(input io.Reader, repo, publication string) error {
	var doc struct {
		Group map[string]struct {
			Targets []string `json:"targets"`
		} `json:"group"`
		Target map[string]map[string]any `json:"target"`
	}
	if err := json.NewDecoder(input).Decode(&doc); err != nil {
		return err
	}
	selected := doc.Group["default"].Targets
	if len(selected) == 0 {
		return errors.New("missing default Compose targets")
	}
	targets := make(map[string]map[string]any)
	queue := slices.Clone(selected)
	pulls := 0
	for i := 0; i < len(queue); i++ {
		key := queue[i]
		if _, ok := targets[key]; ok {
			continue
		}
		t := doc.Target[key]
		if t == nil {
			return fmt.Errorf("missing Compose target %q", key)
		}
		targets[key] = t
		contexts, _ := t["contexts"].(map[string]any)
		for _, v := range contexts {
			if value, ok := v.(string); ok {
				if dep, linked := strings.CutPrefix(value, "target:"); linked {
					queue = append(queue, dep)
				}
			}
		}
		out, _ := t["output"].([]any)
		tags, _ := t["tags"].([]any)
		platforms, ok := t["platforms"].([]any)
		if (t["platforms"] != nil && !ok) || (len(platforms) > 0 && !slices.Equal(platforms, []any{platform})) {
			return fmt.Errorf("expected a local linux/amd64 Compose target %q", key)
		}
		for _, field := range []string{"cache-to", "attest", "inherits"} {
			if v := t[field]; v != nil {
				if a, ok := v.([]any); !ok || len(a) != 0 {
					return fmt.Errorf("unsupported Compose field %s", field)
				}
			}
		}
		if v, ok := t["pull"]; ok {
			flag, ok := v.(bool)
			if !ok {
				return errors.New("Compose pull must be boolean")
			}
			if flag {
				pulls++
			}
		}
		t["platforms"] = []string{platform}
		if i >= len(selected) {
			delete(t, "tags")
			t["output"] = []string{"type=cacheonly"}
			continue
		}
		if len(tags) == 0 || !slices.Equal(out, []any{"type=docker"}) {
			return fmt.Errorf("expected local Docker output for Compose target %q", key)
		}
		names := make([]string, len(tags))
		for j, v := range tags {
			names[j], _ = v.(string)
		}
		if err := p.target(key, names, repo); err != nil {
			return err
		}
		p.outputs[key] = fmt.Sprintf("%s-%d", publication, i)
		t["tags"] = []string{p.outputs[key]}
		t["output"] = []string{exporter}
	}
	p.pull = pulls == len(targets)
	p.mixed = pulls > 0 && !p.pull
	doc.Target = targets
	var err error
	p.bake, err = json.Marshal(doc)
	return err
}
