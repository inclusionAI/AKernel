package buildx

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"syscall"

	"github.com/distribution/reference"
)

const prefixFile = "/run/akernel-image-bridge/output-prefix"

func official(self string, roots ...string) (string, error) {
	current, err := os.Stat(self)
	if err != nil {
		return "", err
	}
	for _, root := range roots {
		path := filepath.Join(root, "docker/cli-plugins/docker-buildx")
		if info, err := os.Stat(path); err == nil && info.Mode().IsRegular() && info.Mode().Perm()&0111 != 0 && !os.SameFile(current, info) {
			return path, nil
		}
	}
	return "", errors.New("install official Docker Buildx in a separate system plugin directory")
}

func Main() {
	err := run()
	if err == nil {
		return
	}
	fmt.Fprintln(os.Stderr, "AKernel DinD build:", err)
	if e, ok := err.(*exec.ExitError); ok && e.ExitCode() > 0 {
		os.Exit(e.ExitCode())
	}
	os.Exit(1)
}

func run() error {
	path, err := official(os.Args[0], "/usr/local/lib", "/usr/local/libexec", "/usr/lib", "/usr/libexec")
	if err != nil {
		return err
	}
	args := os.Args[1:]
	for len(args) > 0 && slices.Contains([]string{"-D", "--debug", "buildx"}, args[0]) {
		args = args[1:]
	}
	commands := map[string]string{"build": "build", "b": "build", "bake": "bake", "f": "bake"}
	delegate := func() error { return syscall.Exec(path, append([]string{path}, os.Args[1:]...), os.Environ()) }
	builder, hasBuilder := os.LookupEnv("AKERNEL_DIND_BUILDER")
	prefix, hasPrefix := os.LookupEnv("AKERNEL_DIND_OUTPUT_PREFIX")
	if !hasBuilder {
		data, e := os.ReadFile(prefixFile)
		if e == nil {
			builder, prefix = "akernel", strings.TrimSpace(string(data))
		} else if !os.IsNotExist(e) {
			return e
		} else if !hasPrefix {
			return delegate()
		}
	}
	if len(args) == 0 || commands[args[0]] == "" {
		if len(args) > 0 && strings.HasPrefix(args[0], "-") && slices.ContainsFunc(args, func(a string) bool { return commands[a] != "" }) {
			return errors.New("unsupported global options before build")
		}
		return delegate()
	}
	if len(args) == 2 && (args[1] == "--help" || args[1] == "-h") {
		return delegate()
	}
	repo, err := repository(prefix)
	if err != nil {
		return err
	}
	if !regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.-]*$`).MatchString(builder) ||
		!slices.Contains([]string{"", "default", builder}, os.Getenv("BUILDX_BUILDER")) {
		return errors.New("configure AKERNEL_DIND_BUILDER with a named remote builder")
	}
	command := commands[args[0]]
	plan, err := parse(command, args[1:], repo, repo+":build-"+unique(), os.Stdin)
	if err != nil {
		return err
	}
	return solve(path, builder, command, repo, plan)
}

func cli(ctx context.Context) docker {
	return func(args ...string) ([]byte, error) {
		cmd := exec.CommandContext(ctx, "docker", args...)
		out, err := cmd.Output()
		if e, ok := err.(*exec.ExitError); ok {
			return nil, fmt.Errorf("docker %s: %w %s", args[0], err, strings.TrimSpace(string(e.Stderr)))
		}
		return out, err
	}
}

func solve(path, builder, command, repo string, plan *plan) error {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	// Docker sets this for CLI plugins. Run the official solver standalone.
	os.Unsetenv("DOCKER_CLI_PLUGIN_ORIGINAL_CLI_COMMAND")
	dockerCLI := cli(ctx)
	if !slices.Contains([]string{"", "unix:///var/run/docker.sock", "unix:///run/docker.sock"}, os.Getenv("DOCKER_HOST")) {
		return errors.New("expected local Docker socket")
	}
	current, err := dockerCLI("context", "show")
	if err != nil {
		return err
	}
	if strings.TrimSpace(string(current)) != "default" {
		return errors.New("expected default Docker context")
	}
	info, err := exec.CommandContext(ctx, path, "inspect", builder).Output()
	if err != nil {
		return err
	}
	if !regexp.MustCompile(`(?m)^Driver:[ \t]+remote[ \t]*$`).Match(info) {
		return errors.New("expected Buildx remote driver")
	}
	dir, err := os.MkdirTemp("", "akernel-build-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(dir)
	var rules sourcePolicy
	if !plan.pull {
		rules, err = dockerCLI.policy("/var/run", repo)
		if err != nil {
			return err
		}
		if len(rules) > 0 && (plan.mixed || os.Getenv("EXPERIMENTAL_BUILDKIT_SOURCE_POLICY") != "") {
			return errors.New("local aliases conflict with mixed pull modes or custom source policy")
		}
	}
	run := func(policy sourcePolicy) ([]byte, error) {
		metadata := filepath.Join(dir, "metadata.json")
		cmd := exec.CommandContext(ctx, path, append([]string{command, "--builder", builder, "--metadata-file", metadata}, plan.args...)...)
		cmd.Stdin, cmd.Stderr = os.Stdin, os.Stderr
		cmd.Env = append(os.Environ(), "BUILDX_NO_DEFAULT_ATTESTATIONS=1", "BUILDX_METADATA_PROVENANCE=disabled")
		if plan.bake != nil {
			cmd.Stdin = bytes.NewReader(plan.bake)
		}
		if !plan.quiet {
			cmd.Stdout = os.Stdout
		}
		cmd.SysProcAttr = &syscall.SysProcAttr{Pdeathsig: syscall.SIGKILL}
		if len(policy) > 0 {
			source := filepath.Join(dir, "sources.json")
			if err := policy.write(source); err != nil {
				return nil, err
			}
			cmd.Env = append(cmd.Env, "EXPERIMENTAL_BUILDKIT_SOURCE_POLICY="+source)
		}
		if err := cmd.Run(); err != nil {
			return nil, err
		}
		return os.ReadFile(metadata)
	}
	data, err := plan.cachedBuild(ctx, rules, run)
	if err != nil {
		return err
	}
	id, aliases, err := dockerCLI.importImages(plan, repo, data)
	if err != nil {
		return err
	}
	return plan.publish(ctx, repo, id, data, aliases)
}

// Stage both receipts before changing any local tags.
func (plan *plan) publish(ctx context.Context, repo, id string, data []byte, aliases map[string]string) error {
	staged := map[string]string{}
	for dst, content := range map[string][]byte{plan.metadata: data, plan.iid: []byte(id)} {
		if dst == "" {
			continue
		}
		if info, err := os.Stat(dst); err == nil && info.IsDir() {
			return fmt.Errorf("%s is a directory", dst)
		}
		file, err := os.CreateTemp(filepath.Dir(dst), ".akernel-*")
		if err != nil {
			return err
		}
		defer os.Remove(file.Name())
		_, err = file.Write(content)
		if err = errors.Join(err, file.Close()); err != nil {
			return err
		}
		staged[dst] = file.Name()
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	// Finish the short commit (including rollback) even if the caller cancels.
	if err := cli(context.WithoutCancel(ctx)).tag("/var/run", repo, aliases); err != nil {
		return err
	}
	for dst, tmp := range staged {
		if err := os.Rename(tmp, dst); err != nil {
			return err
		}
	}
	if plan.quiet {
		fmt.Println(id)
	}
	return nil
}

func repository(prefix string) (string, error) {
	repo := prefix + "/dind"
	ref, err := reference.ParseNamed(repo)
	if err != nil || !reference.IsNameOnly(ref) || !strings.Contains(prefix, "/") {
		return "", errors.New("AKERNEL_DIND_OUTPUT_PREFIX requires registry.domain/team[/path]")
	}
	host, _, _ := strings.Cut(reference.Domain(ref), ":")
	if slices.Contains([]string{"docker.io", "index.docker.io", "registry-1.docker.io"}, host) {
		return "", errors.New("use an internal output registry instead of Docker Hub")
	}
	return repo, nil
}
