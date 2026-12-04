// Normalize names exactly as the Docker daemon does, before registry access.
package main

import (
	"encoding/json"
	"fmt"
	"io"

	"github.com/distribution/reference"
	"github.com/opencontainers/go-digest"
)

func normalizeImages(input io.Reader, output io.Writer) error {
	var names map[string]string
	if err := json.NewDecoder(input).Decode(&names); err != nil {
		return err
	}
	if len(names) == 0 {
		return fmt.Errorf("at least one Docker image name is required")
	}
	normalized := make(map[string]string, len(names))
	for name, source := range names {
		alias, err := reference.ParseNormalizedNamed(name)
		if err != nil {
			return fmt.Errorf("invalid Docker image name %q: %w", name, err)
		}
		_, digestErr := digest.Parse(name)
		if _, pinned := alias.(reference.Digested); pinned || digestErr == nil {
			return fmt.Errorf("workload name %q must be a repository name or tag", name)
		}
		ref, err := reference.ParseDockerRef(source)
		if err != nil {
			return fmt.Errorf("invalid source for %q: %w", name, err)
		}
		pinned, ok := ref.(reference.Canonical)
		if !ok || pinned.Digest().Algorithm() != digest.SHA256 {
			return fmt.Errorf("source for %q must be pinned by sha256 digest", name)
		}
		key := reference.TagNameOnly(alias).String()
		if previous, ok := normalized[key]; ok && previous != pinned.String() {
			return fmt.Errorf("conflicting sources for Docker name %q", key)
		}
		normalized[key] = pinned.String()
	}
	return json.NewEncoder(output).Encode(normalized)
}
