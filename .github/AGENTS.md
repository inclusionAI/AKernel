# CI and releases

Follow the [repository rules](../AGENTS.md) for approvals and credentials.
Treat published tags and distributions as immutable. Check the triggering
event, repository, ref and tested artifact before changing a publish path.

## All-in-one image

- [CI](workflows/ci.yml) tests a Linux/amd64 runsc image. Keep Kata,
  Firecracker, virtiofsd and runc out of that image and verify its contents
  before E2E. Check the effective [build profile](../builder/README.md#default-execd-and-envd-runtime)
  separately from route activation and operator build defaults.
- Keep the SDK, distribution, deployment and standalone E2E gates. Trust the
  generated public certificate with `SSL_CERT_FILE` and enable
  `AKERNEL_VERIFY_TLS=1`. Preserve hostname checks, unbuffered examples and
  the longer Dockerfile example timeout. Its core checks need no package mirror.
- Only pushes to `inclusionAI/AKernel` main may transfer and publish the
  tested image as `akerneldev/all-in-one:latest`. Skip PRs, forks, superseded
  commits and historical tags. Keep Docker Hub credentials in Actions.
- Export the tested image after E2E and teardown succeed. Download by
  artifact ID and compare its image ID with the E2E output. Never rebuild
  in the publish job. Preserve main builds and the existing publication lock
  with `queue: max`. Under that lock, check main before download and again
  immediately before push. Fail on errors. Retry the publish job while the
  artifact exists, otherwise rebuild and retest through the entire workflow.

## Python SDK

- [Release validation](workflows/release-python.yml) must match the tag to
  [package metadata](../sdk/python/pyproject.toml). Use `vX.Y.ZrcN` on
  `develop` with prerelease enabled and `vX.Y.Z` on `main` with it disabled.
  Check ancestry. Candidate fixes need a new RC.
- Source installs, PR checks and publication resolve the same declared
  dependencies from the configured index. Keep wheel and sdist checks in
  the [shared action](actions/python-distributions/). Install each artifact
  in a separate clean environment and verify dependencies, isolated imports,
  version and CLI behavior.
- Publish from the GitHub Release through the PyPI trusted publisher in the
  `pypi` environment. Keep PyPI passwords and API tokens out of the repository.

For PVM workflow changes, follow the [PVM build and qualification rules](../builder/AGENTS.md#pvm).
