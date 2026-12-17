package main

import (
	"archive/tar"
	"bufio"
	"compress/gzip"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"path"
	"strings"

	"github.com/compose-spec/compose-go/v2/types"
	"github.com/distribution/reference"
	"github.com/moby/buildkit/frontend/dockerfile/parser"
)

const maxDockerfileSize = 1 << 20
const maxExpandedContext = 8 << 30

// Read the exact regular file BuildKit will receive, without extracting any
// context entries into the guest. Scan to the end to detect ambiguous names.
func contextDockerfile(input io.Reader, name string) ([]byte, error) {
	if name == "" {
		name = "Dockerfile"
	}
	name = strings.TrimPrefix(name, "./")
	if path.Clean(name) != name || name == "." || name == ".." || strings.HasPrefix(name, "../") || path.IsAbs(name) {
		return nil, errors.New("Dockerfile must be a relative context file")
	}
	buffer := bufio.NewReader(input)
	header, _ := buffer.Peek(2)
	var source io.Reader = buffer
	if string(header) == "\x1f\x8b" {
		gz, err := gzip.NewReader(buffer)
		if err != nil {
			return nil, err
		}
		defer gz.Close()
		source = gz
	}
	limited := &io.LimitedReader{R: source, N: maxExpandedContext + 1}
	tr := tar.NewReader(limited)
	var found []byte
	for entries := 0; ; entries++ {
		h, err := tr.Next()
		if limited.N <= 0 {
			return nil, errors.New("expanded context exceeds limit")
		}
		if err == io.EOF {
			break
		}
		if err != nil {
			return nil, err
		}
		if entries >= 100000 {
			return nil, errors.New("too many context entries")
		}
		entry := path.Clean(h.Name)
		if path.IsAbs(h.Name) || entry == ".." || strings.HasPrefix(entry, "../") ||
			strings.Contains("/"+h.Name+"/", "/../") {
			return nil, errors.New("invalid context path")
		}
		if strings.HasPrefix(name, entry+"/") && h.Typeflag != tar.TypeDir {
			return nil, errors.New("Dockerfile parent must be a directory")
		}
		if entry != name {
			continue
		}
		if found != nil || h.Typeflag != tar.TypeReg || h.Size < 1 || h.Size > maxDockerfileSize {
			return nil, errors.New("expected one regular Dockerfile of at most 1 MiB")
		}
		found, err = io.ReadAll(tr)
		if err != nil {
			return nil, err
		}
	}
	if found == nil {
		return nil, errors.New("Dockerfile missing from context")
	}
	return found, nil
}

func buildSources(archive io.Reader, options io.Reader, output io.Writer) error {
	var request struct {
		Dockerfile string
		Args       types.MappingWithEquals
	}
	if err := json.NewDecoder(io.LimitReader(options, 2<<20)).Decode(&request); err != nil {
		return err
	}
	for _, v := range request.Args {
		if v == nil {
			return errors.New("build args must have explicit values")
		}
	}
	source, err := contextDockerfile(archive, request.Dockerfile)
	if err != nil {
		return err
	}
	refs, err := dockerfileImages(string(source), &types.BuildConfig{Args: request.Args})
	if err != nil {
		return err
	}
	// An image-valued syntax frontend is resolved by BuildKit before stages.
	syntax, _, _, ok := parser.DetectSyntax(source)
	if v := request.Args["BUILDKIT_SYNTAX"]; v != nil {
		syntax = *v
		ok = syntax != ""
	}
	if ok && syntax != "dockerfile.v0" {
		refs = append(refs, syntax)
	}
	names := []string{}
	seen := map[string]bool{}
	for _, name := range refs {
		parsed, err := reference.ParseNormalizedNamed(name)
		if err != nil {
			return fmt.Errorf("invalid build source: %w", err)
		}
		// Keep an explicit tag@digest for exact BuildKit source-policy matching.
		name = reference.TagNameOnly(parsed).String()
		if !seen[name] {
			names = append(names, name)
			seen[name] = true
		}
	}
	return json.NewEncoder(output).Encode(names)
}
