#!/usr/bin/env python3
# Copyright (c) 2026 Ant Group Corporation.
# SPDX-License-Identifier: Apache-2.0
"""Check image build arguments, release pins and runtime packaging without Docker builds."""

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
PROXY_NAMES = (
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
)
APT_MIRROR_NAMES = (
    "AKERNEL_APT_UBUNTU_MIRROR", "AKERNEL_APT_UBUNTU_PORTS_MIRROR",
    "AKERNEL_APT_DEBIAN_MIRROR", "AKERNEL_APT_DEBIAN_SECURITY_MIRROR",
)
DOWNLOAD_SOURCE_NAMES = (
    *APT_MIRROR_NAMES, "AKERNEL_BUILD_MIRROR", "PIP_INDEX_URL", "GOPROXY",
    "UV_DEFAULT_INDEX", "UV_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_TRUSTED_HOST",
    "GOSUMDB", "GONOSUMDB", "GONOPROXY", "GOPRIVATE",
    "OTELCOL_CONTRIB_URL", "OTELCOL_CONTRIB_SHA256",
)
AMBIENT_BUILD_NAMES = (
    *PROXY_NAMES, *DOWNLOAD_SOURCE_NAMES,
    "BASH_ENV", "ENV", "BASHOPTS", "SHELLOPTS", "CDPATH", "GLOBIGNORE",
    "RUNTIME_PROFILE", "DOCKER_DEFAULT_PLATFORM", "DOCKER_BUILDKIT",
    "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP",
)
AMBIENT_BUILD_PREFIXES = (
    "AKERNEL_", "ADX_EXECD_", "OPEN_YR_CORE_", "ADX_", "GVISOR_", "RUNC_",
    "FIRECRACKER_", "DISTILL_FS_", "BASH_FUNC_",
)


class BuildImageTests(unittest.TestCase):
    def test_execd_erofs_omits_xattrs_for_runsc(self):
        if sys.platform != "linux" or not shutil.which("dump.erofs"):
            self.skipTest("requires Linux and erofs-utils")
        usage = subprocess.run(["dump.erofs", "--help"], text=True, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT)
        if "--path" not in usage.stdout:
            self.skipTest("requires dump.erofs with --path support")

        rootfs = self.root / "rootfs"
        rootfs.mkdir()
        probe = rootfs / "probe"
        probe.write_bytes(b"#!/bin/sh\nexit 0\n")
        probe.chmod(0o755)
        for path in (rootfs, probe):
            os.setxattr(path, "user.akernel", b"test")

        # Verify that the toolchain would otherwise store the fixture's xattrs.
        control = self.root / "control.img"
        runtime = self.root / "runtime.img"
        builder = ROOT / "builder/scripts/build-runtime-erofs.sh"
        subprocess.run(["mkfs.erofs", "-E", "noinline_data", control, rootfs],
                       check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["sh", builder, runtime, rootfs], check=True, stdout=subprocess.DEVNULL)

        def inode(image, path):
            return subprocess.check_output(["dump.erofs", f"--path={path}", image], text=True)

        for path in ("/", "/probe"):
            with self.subTest(path=path):
                self.assertRegex(inode(control, path), r"Xattr size:\s*[1-9]\d*\b")
                self.assertRegex(inode(runtime, path), r"Xattr size:\s*0\b")
        self.assertRegex(inode(runtime, "/probe"), r"Access:\s*0755\b")

    def test_runtime_selection_is_forwarded_to_the_node_build(self):
        for enabled, expected, target in ((None, "execd", "runtime-execd"),
                                          ("false", "execd", "runtime-execd"),
                                          ("true", "execd-envd", "runtime-e2b")):
            with self.subTest(enabled=enabled):
                result = self.run_helper(AKERNEL_ENABLE_E2B=enabled)
                self.assertEqual(result.returncode, 0, result.stdout)
                runtime, node = self.docker_calls()[-2:]
                self.assertEqual(runtime[runtime.index("--target") + 1], target)
                self.assertEqual(self.build_arguments(runtime)["ADX_EXECD_SHA256"], "4" * 64)
                self.assertEqual(self.build_arguments(node)["AKERNEL_RUNTIME_PROFILE"], expected)

    def test_amd64_default_uses_e2b_only_with_builtin_pins(self):
        for overrides, target, profile in (
                ((), "runtime-e2b", "execd-envd"),
                (("ADX_RELEASE",), "runtime-execd", "execd"),
                (("ADX_EXECD",), "runtime-execd", "execd"),
                (("ADX_RELEASE", "ADX_EXECD"), "runtime-execd", "execd")):
            with self.subTest(overrides=overrides):
                defaults = {f"{name}_{field}": None for name in ("ADX_RELEASE", "ADX_EXECD")
                            if name not in overrides for field in ("URL", "SHA256")}
                result = self.run_helper(AKERNEL_TARGETARCH="amd64", **defaults)
                self.assertEqual(result.returncode, 0, result.stdout)
                runtime, node = self.docker_calls()[-2:]
                self.assertIn(target, runtime)
                self.assertEqual(self.build_arguments(node)["AKERNEL_RUNTIME_PROFILE"], profile)
                self.assertEqual("ADX_EXECD_URL" in self.build_arguments(runtime), "ADX_EXECD" in overrides)
                self.assertEqual("ADX_RELEASE_URL" in self.build_arguments(node), "ADX_RELEASE" in overrides)

    def test_e2b_rejects_one_sided_overrides_and_invalid_switch(self):
        for changes in ({"AKERNEL_ENABLE_E2B": "yes"},
                        {"AKERNEL_ENABLE_E2B": "true", "ADX_EXECD_URL": None,
                         "ADX_EXECD_SHA256": None},
                        {"AKERNEL_ENABLE_E2B": "true", "ADX_RELEASE_URL": None,
                         "ADX_RELEASE_SHA256": None}):
            with self.subTest(changes=changes):
                self.assertNotEqual(self.run_helper(**changes, AKERNEL_TARGETARCH="amd64").returncode, 0)
                self.assertFalse(self.docker_calls())

    def test_node_dind_mount_is_self_contained(self):
        dockerfile = (ROOT / "builder/node.Dockerfile").read_text()
        stage = dockerfile.split(" AS dind-bridge\n", 1)[1]
        bridge, tools = stage.split("FROM scratch AS dind-tools\n", 1)
        self.assertIn("COPY --chmod=0755 builder/dind/start-docker /out/", bridge)
        self.assertIn("COPY --chmod=0644 builder/dind/containerd.toml builder/dind/daemon.json /out/", bridge)
        self.assertIn("sha256sum akernel-image-bridge start-docker containerd.toml daemon.json > SHA256SUMS", bridge)
        self.assertIn("COPY --from=dind-bridge /out/ /", tools.split("\nFROM ", 1)[0])
        self.assertIn("COPY --from=dind-tools / /opt/akernel/dind/", dockerfile)

    def test_gvisor_download_keeps_http11_and_archive_verification(self):
        dockerfile = (ROOT / "builder/node.Dockerfile").read_text()
        gvisor = dockerfile.split("AS gvisor-runtime", 1)[1].split("\nFROM ", 1)[0]
        self.assertIn("curl -fSL --http1.1 --retry", gvisor)
        self.assertIn('"${GVISOR_URL}" -o "${asset}"', gvisor)
        self.assertIn('"${GVISOR_SHA512}" /gvisor', gvisor)

    def test_gvisor_verification_accepts_dynamic_helpers(self):
        dockerfile = (ROOT / "builder/node.Dockerfile").read_text()
        gvisor = dockerfile.split("AS gvisor-runtime", 1)[1].split("\nFROM ", 1)[0]
        for required in (
            "/gvisor/runsc",
            "/gvisor/containerd-shim-runsc-v1",
            "/gvisor/gvisor-bin/gvisor_sentry",
            "/gvisor/gvisor-bin/*",
            'verify-elf-arch.sh "${binary}" "${TARGETARCH}"',
        ):
            self.assertIn(required, gvisor)
        for hardcoded in (
            "checkpointgofer",
            "gvisor-sentry-prewarmer",
            "runsc-fd-parking",
            "runsc-metric-server",
        ):
            self.assertNotIn(hardcoded, gvisor)

        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        verify_step = workflow.split("Verify gVisor-only runtime payload", 1)[1].split(
            "Start standalone AKernel", 1
        )[0]
        for required in (
            "/usr/local/bin/runsc",
            "/usr/local/bin/containerd-shim-runsc-v1",
            "/usr/local/bin/gvisor-bin/gvisor_sentry",
            "/usr/local/bin/gvisor-bin/*",
            "/usr/local/bin/.gvisor-version",
            "EXPECTED_GVISOR_RELEASE",
        ):
            self.assertIn(required, verify_step)
        for hardcoded in (
            "checkpointgofer",
            "gvisor-sentry-prewarmer",
            "runsc-fd-parking",
            "runsc-metric-server",
        ):
            self.assertNotIn(hardcoded, verify_step)

    def test_gvisor_identity_file_contract_and_packaging(self):
        dockerfile = (ROOT / "builder/node.Dockerfile").read_text()
        gvisor = dockerfile.split("AS gvisor-runtime", 1)[1].split("\nFROM ", 1)[0]
        final_stage = dockerfile.rsplit("\nFROM ", 1)[1]

        self.assertIn(
            "COPY src/sandboxd/third_party/runtime-versions.env /usr/local/libexec/runtime-versions.env",
            gvisor,
        )
        for required in (
            "/gvisor/.gvisor-version",
            "/gvisor/.gvisor-archive-sha512",
            "^[A-Za-z0-9._+-]+$",
            "chmod 0644 /gvisor/.gvisor-version",
            "for binary in /gvisor/runsc /gvisor/containerd-shim-runsc-v1 /gvisor/gvisor-bin/*; do",
        ):
            self.assertIn(required, gvisor)
        self.assertNotIn("for binary in /gvisor/*", gvisor)

        for required in (
            "COPY --from=gvisor-runtime /gvisor/ /usr/local/bin/",
            "test ! -L /usr/local/bin/.gvisor-version",
            "test -f /usr/local/bin/.gvisor-version",
            "chmod 0644 /usr/local/bin/.gvisor-version",
            "/usr/local/bin/.gvisor-archive-sha512",
        ):
            self.assertIn(required, final_stage)

    def _run_gvisor_stage_script(
        self,
        *,
        gvisor_release=None,
        manifest_release="release-20261012.0-akernel.11",
        preexisting_version=None,
        preexisting_version_symlink=False,
        preexisting_sha512=None,
        preexisting_sha512_symlink=False,
        helpers=("gvisor_sentry", "extra-helper"),
    ):
        dockerfile = (ROOT / "builder/node.Dockerfile").read_text()
        gvisor = dockerfile.split("AS gvisor-runtime", 1)[1].split("\nFROM ", 1)[0]
        run_marker = "RUN --mount=from=build-tools,source=/apt-get-update.sh,target=/tmp/apt-get-update.sh \\\n"
        run_body = gvisor.split(run_marker, 1)[1]
        lines = []
        for raw_line in run_body.splitlines():
            if any(
                token in raw_line
                for token in (
                    "sh /tmp/apt-get-update.sh;",
                    "apt-get install -y",
                    "rm -rf /var/lib/apt/lists/*;",
                    "curl -fSL",
                    '"${GVISOR_URL}" -o "${asset}";',
                )
            ):
                continue
            lines.append(raw_line)
        # Dockerfile line continuations join consecutive lines into one shell line.
        joined_lines = []
        current = ""
        for line in lines:
            stripped = line.rstrip()
            if stripped.endswith("\\"):
                current += stripped[:-1] + " "
            else:
                current += stripped
                joined_lines.append(current)
                current = ""
        if current:
            joined_lines.append(current)
        script = "\n".join(joined_lines) + "\n"

        sandbox = Path(tempfile.mkdtemp(prefix="akernel-gvisor-stage-"))
        self.addCleanup(shutil.rmtree, sandbox, True)
        libexec = sandbox / "libexec"
        libexec.mkdir()
        gvisor_dir = sandbox / "gvisor"
        elf_log = sandbox / "elf-checked.log"
        asset_path = sandbox / "archive.tar.bz2"
        asset_path.write_bytes(b"fake-archive")

        manifest_lines = []
        if manifest_release is not None:
            manifest_lines.append(f"GVISOR_RELEASE={manifest_release}")
        (libexec / "runtime-versions.env").write_text("\n".join(manifest_lines) + "\n")

        verify_script = libexec / "verify-elf-arch.sh"
        verify_script.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            f'printf "%s %s\\n" "$1" "$2" >> "{elf_log}"\n'
        )
        verify_script.chmod(0o755)

        install_lines = [
            "#!/usr/bin/env bash",
            "set -euo pipefail",
            'dest="$3"',
            'mkdir -p "$dest/gvisor-bin"',
            'printf "#!/bin/sh\\necho release-20261012.0-akernel.10-1-ga850a1b65ee4\\n" > "$dest/runsc"',
            'printf "#!/bin/sh\\nexit 0\\n" > "$dest/containerd-shim-runsc-v1"',
            'chmod 0755 "$dest/runsc" "$dest/containerd-shim-runsc-v1"',
        ]
        for helper in helpers:
            install_lines.append(f'printf "#!/bin/sh\\nexit 0\\n" > "$dest/gvisor-bin/{helper}"')
            install_lines.append(f'chmod 0755 "$dest/gvisor-bin/{helper}"')
        if preexisting_version_symlink:
            install_lines.append(
                f'printf "%s\\n" {shlex.quote(preexisting_version or manifest_release)} > "$dest/version-target"'
            )
            install_lines.append('ln -s "$dest/version-target" "$dest/.gvisor-version"')
        elif preexisting_version is not None:
            install_lines.append(f'printf "%s" {shlex.quote(preexisting_version)} > "$dest/.gvisor-version"')
            install_lines.append('chmod 0600 "$dest/.gvisor-version"')
        if preexisting_sha512_symlink:
            install_lines.append('printf "%s\\n" "' + ("a" * 128) + '" > "$dest/sha-target"')
            install_lines.append('ln -s "$dest/sha-target" "$dest/.gvisor-archive-sha512"')
        elif preexisting_sha512 is not None:
            install_lines.append(f'printf "%s" {shlex.quote(preexisting_sha512)} > "$dest/.gvisor-archive-sha512"')
            install_lines.append('chmod 0600 "$dest/.gvisor-archive-sha512"')

        install_script = libexec / "install-gvisor.sh"
        install_script.write_text("\n".join(install_lines) + "\n")
        install_script.chmod(0o755)

        script = script.replace("/tmp/gvisor.tar.bz2", str(asset_path))
        script = script.replace("/usr/local/libexec", str(libexec))
        script = re.sub(r"(?<![A-Za-z0-9._-])/gvisor(?=/|\s|;|$)", str(gvisor_dir), script)
        env = {
            "PATH": os.environ["PATH"],
            "TARGETARCH": "amd64",
            "GVISOR_URL": "https://example.test/gvisor-amd64.tar.bz2",
            "GVISOR_SHA512": "a" * 128,
        }
        if gvisor_release is not None:
            env["GVISOR_RELEASE"] = gvisor_release

        result = subprocess.run(
            ["/bin/sh", "-c", script],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        checked = elf_log.read_text().splitlines() if elf_log.exists() else []
        return result, gvisor_dir, checked

    def test_gvisor_stage_writes_identity_and_skips_metadata_in_elf_checks(self):
        result, gvisor_dir, checked = self._run_gvisor_stage_script(
            gvisor_release="release-20261012.0-akernel.11",
            manifest_release="release-20261012.0-akernel.10",
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        version_file = gvisor_dir / ".gvisor-version"
        self.assertTrue(version_file.is_file())
        self.assertFalse(version_file.is_symlink())
        self.assertEqual(version_file.read_text(), "release-20261012.0-akernel.11\n")
        self.assertEqual(version_file.stat().st_mode & 0o777, 0o644)
        checked_paths = [line.split(" ", 1)[0] for line in checked]
        self.assertCountEqual(
            checked_paths,
            [
                str(gvisor_dir / "runsc"),
                str(gvisor_dir / "containerd-shim-runsc-v1"),
                str(gvisor_dir / "gvisor-bin/gvisor_sentry"),
                str(gvisor_dir / "gvisor-bin/extra-helper"),
            ],
        )
        self.assertFalse(any(".gvisor-" in path for path in checked_paths))

    def test_gvisor_stage_falls_back_to_runtime_versions_env(self):
        for release_arg in (None, ""):
            with self.subTest(release_arg=release_arg):
                result, gvisor_dir, _ = self._run_gvisor_stage_script(
                    gvisor_release=release_arg,
                    manifest_release="release-20261012.0-akernel.10",
                )
                self.assertEqual(result.returncode, 0, result.stdout)
                version_file = gvisor_dir / ".gvisor-version"
                self.assertEqual(version_file.read_text(), "release-20261012.0-akernel.10\n")
                self.assertEqual(version_file.stat().st_mode & 0o777, 0o644)

    def test_gvisor_stage_reconciles_preexisting_identity_and_preserves_sha512(self):
        sha_content = ("a" * 128) + "\n"
        result, gvisor_dir, checked = self._run_gvisor_stage_script(
            gvisor_release="release-20261222.0-akernel.1",
            preexisting_version="release-20261222.0-akernel.1\n",
            preexisting_sha512=sha_content,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        version_file = gvisor_dir / ".gvisor-version"
        sha_file = gvisor_dir / ".gvisor-archive-sha512"
        self.assertEqual(version_file.read_text(), "release-20261222.0-akernel.1\n")
        self.assertEqual(version_file.stat().st_mode & 0o777, 0o644)
        self.assertEqual(sha_file.read_text(), sha_content)
        self.assertEqual(sha_file.stat().st_mode & 0o777, 0o644)
        self.assertFalse(any(".gvisor-" in line for line in checked))

    def test_gvisor_stage_rejects_invalid_or_mismatched_identity(self):
        cases = (
            {"gvisor_release": "", "manifest_release": ""},
            {"gvisor_release": "bad release"},
            {"gvisor_release": "bad/release"},
            {"gvisor_release": "line1\nline2"},
            {
                "gvisor_release": "release-20261012.0-akernel.11",
                "preexisting_version": "release-20261012.0-akernel.10\n",
            },
            {
                "gvisor_release": "release-20261012.0-akernel.11",
                "preexisting_version": "release-20261012.0-akernel.11\nextra\n",
            },
            {
                "gvisor_release": "release-20261012.0-akernel.11",
                "preexisting_version_symlink": True,
            },
            {
                "gvisor_release": "release-20261012.0-akernel.11",
                "preexisting_sha512_symlink": True,
            },
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                result, _, _ = self._run_gvisor_stage_script(**kwargs)
                self.assertNotEqual(result.returncode, 0, result.stdout)

    def test_ci_gvisor_payload_check_validates_version_file(self):
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        verify_step = workflow.split("Verify gVisor-only runtime payload", 1)[1].split(
            "Start standalone AKernel", 1
        )[0]
        match = re.search(r"-euc '([^']+)'", verify_step, re.DOTALL)
        self.assertIsNotNone(match, "expected bash -euc payload script in ci.yml")
        ci_script = match.group(1)

        def run_ci_check(
            *,
            expected="release-20261012.0-akernel.10",
            version_content="release-20261012.0-akernel.10\n",
            version_mode=0o644,
            version_symlink=False,
            include_sha512=False,
        ):
            sandbox = Path(tempfile.mkdtemp(prefix="akernel-ci-payload-"))
            self.addCleanup(shutil.rmtree, sandbox, True)
            dind_dir = sandbox / "opt/akernel/dind"
            dind_dir.mkdir(parents=True)
            dind_sums = []
            for name, mode in (
                ("akernel-image-bridge", 0o755),
                ("start-docker", 0o755),
                ("containerd.toml", 0o644),
                ("daemon.json", 0o644),
            ):
                content = f"# fixture {name}\n".encode()
                entry = dind_dir / name
                entry.write_bytes(content)
                entry.chmod(mode)
                dind_sums.append(f"{hashlib.sha256(content).hexdigest()}  {name}")
            (dind_dir / "SHA256SUMS").write_text("\n".join(dind_sums) + "\n")
            usr_local_bin = sandbox / "usr/local/bin"
            gvisor_bin = usr_local_bin / "gvisor-bin"
            gvisor_bin.mkdir(parents=True)
            for path in (
                usr_local_bin / "runsc",
                usr_local_bin / "containerd-shim-runsc-v1",
                gvisor_bin / "gvisor_sentry",
            ):
                path.write_text("#!/bin/sh\nexit 0\n")
                path.chmod(0o755)
            version_file = usr_local_bin / ".gvisor-version"
            if version_symlink:
                target = usr_local_bin / "target-ver"
                target.write_text(version_content)
                version_file.symlink_to(target)
            elif version_content is not None:
                version_file.write_text(version_content)
                version_file.chmod(version_mode)
            if include_sha512:
                sha_file = usr_local_bin / ".gvisor-archive-sha512"
                sha_file.write_text(("a" * 128) + "\n")
                sha_file.chmod(0o644)

            rewritten = (
                ci_script.replace("/opt/akernel/dind", str(dind_dir))
                .replace("/usr/local/bin", str(usr_local_bin))
                .replace("/opt/kata", str(sandbox / "opt/kata"))
                .replace("/opt/firecracker", str(sandbox / "opt/firecracker"))
            )
            return subprocess.run(
                ["/bin/bash", "-euc", rewritten],
                env={"PATH": os.environ["PATH"], "EXPECTED_GVISOR_RELEASE": expected},
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )

        ok_plain = run_ci_check()
        self.assertEqual(ok_plain.returncode, 0, ok_plain.stdout)
        ok_with_sha = run_ci_check(include_sha512=True)
        self.assertEqual(ok_with_sha.returncode, 0, ok_with_sha.stdout)

        for failure_case in (
            {"version_content": None},
            {"version_content": ""},
            {"version_content": "release-20261012.0-akernel.11\n"},
            {"version_content": "release-20261012.0-akernel.10\nextra\n"},
            {"version_mode": 0o755},
            {"version_symlink": True},
        ):
            with self.subTest(failure_case=failure_case):
                failed = run_ci_check(**failure_case)
                self.assertNotEqual(failed.returncode, 0, failed.stdout)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="akernel-build-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        for relative in ("deploy/scripts/build-image.sh", "deploy/scripts/common.sh"):
            destination = self.root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, destination)
        self.manifest = self.root / "src/sandboxd/third_party/runtime-versions.env"
        self.manifest.parent.mkdir(parents=True)
        self.manifest.write_text(
            "GVISOR_RELEASE=test-release\n"
            "GVISOR_AMD64_URL=https://example.test/gvisor-amd64.tar.bz2\n"
            f"GVISOR_AMD64_SHA512={'a' * 128}\n"
            "GVISOR_ARM64_URL=https://example.test/gvisor-arm64.tar.bz2\n"
            f"GVISOR_ARM64_SHA512={'b' * 128}\n"
            "RUNC_VERSION=9.8.7\n"
            "RUNC_RELEASE_BASE_URL=https://example.test/runc\n"
            f"RUNC_AMD64_SHA256={'c' * 64}\n"
            f"RUNC_ARM64_SHA256={'d' * 64}\n"
            "FIRECRACKER_RELEASE=test-firecracker\n"
            "FIRECRACKER_AMD64_URL=https://example.test/firecracker.tgz\n"
            f"FIRECRACKER_AMD64_SHA256={'e' * 64}\n"
        )
        # Candidate transport/provenance validation has its own sandboxd tests.
        # This fixture exposes distinct pinned PVM fields to check build wiring.
        helper = self.manifest.with_name("prepare-firecracker-pvm.py")
        helper.write_text(
            "import sys\n"
            "if '--fields' in sys.argv:\n"
            " print('v1.16.1-akernel.4')\n"
            f" print('{ '4' * 64 }')\n"
            " print('github-actions://akernel-dev/firecracker/123/firecracker.tgz')\n"
        )
        version = self.root / "src/sandboxd/version/VERSION"
        version.parent.mkdir()
        version.write_text("v1.0.0\n")
        self.distill = self.root / "builder/distill-fs-versions.env"
        self.distill.parent.mkdir()
        self.distill.write_text(
            "DISTILL_FS_RELEASE=v9.8.7\n"
            "DISTILL_FS_AMD64_URL=https://example.test/distill-amd64.tar.gz\n"
            f"DISTILL_FS_AMD64_SHA256={'1' * 64}\n"
            "DISTILL_FS_ARM64_URL=https://example.test/distill-arm64.tar.gz\n"
            f"DISTILL_FS_ARM64_SHA256={'2' * 64}\n"
        )
        self.calls = self.root / "docker-calls.jsonl"
        self.proxy_environments = self.root / "docker-proxy-environments.jsonl"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        docker = bin_dir / "docker"
        docker.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "with open(os.environ['BUILD_TEST_CALLS'], 'a') as output:\n"
            "    output.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"proxy_names = {PROXY_NAMES!r}\n"
            "if os.path.basename(sys.argv[0]) == 'podman':\n"
            "    proxy_names += ('CONTAINER_CONNECTION',)\n"
            "with open(os.environ['BUILD_TEST_PROXY_ENVIRONMENTS'], 'a') as output:\n"
            "    output.write(json.dumps({name: os.environ.get(name) "
            "for name in proxy_names}) + '\\n')\n"
        )
        docker.chmod(0o755)
        (bin_dir / "podman").symlink_to(docker)
        git = bin_dir / "git"
        git.write_text(
            "#!/bin/sh\n"
            "case \"$*\" in\n"
            "  *--is-inside-work-tree*) echo true ;;\n"
            "  *rev-parse*) echo aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa ;;\n"
            "  *describe*) echo v1.0.0 ;;\n"
            "esac\n"
        )
        git.chmod(0o755)
        uname = bin_dir / "uname"
        uname.write_text("#!/bin/sh\necho riscv64\n")
        uname.chmod(0o755)
        self.environment = {
            key: value for key, value in os.environ.items()
            if not key.startswith(AMBIENT_BUILD_PREFIXES)
            and key not in AMBIENT_BUILD_NAMES
        }
        self.environment.update(
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            BUILD_TEST_CALLS=str(self.calls),
            BUILD_TEST_PROXY_ENVIRONMENTS=str(self.proxy_environments),
            AKERNEL_TARGETARCH="arm64",
            AKERNEL_ENABLE_KATA="false",
            AKERNEL_ENABLE_FIRECRACKER="false",
            AKERNEL_ENABLE_RUNC="true",
            ADX_RELEASE_URL="https://example.test/adx-release.tar.gz",
            ADX_RELEASE_SHA256="3" * 64,
            ADX_EXECD_URL="https://example.test/adx-execd.tar.gz",
            ADX_EXECD_SHA256="4" * 64,
        )

    def run_helper(self, *arguments, **environment):
        child_environment = {**self.environment, **environment}
        child_environment = {
            key: value for key, value in child_environment.items() if value is not None
        }
        return subprocess.run(
            ["/bin/bash", str(self.root / "deploy/scripts/build-image.sh"),
             "--repository", "test/all-in-one", "--tag", "test", *arguments],
            env=child_environment,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )

    def docker_calls(self):
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def docker_proxy_environments(self):
        if not self.proxy_environments.exists():
            return []
        return [json.loads(line) for line in self.proxy_environments.read_text().splitlines()]

    def build_arguments(self, call):
        return dict(call[index + 1].split("=", 1)
                    for index, value in enumerate(call[:-1])
                    if value == "--build-arg" and "=" in call[index + 1])

    def write_profile(self, **values):
        profile = self.root / ".akernel/test/config.env"
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text(
            "IMAGE_REPOSITORY=profile/all-in-one\nIMAGE_TAG=profile\n"
            + "".join(f"{key}={value}\n" for key, value in values.items())
        )

    def test_fixture_ignores_ambient_shell_and_build_configuration(self):
        startup = self.root / "ambient-startup.sh"
        startup.write_text("exit 47\n")
        leaked = {
            "BASH_ENV": str(startup), "ENV": str(startup),
            "DOCKER_DEFAULT_PLATFORM": "PRIVATE_INVALID_VALUE", "DOCKER_BUILDKIT": "0",
            "AKERNEL_TARGETARCH": "PRIVATE_INVALID_VALUE", "RUNTIME_PROFILE": "python",
            "ADX_EXECD_URL": "https://private-override.invalid/execd",
            "ADX_RELEASE_URL": "https://private-override.invalid/release",
            "GVISOR_UNSELECTED_PIN": "PRIVATE_INVALID_VALUE",
            "RUNC_UNSELECTED_PIN": "PRIVATE_INVALID_VALUE",
            "FIRECRACKER_UNSELECTED_PIN": "PRIVATE_INVALID_VALUE",
            "DISTILL_FS_UNSELECTED_PIN": "PRIVATE_INVALID_VALUE",
            "HTTP_PROXY": "https://private-proxy.invalid",
            "AKERNEL_BUILD_MIRROR": "PRIVATE_INVALID_VALUE",
            "AKERNEL_APT_UBUNTU_MIRROR": "https://private-mirror.invalid/ubuntu",
            "PIP_INDEX_URL": "https://private-mirror.invalid/simple",
            "GOPROXY": "https://private-mirror.invalid/go",
            "OTELCOL_CONTRIB_URL": "https://private-override.invalid/otelcol.tar.gz",
            "OTELCOL_CONTRIB_SHA256": "PRIVATE_INVALID_VALUE",
        }
        fixture = BuildImageTests("test_arm64_runc_uses_matching_pins_and_platforms")
        self.addCleanup(fixture.doCleanups)
        with mock.patch.dict(os.environ, leaked):
            fixture.setUp()
        for name in leaked:
            if name in ("AKERNEL_TARGETARCH", "ADX_RELEASE_URL", "ADX_EXECD_URL"):
                self.assertNotEqual(fixture.environment[name], leaked[name])
            else:
                self.assertNotIn(name, fixture.environment)
        result = fixture.run_helper()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(fixture.docker_calls()), 2)
        self.assertNotIn("private-override.invalid", result.stdout)
        self.assertNotIn("private-proxy.invalid", result.stdout)

    def test_arm64_runc_uses_matching_pins_and_platforms(self):
        result = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stdout)
        runtime, node = self.docker_calls()
        for call in (runtime, node):
            self.assertEqual(call[:3], ["build", "--platform", "linux/arm64"])
        self.assertIn("runtime-execd", runtime)
        self.assertIn("RUNC_VERSION=9.8.7", node)
        self.assertIn("RUNC_RELEASE_BASE_URL=https://example.test/runc", node)
        self.assertIn(f"RUNC_SHA256={'d' * 64}", node)
        self.assertIn(f"GVISOR_SHA512={'b' * 128}", node)
        self.assertIn("GVISOR_URL=https://example.test/gvisor-arm64.tar.bz2", node)
        self.assertIn(f"DISTILL_FS_SHA256={'2' * 64}", node)
        self.assertIn("DISTILL_FS_URL=https://example.test/distill-arm64.tar.gz", node)
        self.assertIn("AKERNEL_ENABLE_RUNC=true", node)

    def test_amd64_preserves_vm_payloads_and_matching_pins(self):
        result = self.run_helper(
            AKERNEL_TARGETARCH="x86_64", AKERNEL_ENABLE_KATA="true",
            AKERNEL_ENABLE_FIRECRACKER="true",
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        runtime, node = self.docker_calls()
        for call in (runtime, node):
            self.assertEqual(call[:3], ["build", "--platform", "linux/amd64"])
        self.assertIn(f"RUNC_SHA256={'c' * 64}", node)
        self.assertIn(f"GVISOR_SHA512={'a' * 128}", node)
        self.assertIn(f"DISTILL_FS_SHA256={'1' * 64}", node)
        self.assertIn("AKERNEL_ENABLE_KATA=true", node)
        self.assertIn("AKERNEL_ENABLE_FIRECRACKER=true", node)

    def test_pvm_guest_profile_uses_manifest_pins(self):
        result = self.run_helper(
            AKERNEL_TARGETARCH="amd64", AKERNEL_ENABLE_FIRECRACKER="true",
            FIRECRACKER_KERNEL_PROFILE="pvm",
            FIRECRACKER_RELEASE="PRIVATE_INVALID_VALUE",
            FIRECRACKER_AMD64_URL="https://private-override.invalid/firecracker",
            FIRECRACKER_AMD64_SHA256="f" * 64,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        node = self.docker_calls()[1]
        self.assertIn("FIRECRACKER_KERNEL_PROFILE=pvm", node)
        self.assertIn("FIRECRACKER_RELEASE=v1.16.1-akernel.4", node)
        self.assertIn("FIRECRACKER_AMD64_URL=github-actions://akernel-dev/firecracker/123/firecracker.tgz", node)
        self.assertIn(f"FIRECRACKER_AMD64_SHA256={'4' * 64}", node)
        self.assertNotIn("PRIVATE_INVALID_VALUE", json.dumps(node))
        self.assertNotIn("private-override.invalid", json.dumps(node))

    def test_invalid_guest_profile_fails_before_build(self):
        result = self.run_helper(FIRECRACKER_KERNEL_PROFILE="invalid")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FIRECRACKER_KERNEL_PROFILE must be kvm or pvm", result.stdout)
        self.assertEqual(self.docker_calls(), [])

    def test_arm64_rejects_pvm_guest_profile_before_build(self):
        result = self.run_helper(FIRECRACKER_KERNEL_PROFILE="pvm")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("PVM guest profile requires linux/amd64", result.stdout)
        self.assertEqual(self.docker_calls(), [])

    def test_target_precedence_and_stable_amd64_default(self):
        cases = (
            ({"AKERNEL_TARGETARCH": None}, "amd64"),
            ({"AKERNEL_TARGETARCH": None, "DOCKER_DEFAULT_PLATFORM": ""}, "amd64"),
            ({"AKERNEL_TARGETARCH": None, "DOCKER_DEFAULT_PLATFORM": "linux/amd64"}, "amd64"),
            ({"AKERNEL_TARGETARCH": None, "DOCKER_DEFAULT_PLATFORM": "linux/arm64"}, "arm64"),
            ({"AKERNEL_TARGETARCH": "amd64", "DOCKER_DEFAULT_PLATFORM": "linux/arm64"}, "amd64"),
            ({"AKERNEL_TARGETARCH": "aarch64", "DOCKER_DEFAULT_PLATFORM": "linux/amd64"}, "arm64"),
            ({"DOCKER_DEFAULT_PLATFORM": "PRIVATE_INVALID_VALUE"}, "arm64"),
        )
        for environment, architecture in cases:
            with self.subTest(environment=environment):
                result = self.run_helper(**environment)
                self.assertEqual(result.returncode, 0, result.stdout)
                for call in self.docker_calls()[-2:]:
                    self.assertEqual(call[:3], ["build", "--platform", f"linux/{architecture}"])
        self.assertEqual(len(self.docker_calls()), 2 * len(cases))

    def test_saved_profile_does_not_change_the_caller_platform(self):
        self.write_profile(AKERNEL_TARGETARCH="s390x", DOCKER_DEFAULT_PLATFORM="PRIVATE_INVALID_VALUE")
        result = self.run_helper("--env", "test")
        self.assertEqual(result.returncode, 0, result.stdout)
        for call in self.docker_calls():
            self.assertEqual(call[:3], ["build", "--platform", "linux/arm64"])

    def test_invalid_docker_default_platform_fails_before_build(self):
        for platform in ("linux/arm64/v8", "linux/amd64,linux/arm64", "windows/amd64",
                         "amd64", "PRIVATE_INVALID_VALUE"):
            with self.subTest(platform=platform):
                result = self.run_helper(AKERNEL_TARGETARCH=None, DOCKER_DEFAULT_PLATFORM=platform)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("DOCKER_DEFAULT_PLATFORM must be linux/amd64 or linux/arm64", result.stdout)
                self.assertNotIn("PRIVATE_INVALID_VALUE", result.stdout)
                self.assertEqual(self.docker_calls(), [])

    def test_disabled_buildkit_fails_before_build(self):
        for architecture in ("amd64", "arm64"):
            with self.subTest(architecture=architecture):
                result = self.run_helper(AKERNEL_TARGETARCH=architecture, DOCKER_BUILDKIT="0")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("image builds require BuildKit", result.stdout)
                self.assertEqual(self.docker_calls(), [])

    def test_explicit_buildkit_is_supported(self):
        result = self.run_helper(DOCKER_BUILDKIT="1")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self.docker_calls()), 2)

    def test_podman_builds_both_images_on_the_selected_connection(self):
        self.write_profile(AKERNEL_ENABLE_RUNC="true")
        result = self.run_helper(
            "--builder", "podman", "--env", "test", DOCKER_BUILDKIT="0",
            CONTAINER_CONNECTION="local-rootless", HTTPS_PROXY="https://proxy.invalid",
            AKERNEL_ENABLE_RUNC=None,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        runtime, node = self.docker_calls()
        for env, call in zip(self.docker_proxy_environments(), (runtime, node), strict=True):
            self.assertEqual(env["CONTAINER_CONNECTION"], "local-rootless")
            self.assertEqual(call[0], "build")
            self.assertIn("--http-proxy=false", call)
            self.assertNotIn("HTTPS_PROXY", call)
            self.assertNotIn("proxy.invalid", " ".join(call))
            self.assertEqual(call[call.index("--platform") + 1], "linux/arm64")
            self.assertEqual(self.build_arguments(call)["TARGETARCH"], "arm64")
        runtime_tag = runtime[runtime.index("-t") + 1]
        self.assertEqual(runtime_tag, "localhost/akernel-runtime:test")
        self.assertEqual(self.build_arguments(node)["AKERNEL_RUNTIME_IMAGE"], runtime_tag)
        self.assertEqual(self.build_arguments(node)["AKERNEL_ENABLE_RUNC"], "true")
        self.assertEqual(node[node.index("-t") + 1], "test/all-in-one:test")
        self.assertIn("runtime-execd", runtime)

    def test_invalid_builder_and_podman_proxy_fail_before_build(self):
        for builder, options, error in (
            ("other", {}, "--builder must be docker or podman"),
            ("podman", {"AKERNEL_BUILD_PROXY": "true"}, "only with Docker BuildKit"),
        ):
            with self.subTest(builder=builder):
                result = self.run_helper("--builder", builder, **options)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stdout)
                self.assertFalse(self.docker_calls())

    def test_caller_payload_flags_override_profile(self):
        for profile_values in (
            {"AKERNEL_ENABLE_RUNC": "false", "AKERNEL_ENABLE_KATA": "true",
             "AKERNEL_ENABLE_FIRECRACKER": "true"},
            {name: "PRIVATE_INVALID_VALUE" for name in (
                "AKERNEL_ENABLE_RUNC", "AKERNEL_ENABLE_KATA", "AKERNEL_ENABLE_FIRECRACKER",
            )},
        ):
            with self.subTest(profile_values=profile_values):
                self.write_profile(**profile_values)
                result = self.run_helper("--env", "test")
                self.assertEqual(result.returncode, 0, result.stdout)
                node = self.docker_calls()[-1]
                self.assertIn("AKERNEL_ENABLE_RUNC=true", node)
                self.assertIn("AKERNEL_ENABLE_KATA=false", node)
                self.assertIn("AKERNEL_ENABLE_FIRECRACKER=false", node)

    def test_profile_payload_flags_apply_when_caller_does_not_set_them(self):
        self.write_profile(AKERNEL_ENABLE_RUNC="false", AKERNEL_ENABLE_KATA="false",
                           AKERNEL_ENABLE_FIRECRACKER="false")
        result = self.run_helper(
            "--env", "test", AKERNEL_ENABLE_RUNC=None,
            AKERNEL_ENABLE_KATA=None, AKERNEL_ENABLE_FIRECRACKER=None,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        node = self.docker_calls()[1]
        self.assertIn("AKERNEL_ENABLE_RUNC=false", node)
        self.assertIn("AKERNEL_ENABLE_KATA=false", node)
        self.assertIn("AKERNEL_ENABLE_FIRECRACKER=false", node)

    def test_unset_payload_flags_use_amd64_defaults(self):
        result = self.run_helper(
            AKERNEL_TARGETARCH="amd64", AKERNEL_ENABLE_RUNC=None,
            AKERNEL_ENABLE_KATA=None, AKERNEL_ENABLE_FIRECRACKER=None,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        node = self.docker_calls()[1]
        self.assertIn("AKERNEL_ENABLE_RUNC=true", node)
        self.assertIn("AKERNEL_ENABLE_KATA=true", node)
        self.assertIn("AKERNEL_ENABLE_FIRECRACKER=true", node)

    def test_invalid_payload_flags_fail_after_configuration_merge(self):
        flags = ("AKERNEL_ENABLE_RUNC", "AKERNEL_ENABLE_KATA", "AKERNEL_ENABLE_FIRECRACKER")
        for source in ("caller", "profile"):
            for flag in flags:
                for value in ("", "yes", "PRIVATE_INVALID_VALUE"):
                    with self.subTest(source=source, flag=flag, value=value):
                        self.write_profile(**{name: "false" for name in flags})
                        environment = {"AKERNEL_TARGETARCH": "amd64"}
                        if source == "caller":
                            environment[flag] = value
                        else:
                            self.write_profile(**{name: value if name == flag else "false"
                                                  for name in flags})
                            environment.update({name: None for name in flags})
                        result = self.run_helper("--env", "test", **environment)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(f"{flag} must be true or false", result.stdout)
                        self.assertNotIn("PRIVATE_INVALID_VALUE", result.stdout)
                        self.assertEqual(self.docker_calls(), [])

    def test_arm64_requires_both_native_adx_archives_before_build(self):
        for prefix in ("ADX_RELEASE", "ADX_EXECD"):
            with self.subTest(prefix=prefix):
                result = self.run_helper(**{f"{prefix}_URL": None, f"{prefix}_SHA256": None})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("architecture-matched ADX_RELEASE and ADX_EXECD", result.stdout)
                self.assertEqual(self.docker_calls(), [])

    def test_amd64_uses_dockerfile_adx_pins_without_overrides(self):
        result = self.run_helper(AKERNEL_TARGETARCH="amd64", ADX_RELEASE_URL=None,
                                 ADX_RELEASE_SHA256=None, ADX_EXECD_URL=None,
                                 ADX_EXECD_SHA256=None)
        self.assertEqual(result.returncode, 0, result.stdout)
        runtime, node = map(self.build_arguments, self.docker_calls())
        self.assertNotIn("ADX_EXECD_URL", runtime)
        self.assertNotIn("ADX_RELEASE_URL", node)

    def test_execd_override_reaches_runtime_build(self):
        result = self.run_helper(
            "--adx-execd-url", "https://example.test/execd.tar.gz", "--adx-execd-sha256", "f" * 64,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        runtime = self.docker_calls()[0]
        self.assertIn("ADX_EXECD_URL=https://example.test/execd.tar.gz", runtime)
        self.assertIn(f"ADX_EXECD_SHA256={'f' * 64}", runtime)

    def test_adx_override_and_cli_precedence_reach_builds(self):
        result = self.run_helper(
            "--adx-execd-url", "https://example.test/cli-execd.tar.gz",
            "--adx-execd-sha256", "A" * 64,
            "--adx-release-url", "https://example.test/cli-release.tar.gz",
            "--adx-release-sha256", "F" * 64,
            ADX_EXECD_URL="https://example.test/env-execd.tar.gz", ADX_EXECD_SHA256="b" * 64,
            ADX_RELEASE_URL="https://example.test/env-release.tar.gz",
            ADX_RELEASE_SHA256="c" * 64,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        runtime, node = self.docker_calls()
        self.assertIn("ADX_EXECD_URL=https://example.test/cli-execd.tar.gz", runtime)
        self.assertIn(f"ADX_EXECD_SHA256={'A' * 64}", runtime)
        self.assertIn("ADX_RELEASE_URL=https://example.test/cli-release.tar.gz", node)
        self.assertIn(f"ADX_RELEASE_SHA256={'F' * 64}", node)

    def test_default_official_sources_do_not_override_mirrors_or_release_pins(self):
        for option in ({}, {"AKERNEL_BUILD_MIRROR": "official"}):
            with self.subTest(option=option):
                result = self.run_helper(**option)
                self.assertEqual(result.returncode, 0, result.stdout)
                runtime, node = self.docker_calls()[-2:]
                for call in (runtime, node):
                    arguments = self.build_arguments(call)
                    for name in (*APT_MIRROR_NAMES, "PIP_INDEX_URL", "GOPROXY"):
                        self.assertNotIn(name, arguments)
                pins = self.build_arguments(node)
                self.assertEqual(pins["GVISOR_URL"], "https://example.test/gvisor-arm64.tar.bz2")
                self.assertEqual(pins["GVISOR_SHA512"], "b" * 128)
                self.assertEqual(pins["DISTILL_FS_URL"], "https://example.test/distill-arm64.tar.gz")
                self.assertEqual(pins["DISTILL_FS_SHA256"], "2" * 64)
                self.assertEqual(pins["RUNC_RELEASE_BASE_URL"], "https://example.test/runc")
                self.assertEqual(pins["RUNC_SHA256"], "d" * 64)
                self.assertNotIn("OTELCOL_CONTRIB_URL", pins)
                self.assertNotIn("OTELCOL_CONTRIB_SHA256", pins)

    def test_aliyun_apt_preset_reaches_both_builds_on_each_architecture(self):
        expected = dict(zip(APT_MIRROR_NAMES, (
            "http://mirrors.aliyun.com/ubuntu", "http://mirrors.aliyun.com/ubuntu-ports",
            "http://mirrors.aliyun.com/debian", "http://mirrors.aliyun.com/debian-security",
        )))
        for architecture in ("amd64", "arm64"):
            with self.subTest(architecture=architecture):
                result = self.run_helper(AKERNEL_TARGETARCH=architecture, AKERNEL_BUILD_MIRROR="aliyun")
                self.assertEqual(result.returncode, 0, result.stdout)
                for call in self.docker_calls()[-2:]:
                    arguments = self.build_arguments(call)
                    for name, url in expected.items():
                        self.assertEqual(arguments[name].rstrip("/"), url)
                    self.assertEqual(call[call.index("--platform") + 1], f"linux/{architecture}")
                    self.assertNotIn("GOPROXY", arguments)

    def test_aliyun_preset_preserves_node_pins(self):
        result = self.run_helper(
                                 AKERNEL_TARGETARCH="amd64", AKERNEL_BUILD_MIRROR="aliyun")
        self.assertEqual(result.returncode, 0, result.stdout)
        runtime, node = map(self.build_arguments, self.docker_calls())
        self.assertEqual(runtime["PIP_INDEX_URL"].rstrip("/"), "https://mirrors.aliyun.com/pypi/simple")
        self.assertNotIn("PIP_INDEX_URL", node)
        self.assertEqual(node["GVISOR_URL"], "https://example.test/gvisor-amd64.tar.bz2")
        self.assertEqual(node["GVISOR_SHA512"], "a" * 128)

    def test_custom_package_sources_override_preset_and_preserve_go_checksum_policy(self):
        custom = {name: f"https://mirror.example.test/{index}"
                  for index, name in enumerate(APT_MIRROR_NAMES)}
        custom.update(PIP_INDEX_URL="https://mirror.example.test/simple", GOPROXY="https://mirror.example.test/go,direct")
        result = self.run_helper(AKERNEL_TARGETARCH="amd64",
                                 AKERNEL_BUILD_MIRROR="aliyun", **custom)
        self.assertEqual(result.returncode, 0, result.stdout)
        runtime, node = map(self.build_arguments, self.docker_calls())
        for arguments in (runtime, node):
            for name in APT_MIRROR_NAMES:
                self.assertEqual(arguments[name], custom[name])
            self.assertNotIn("GOSUMDB", arguments)
        self.assertEqual(runtime["PIP_INDEX_URL"], custom["PIP_INDEX_URL"])
        self.assertEqual(node["GOPROXY"], custom["GOPROXY"])
        self.assertNotIn("PIP_INDEX_URL", node)

    def test_custom_apt_source_can_override_official_with_no_other_preset_values(self):
        url = "https://mirror.example.test/ubuntu-ports"
        result = self.run_helper(AKERNEL_APT_UBUNTU_PORTS_MIRROR=url)
        self.assertEqual(result.returncode, 0, result.stdout)
        for call in self.docker_calls():
            arguments = self.build_arguments(call)
            self.assertEqual(arguments["AKERNEL_APT_UBUNTU_PORTS_MIRROR"], url)
            for name in APT_MIRROR_NAMES:
                if name != "AKERNEL_APT_UBUNTU_PORTS_MIRROR":
                    self.assertNotIn(name, arguments)

    def test_invalid_mirror_preset_fails_before_build_without_echoing_value(self):
        for value in ("", "auto", "ALIYUN", "PRIVATE_INVALID_VALUE"):
            with self.subTest(value=value):
                result = self.run_helper(AKERNEL_BUILD_MIRROR=value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("AKERNEL_BUILD_MIRROR", result.stdout)
                self.assertNotIn("PRIVATE_INVALID_VALUE", result.stdout)
                self.assertEqual(self.docker_calls(), [])

    def test_invalid_or_credential_bearing_package_mirror_urls_cannot_build(self):
        values = (
            "PRIVATE_INVALID_VALUE", "file:///tmp/PRIVATE_INVALID_VALUE",
            "ftp://mirror.example.test/PRIVATE_INVALID_VALUE", "https://",
            "https://user:PRIVATE_INVALID_VALUE@mirror.example.test/ubuntu",
            "https://mirror.example.test/ubuntu?token=PRIVATE_INVALID_VALUE",
            "https://mirror.example.test/ubuntu#PRIVATE_INVALID_VALUE",
            "https://mirror.example.test/PRIVATE_INVALID_VALUE\nINJECTED=yes",
            "http://:443", "https://mirror.example.test:notaport/ubuntu",
            "http://mirror.example.test/PRIVATE_INVALID_VALUE|replacement",
            "http://mirror.example.test/PRIVATE_INVALID_VALUE&replacement",
        )
        for name in (*APT_MIRROR_NAMES, "PIP_INDEX_URL"):
            for value in values:
                with self.subTest(name=name, value=value):
                    result = self.run_helper(AKERNEL_TARGETARCH="amd64", **{name: value})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(name, result.stdout)
                    self.assertNotIn("PRIVATE_INVALID_VALUE", result.stdout)
                    self.assertEqual(self.docker_calls(), [])

    def test_otel_override_reaches_only_node_build_from_environment(self):
        result = self.run_helper(OTELCOL_CONTRIB_URL="https://example.test/otelcol.tar.gz",
                                 OTELCOL_CONTRIB_SHA256="a" * 64)
        self.assertEqual(result.returncode, 0, result.stdout)
        runtime, node = map(self.build_arguments, self.docker_calls())
        self.assertNotIn("OTELCOL_CONTRIB_URL", runtime)
        self.assertEqual(node["OTELCOL_CONTRIB_URL"], "https://example.test/otelcol.tar.gz")
        self.assertEqual(node["OTELCOL_CONTRIB_SHA256"], "a" * 64)

    def test_otel_cli_pair_takes_precedence_over_environment_pair(self):
        result = self.run_helper("--otelcol-contrib-url", "https://example.test/cli-otelcol.tar.gz",
                                 "--otelcol-contrib-sha256", "B" * 64,
                                 OTELCOL_CONTRIB_URL="https://example.test/env-otelcol.tar.gz",
                                 OTELCOL_CONTRIB_SHA256="a" * 64)
        self.assertEqual(result.returncode, 0, result.stdout)
        node = self.build_arguments(self.docker_calls()[1])
        self.assertEqual(node["OTELCOL_CONTRIB_URL"], "https://example.test/cli-otelcol.tar.gz")
        self.assertEqual(node["OTELCOL_CONTRIB_SHA256"], "B" * 64)

    def test_proxy_forwarding_is_off_by_default_and_explicit_false(self):
        proxies = {name: f"http://build-proxy.invalid/{name}" for name in PROXY_NAMES}
        for option in ({}, {"AKERNEL_BUILD_PROXY": "false"}):
            with self.subTest(option=option):
                result = self.run_helper(**proxies, **option)
                self.assertEqual(result.returncode, 0, result.stdout)
                for call in self.docker_calls():
                    for name in PROXY_NAMES:
                        self.assertNotIn(name, call)
                    self.assertNotIn("build-proxy.invalid", json.dumps(call))
                self.assertNotIn("build-proxy.invalid", result.stdout)
        self.assertEqual(len(self.docker_calls()), 4)

    def test_proxy_opt_in_passes_names_only_to_both_builds(self):
        proxies = {name: f"http://build-proxy.invalid/{name}" for name in PROXY_NAMES}
        result = self.run_helper(AKERNEL_BUILD_PROXY="true", **proxies)
        self.assertEqual(result.returncode, 0, result.stdout)
        runtime, node = self.docker_calls()
        for call in (runtime, node):
            names = [call[index + 1] for index, value in enumerate(call[:-1])
                     if value == "--build-arg" and call[index + 1] in PROXY_NAMES]
            self.assertCountEqual(names, PROXY_NAMES)
            self.assertNotIn("build-proxy.invalid", json.dumps(call))
        self.assertEqual(self.docker_proxy_environments(), [proxies, proxies])
        self.assertNotIn("build-proxy.invalid", result.stdout)

    def test_invalid_proxy_boolean_fails_before_build(self):
        for value in ("", "yes", "1", "TRUE", "PRIVATE_INVALID_VALUE"):
            with self.subTest(value=value):
                result = self.run_helper(AKERNEL_BUILD_PROXY=value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("AKERNEL_BUILD_PROXY must be true or false", result.stdout)
                self.assertNotIn("PRIVATE_INVALID_VALUE", result.stdout)
                self.assertEqual(self.docker_calls(), [])

    def test_build_network_uses_default_without_a_cli_override(self):
        for option in ({}, {"AKERNEL_BUILD_NETWORK": "default"}):
            with self.subTest(option=option):
                result = self.run_helper(**option)
                self.assertEqual(result.returncode, 0, result.stdout)
                for call in self.docker_calls():
                    self.assertNotIn("--network", call)
        self.assertEqual(len(self.docker_calls()), 4)

    def test_host_build_network_reaches_both_builds_with_proxy_names_only(self):
        proxies = {name: f"http://build-proxy.invalid/{name}" for name in PROXY_NAMES}
        result = self.run_helper(AKERNEL_BUILD_NETWORK="host", AKERNEL_BUILD_PROXY="true", **proxies)
        self.assertEqual(result.returncode, 0, result.stdout)
        runtime, node = self.docker_calls()
        for call in (runtime, node):
            self.assertEqual(call.count("--network"), 1)
            self.assertEqual(call[call.index("--network") + 1], "host")
            self.assertNotIn("build-proxy.invalid", json.dumps(call))
            for name in PROXY_NAMES:
                self.assertIn(name, call)
        self.assertNotIn("build-proxy.invalid", result.stdout)

    def test_invalid_build_network_fails_before_build(self):
        for value in ("", "none", "bridge", "HOST", "PRIVATE_INVALID_VALUE"):
            with self.subTest(value=value):
                result = self.run_helper(AKERNEL_BUILD_NETWORK=value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("AKERNEL_BUILD_NETWORK must be default or host", result.stdout)
                self.assertNotIn("PRIVATE_INVALID_VALUE", result.stdout)
                self.assertEqual(self.docker_calls(), [])

    def test_invalid_artifact_overrides_fail_before_either_build(self):
        private_url = "https://private-override.invalid/payload"
        cases = (
            (private_url, None, "must be set together"),
            (None, "f" * 64, "must be set together"),
            ("", "f" * 64, "must be set together"),
            (private_url, "", "must be set together"),
            (private_url, "PRIVATE_INVALID_VALUE", "64-character hexadecimal digest"),
            (private_url, "f" * 63, "64-character hexadecimal digest"),
            (private_url, "f" * 65, "64-character hexadecimal digest"),
            (private_url, "z" * 64, "64-character hexadecimal digest"),
        )
        for prefix, cli_prefix in (
            ("ADX_EXECD", "adx-execd"), ("ADX_RELEASE", "adx-release"),
            ("OTELCOL_CONTRIB", "otelcol-contrib"),
        ):
            for source in ("caller", "cli"):
                for url, sha256, expected in cases:
                    with self.subTest(prefix=prefix, source=source, url=url, sha256=sha256):
                        values = {"url": url, "sha256": sha256}
                        environment, arguments = {f"{prefix}_URL": None, f"{prefix}_SHA256": None}, []
                        for key, value in values.items():
                            if value is None:
                                continue
                            if source == "caller":
                                environment[f"{prefix}_{key.upper()}"] = value
                            else:
                                arguments.extend((f"--{cli_prefix}-{key}", value))
                        result = self.run_helper(*arguments, **environment)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(expected, result.stdout)
                        self.assertNotIn("private-override.invalid", result.stdout)
                        self.assertNotIn("PRIVATE_INVALID_VALUE", result.stdout)
                        self.assertEqual(self.docker_calls(), [])

    def test_missing_cli_values_fail_before_build(self):
        for option in (
            "--builder", "--env", "--repository", "--tag", "--runtime-image",
            "--adx-release-url", "--adx-release-sha256",
            "--adx-execd-url", "--adx-execd-sha256",
            "--otelcol-contrib-url", "--otelcol-contrib-sha256",
        ):
            with self.subTest(option=option):
                result = self.run_helper(option)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"{option} requires a value", result.stdout)
                self.assertEqual(self.docker_calls(), [])

    def test_arm64_rejects_unsupported_options_before_build(self):
        cases = (
            ({"AKERNEL_ENABLE_KATA": "true"}, "VM payloads are unsupported"),
            ({"AKERNEL_ENABLE_FIRECRACKER": "true"}, "VM payloads are unsupported"),
            ({"AKERNEL_ENABLE_GPU": "true"}, "NVIDIA GPU payload"),
        )
        for environment, expected in cases:
            with self.subTest(environment=environment):
                result = self.run_helper(**environment)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stdout)
                self.assertEqual(self.docker_calls(), [])

    def test_missing_and_invalid_release_pins_fail_before_build_on_both_architectures(self):
        originals = {self.manifest: self.manifest.read_text(), self.distill: self.distill.read_text()}
        for architecture in ("amd64", "arm64"):
            suffix = architecture.upper()
            pins = (
                (self.manifest, "GVISOR_RELEASE", "gVisor", 0),
                (self.manifest, f"GVISOR_{suffix}_URL", "gVisor", 0),
                (self.manifest, f"GVISOR_{suffix}_SHA512", "gVisor", 128),
                (self.manifest, "RUNC_VERSION", "runc", 0),
                (self.manifest, "RUNC_RELEASE_BASE_URL", "runc", 0),
                (self.manifest, f"RUNC_{suffix}_SHA256", "runc", 64),
                (self.distill, "DISTILL_FS_RELEASE", "distill-fs", 0),
                (self.distill, f"DISTILL_FS_{suffix}_URL", "distill-fs", 0),
                (self.distill, f"DISTILL_FS_{suffix}_SHA256", "distill-fs", 64),
            )
            for path, key, component, digest_length in pins:
                values = (None, "")
                if digest_length:
                    values += ("PRIVATE_INVALID_VALUE", "f" * (digest_length - 1),
                               "g" * digest_length)
                for value in values:
                    with self.subTest(architecture=architecture, pin=key, value=value):
                        for original_path, content in originals.items():
                            original_path.write_text(content)
                        lines = [line for line in originals[path].splitlines()
                                 if not line.startswith(f"{key}=")]
                        if value is not None:
                            lines.append(f"{key}={value}")
                        path.write_text("\n".join(lines) + "\n")
                        result = self.run_helper(AKERNEL_TARGETARCH=architecture)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(f"pin the linux/{architecture} {component} release", result.stdout)
                        self.assertNotIn("PRIVATE_INVALID_VALUE", result.stdout)
                        self.assertEqual(self.docker_calls(), [])

    def test_missing_and_invalid_firecracker_pins_fail_when_enabled(self):
        original = self.manifest.read_text()
        for key in ("FIRECRACKER_RELEASE", "FIRECRACKER_AMD64_URL", "FIRECRACKER_AMD64_SHA256"):
            values = (None, "")
            if key.endswith("SHA256"):
                values += ("PRIVATE_INVALID_VALUE", "f" * 63, "g" * 64)
            for value in values:
                with self.subTest(pin=key, value=value):
                    lines = [line for line in original.splitlines() if not line.startswith(f"{key}=")]
                    if value is not None:
                        lines.append(f"{key}={value}")
                    self.manifest.write_text("\n".join(lines) + "\n")
                    result = self.run_helper(AKERNEL_TARGETARCH="amd64", AKERNEL_ENABLE_FIRECRACKER="true")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("FIRECRACKER_RELEASE, FIRECRACKER_AMD64_URL", result.stdout)
                    self.assertNotIn("PRIVATE_INVALID_VALUE", result.stdout)
                    self.assertEqual(self.docker_calls(), [])

    def test_disabled_optional_payloads_do_not_require_their_pins(self):
        self.manifest.write_text("\n".join(
            line for line in self.manifest.read_text().splitlines()
            if not line.startswith(("RUNC_", "FIRECRACKER_"))
        ) + "\n")
        result = self.run_helper(AKERNEL_TARGETARCH="amd64", AKERNEL_ENABLE_RUNC="false",
                                 AKERNEL_ENABLE_FIRECRACKER="false")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self.docker_calls()), 2)

    def test_missing_manifest_pins_cannot_be_filled_by_environment_or_profile(self):
        originals = {self.manifest: self.manifest.read_text(), self.distill: self.distill.read_text()}
        cases = (
            (self.manifest, "GVISOR_ARM64_SHA512", "b" * 128, "arm64", "gVisor"),
            (self.manifest, "RUNC_ARM64_SHA256", "d" * 64, "arm64", "runc"),
            (self.distill, "DISTILL_FS_ARM64_SHA256", "2" * 64, "arm64", "distill-fs"),
            (self.manifest, "FIRECRACKER_AMD64_SHA256", "e" * 64, "amd64", "FIRECRACKER_RELEASE"),
        )
        for source in ("caller", "profile"):
            for path, key, value, architecture, component in cases:
                with self.subTest(source=source, pin=key):
                    self.calls.unlink(missing_ok=True)
                    for original_path, content in originals.items():
                        original_path.write_text(content)
                    path.write_text("\n".join(
                        line for line in originals[path].splitlines() if not line.startswith(f"{key}=")
                    ) + "\n")
                    environment = {"AKERNEL_TARGETARCH": architecture}
                    if architecture == "amd64":
                        environment["AKERNEL_ENABLE_FIRECRACKER"] = "true"
                    arguments = []
                    if source == "caller":
                        environment[key] = value
                    else:
                        self.write_profile(**{key: value})
                        arguments = ["--env", "test"]
                    result = self.run_helper(*arguments, **environment)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(component, result.stdout)
                    self.assertEqual(self.docker_calls(), [])

    def test_profile_cannot_override_manifest_pins(self):
        keys = (
            "GVISOR_RELEASE", "GVISOR_ARM64_URL", "GVISOR_ARM64_SHA512",
            "RUNC_VERSION", "RUNC_RELEASE_BASE_URL", "RUNC_ARM64_SHA256",
            "DISTILL_FS_RELEASE", "DISTILL_FS_ARM64_URL", "DISTILL_FS_ARM64_SHA256",
            "FIRECRACKER_RELEASE", "FIRECRACKER_AMD64_URL", "FIRECRACKER_AMD64_SHA256",
        )
        self.write_profile(**{key: "PRIVATE_INVALID_VALUE" for key in keys})
        result = self.run_helper("--env", "test")
        self.assertEqual(result.returncode, 0, result.stdout)
        node = self.docker_calls()[1]
        self.assertIn("GVISOR_RELEASE=test-release", node)
        self.assertIn(f"GVISOR_SHA512={'b' * 128}", node)
        self.assertIn("RUNC_VERSION=9.8.7", node)
        self.assertIn(f"RUNC_SHA256={'d' * 64}", node)
        self.assertIn("DISTILL_FS_RELEASE=v9.8.7", node)
        self.assertIn(f"DISTILL_FS_SHA256={'2' * 64}", node)
        self.assertNotIn("PRIVATE_INVALID_VALUE", json.dumps(node))

    def test_builder_distill_manifest_cannot_inherit_sandboxd_test_pins(self):
        self.manifest.write_text(
            self.manifest.read_text() + f"DISTILL_FS_ARM64_SHA256={'2' * 64}\n"
        )
        self.distill.write_text("\n".join(
            line for line in self.distill.read_text().splitlines()
            if not line.startswith("DISTILL_FS_ARM64_SHA256=")
        ) + "\n")
        result = self.run_helper()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("pin the linux/arm64 distill-fs release", result.stdout)
        self.assertEqual(self.docker_calls(), [])

    def test_unsupported_architecture_fails_before_build(self):
        for architecture in ("", "s390x"):
            with self.subTest(architecture=architecture):
                result = self.run_helper(AKERNEL_TARGETARCH=architecture)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("unsupported image architecture", result.stdout)
                self.assertEqual(self.docker_calls(), [])


if __name__ == "__main__":
    unittest.main()
