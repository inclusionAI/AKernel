# Working in AKernel

AKernel runs remote sandboxes through Agent DX (ADX). The public interface
is the Python `akernel_sdk.Sandbox` API and the `ak` CLI. Start with the
[project overview](README.md) for user workflows.

## Find the relevant contract

Read the guidance for the components your change affects, including when
working from the repository root. For changes that cross a boundary, check
both the caller and the component that enforces the contract.

| Change | Guidance | Reference |
| --- | --- | --- |
| Python SDK, CLI, examples, benchmarks | [SDK rules](sdk/python/AGENTS.md) | [Public API](sdk/python/README.md) |
| Image builds, runtime packaging, submodule pins | [Build rules](builder/AGENTS.md) | [Build inputs](builder/README.md) |
| Docker, Buildx or Compose | [Managed Docker and DinD](builder/AGENTS.md#managed-docker-and-dind) and [SDK rules](sdk/python/AGENTS.md) | [Managed Compose](sdk/python/docs/managed-compose.md) |
| Standalone, kind, Helm, Terraform, storage, restore or monitoring | [Deployment rules](deploy/AGENTS.md) | [Deployment guide](deploy/README.md) |
| Workflows, distribution or publication | [CI and release rules](.github/AGENTS.md) | [Workflows](.github/workflows/) |

The image compiles the pinned `src/sandboxd` checkout. It consumes verified
release archives for distill-fs and ADX. Their submodules provide source
references. Check the actual build inputs before drawing conclusions from a
source change. The SDK dependency is pinned in [package metadata](sdk/python/pyproject.toml).

## Protect deployments and credentials

- Inspect an existing profile before reuse. For unattended configuration,
  choose a named `ENV` and pass settings explicitly. Use `FORCE=1` only with
  explicit approval to overwrite the generated configuration.
- Show the plan and obtain explicit user approval before `make deploy` or
  `make destroy`. The same requirement applies to `AUTO_APPROVE=1`.
- Keep `.akernel/`, custom data directories, Terraform state, kubeconfigs,
  keys, tokens, signing seeds, private registry settings and debug artifacts
  out of commits. `make deploy`, `make token` and `make print-env` can print
  credentials. Protect their output and keep values out of logs, issues
  and chat. Use protected files for handoff when explicitly requested.

## Test

Run commands from the repository root. See the [Makefile](Makefile) for all targets.
Select checks by the behavior affected and report what ran and any gaps.

| Scope | Local checks |
| --- | --- |
| SDK and CLI | `make sdk-test` for unit tests, `make sdk-check` for tests, lint and types |
| Build helpers and payload validation | `make build-helper-test` |
| Deployment scripts and templates | `make deploy-script-check` |
| Standalone or kind lifecycle | `make deploy-standalone-test` or `make deploy-kind-test` |
| Chart, provider, ingress or storage contracts | [Deployment checks](deploy/AGENTS.md#verification) |
| Documentation only | Check changed links, anchors and command names against this revision, then run `git diff --check` |

Keep offline checks separate from live validation. Use an appropriate
deployed backend for `make e2e`. Confirm ownership and prerequisites before
running tests that create, replace or delete workloads.

## Maintenance Rules

- Keep this file tool-neutral and link compatibility files here. Update the
  relevant guidance in the same change as a layout, public API, command,
  platform or operational change. Keep detailed usage with its component.
- Scope guides to their source revision. Keep pins in manifests, release
  history in release notes, and actual versions, digests and test results
  in qualification evidence. Leave temporary branch and CI status in PRs.
- Use Conventional Commits and sign with `git commit -s` for DCO. Write a
  concise subject, a blank line and a wrapped prose body explaining the
  change and its purpose. Include only intended files.
