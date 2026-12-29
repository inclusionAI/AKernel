#!/usr/bin/env python3
"""Contract tests for the RRT-only AKernel runtime package."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import tomllib

ROOT = Path(__file__).resolve().parents[2]


class RuntimeContractTest(unittest.TestCase):
    def assert_artifact_pin(self, dockerfile: str, component: str) -> str:
        prefix = "ADX_RELEASE" if component == "release" else "ADX_EXECD"
        urls = re.findall(rf"^ARG {prefix}_URL=(.+)$", dockerfile, re.MULTILINE)
        versions = re.findall(r"^ARG ADX_VERSION=(.+)$", dockerfile, re.MULTILINE)
        checksums = re.findall(
            rf"^ARG {prefix}_SHA256=(.+)$", dockerfile, re.MULTILINE
        )
        self.assertEqual(len(urls), 1, f"missing or duplicate {prefix}_URL pin")
        self.assertEqual(len(versions), 1, "missing or duplicate ADX_VERSION pin")
        self.assertRegex(versions[0], r"^v[0-9]+\.[0-9]+\.[0-9]+(?:rc[0-9]+)?$")
        self.assertEqual(len(checksums), 1, f"missing or duplicate {prefix}_SHA256 pin")
        self.assertRegex(
            urls[0],
            rf"^https://agent-dx\.obs\.cn-southwest-2\.myhuaweicloud\.com/"
            rf"adx/(?:daily/[0-9]{{14}}-[0-9a-f]{{12}}|"
            rf"release/{re.escape(versions[0].removeprefix('v'))})/"
            rf"linux/amd64/adx-{component}\.tar\.gz$",
        )
        self.assertRegex(checksums[0], r"^[0-9a-f]{64}$")
        self.assertIn(
            f'"${{{prefix}_URL}}" -o /tmp/adx-{component}.tar.gz', dockerfile
        )
        self.assertIn(
            f'echo "${{{prefix}_SHA256}}  /tmp/adx-{component}.tar.gz" '
            "| sha256sum -c -;",
            dockerfile,
        )
        return versions[0] + " " + urls[0].rsplit("/", 1)[0]

    def assert_matching_artifact_pins(self, node: str, runtime: str) -> None:
        self.assertEqual(
            self.assert_artifact_pin(node, "release"),
            self.assert_artifact_pin(runtime, "execd"),
            "Node and Execd archives must come from the same ADX build",
        )

    def test_reverse_path_filter_changes_only_for_selective_iptables(self) -> None:
        script = (ROOT / "builder/scripts/sandboxd_network_prepare.sh").read_text()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name, value in (("all", 2), ("default", 2), ("eth0", 0), ("eth1", 2)):
                interface = root / "net/ipv4/conf" / name
                interface.mkdir(parents=True)
                (interface / "rp_filter").write_text(str(value))
            script = script.replace("/dev/net/tun", "/dev/null").replace("/proc/sys", temp)
            config = root / "config.toml"
            for backend, port in (("iptables", 19004), ("iptables", 0), ("bpfnat", 19004)):
                with self.subTest(backend=backend, port=port):
                    config.write_text(
                        f'[plugin.network]\nnat_backend="{backend}"\nselective_egress_port={port}\n'
                    )
                    output = subprocess.check_output(
                        ["bash", "-c", script],
                        env={"SANDBOXD_CONFIG_PATH": str(config), "SYSCTL_BIN": "echo"},
                        text=True,
                    )
                    if backend == "iptables" and port:
                        self.assertIn("net/ipv4/conf/eth0/rp_filter=2", output)
                        self.assertNotIn("eth1", output)
                        self.assertIn("net.ipv4.conf.all.rp_filter=0", output)
                        self.assertIn("net.ipv4.conf.default.rp_filter=0", output)
                    else:
                        self.assertNotIn("rp_filter", output)

    def test_node_service_inherits_deployment_configuration(self) -> None:
        unit = (ROOT / "builder/systemd_services/adx.service").read_text()
        inherited = {
            name
            for line in unit.splitlines()
            if line.startswith("PassEnvironment=")
            for name in line.split("=", 1)[1].split()
        }
        required = {
            "AKERNEL_ADX_CONFIG",
            "AKERNEL_ADX_MANAGED_CREDENTIALS",
            "AKERNEL_ADX_STATE_DIR",
            "ADX_REDIS_URL",
            "ADX_EXECD_HTTP_TOKEN",
            "ADX_NODE_UPGRADE_ISOLATED",
            "NODE_NAME",
            "INSTANCE_IP",
        }
        self.assertFalse(required - inherited, required - inherited)
        self.assertNotIn("EXECD_HTTP_TOKEN", inherited)

    def test_sandboxd_uses_persistent_node_reboot_fence(self) -> None:
        unit = (ROOT / "builder/systemd_services/sandboxd.service").read_text()
        self.assertIn(
            "Environment=AKERNEL_REBOOT_FENCE_PATH=/home/akernel/sandboxd/.reboot-fence",
            unit.splitlines(),
        )

    def test_sdk_metadata_has_no_actor_runtime_dependency(self) -> None:
        metadata = tomllib.loads(
            (ROOT / "sdk/python/pyproject.toml").read_text(encoding="utf-8")
        )
        requirements = list(metadata["project"]["dependencies"])
        for values in metadata["project"]["optional-dependencies"].values():
            requirements.extend(values)
        normalized = {item.split("=", 1)[0].lower() for item in requirements}
        self.assertNotIn("openyuanrong-sdk", normalized)

    def test_sdk_pins_the_inline_access_dependency(self) -> None:
        metadata = tomllib.loads((ROOT / "sdk/python/pyproject.toml").read_text())
        self.assertIn("adx-environment==0.1.0rc25", metadata["project"]["dependencies"])

    def test_distill_provenance_matches_the_build_release(self) -> None:
        provenance = json.loads(
            (ROOT / "builder/qualification-sources.json").read_text()
        )
        build_pins = (ROOT / "builder/distill-fs-versions.env").read_text()
        releases = re.findall(r"^DISTILL_FS_RELEASE=(.+)$", build_pins, re.MULTILINE)
        self.assertEqual(len(releases), 1, "missing or duplicate distill-fs build pin")
        self.assertEqual(
            provenance["pinned_runtime_artifacts"]["distill_fs"]["release"],
            releases[0],
            "distill-fs provenance must describe the release used by the build",
        )

    def test_dind_packaging_uses_the_recorded_sandboxd_source(self) -> None:
        provenance = json.loads((ROOT / "builder/qualification-sources.json").read_text())
        mode, revision, *_ = subprocess.check_output(
            ["git", "ls-files", "--stage", "--", "src/sandboxd"], cwd=ROOT, text=True
        ).split()
        self.assertEqual(mode, "160000")
        self.assertEqual(revision, provenance["candidate_gitlinks"]["sandboxd"])
        baseline = provenance["upstream_baselines"]["sandboxd"]
        self.assertEqual(baseline["branch"], "main")
        self.assertEqual(revision, baseline["commit"])

    def test_dind_templates_require_explicit_tenant_authorization(self) -> None:
        for path in (
            "deploy/standalone/config/sandboxd_config.toml",
            "deploy/akernel/charts/core/values.yaml",
            "deploy/terraform/aliyun/values-akernel.yaml.tmpl",
            "deploy/terraform/huaweicloud/values-akernel.yaml.tmpl",
        ):
            with self.subTest(path=path):
                template = (ROOT / path).read_text()
                self.assertNotRegex(template, r"(?m)^\s*\[plugin\.dind\]")
                example = re.search(
                    r"(?m)^ *# (\[plugin\.dind\])\n *# (allowed_tenants = .*?)\n"
                    r" *# (tools_dir = .*?)$",
                    template,
                )
                self.assertIsNotNone(example)
                settings = tomllib.loads("\n".join(example.groups()))["plugin"]["dind"]
                self.assertEqual(settings["allowed_tenants"], ["example-tenant"])
                self.assertEqual(settings["tools_dir"], "/opt/akernel/dind")

    def test_actor_backend_sources_are_absent(self) -> None:
        backend = ROOT / "sdk/python/akernel_sdk/_backends"
        self.assertFalse(list(backend.glob("openyuanrong_sdk*.py")))

    def test_image_does_not_install_retired_control_plane(self) -> None:
        dockerfile = (ROOT / "builder/node.Dockerfile").read_text()
        self.assertNotIn("OPEN_YR", dockerfile)
        self.assertNotIn("yuanrong.service", dockerfile)
        self.assertFalse((ROOT / "builder/systemd_services/yuanrong.service").exists())

    def test_default_sdk_config_keeps_the_existing_address_contract(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertNotIn("export AKERNEL_GATEWAY_ADDRESS=", workflow)

    def test_standalone_e2e_uses_launcher_network_defaults(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        step = workflow.split("- name: Start standalone AKernel", 1)[1].split("- name:", 1)[0]
        self.assertIn("./deploy/standalone/start.sh", step)
        self.assertNotIn("AKERNEL_NAT_BACKEND", step)
        self.assertNotIn("AKERNEL_ENABLE_EGRESS", step)

    def test_ci_reads_the_standalone_sdk_endpoints(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertNotIn('export AKERNEL_SERVER_ADDRESS="127.0.0.1"', workflow)
        self.assertEqual(workflow.count("source deploy/standalone/data/sdk.env"), 2)

    def test_ci_and_publication_use_declared_index_dependencies(self) -> None:
        for filename in ("ci.yml", "release-python.yml"):
            with self.subTest(workflow=filename):
                workflow = (ROOT / ".github/workflows" / filename).read_text()
                self.assertNotIn("adx-sdk.lock.json", workflow)
                self.assertNotIn("prepare_adx_dependency.py", workflow)
                self.assertNotIn("adx-dependency-source", workflow)
                self.assertIn("python -m pip install -e './sdk/python[", workflow)
        action = (ROOT / ".github/actions/python-distributions/action.yml").read_text()
        self.assertNotIn("prepare_adx_dependency", action)
        self.assertNotIn("ADX_DEPENDENCY_WHEEL", action)
        self.assertNotIn("adx-dependency-source", action)
        self.assertIn('"${test_env}/bin/python" -m pip install "${artifact}"', action)
        self.assertIn('"${test_env}/bin/python" -m pip check', action)
        self.assertFalse((ROOT / "sdk/python/adx-sdk.lock.json").exists())
        self.assertFalse(
            (ROOT / "sdk/python/scripts/prepare_adx_dependency.py").exists()
        )

    def test_release_versions_are_named_build_arguments(self) -> None:
        for component in ("node", "runtime"):
            dockerfile = (ROOT / f"builder/{component}.Dockerfile").read_text()
            self.assertRegex(dockerfile, r"(?m)^ARG ADX_VERSION=v[0-9]")
            version = re.search(r"(?m)^ARG ADX_VERSION=(.+)$", dockerfile)
            self.assertIsNotNone(version)
            self.assertEqual(dockerfile.count(version[1]), 1)
            self.assertRegex(dockerfile, r"/adx/(?:daily|release)/")

    def test_actor_runtime_entrypoint_is_absent(self) -> None:
        self.assertFalse((ROOT / "builder/scripts/entryfile.sh").exists())

    def test_image_build_defaults_to_the_e2b_runtime(self) -> None:
        runtime = (ROOT / "builder/runtime.Dockerfile").read_text(encoding="utf-8")
        node = (ROOT / "builder/node.Dockerfile").read_text(encoding="utf-8")
        build = (ROOT / "deploy/scripts/build-image.sh").read_text(encoding="utf-8")
        self.assertNotIn("openyuanrong_sdk", runtime)
        self.assertNotIn("runtime-python", runtime)
        self.assertIn("false) runtime_target=runtime-execd", build)
        self.assertEqual(runtime.rsplit("\nFROM ", 1)[-1].splitlines()[0], "scratch AS runtime-e2b")
        self.assertEqual(re.findall(r'org\.akernel\.runtime\.profile="([^"]+)"', node),
                         ['${AKERNEL_RUNTIME_PROFILE}'])
        self.assertNotIn("--runtime-profile", build)

    def test_dockerfiles_install_the_pinned_release_build(self) -> None:
        node = (ROOT / "builder/node.Dockerfile").read_text(encoding="utf-8")
        runtime = (ROOT / "builder/runtime.Dockerfile").read_text(encoding="utf-8")
        self.assert_matching_artifact_pins(node, runtime)
        self.assertIn("install.sh", node)
        self.assertNotIn("adx-release.tar.gz", runtime)
        self.assertNotIn("install.sh", runtime)

        self.assertFalse((ROOT / "builder/adx-release.lock.json").exists())
        self.assertFalse((ROOT / "builder/scripts/fetch_adx_release.py").exists())
        makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
        self.assertNotIn("ADX_RELEASE_ARCHIVE", makefile)

    def assert_artifact_source_provenance(
        self, provenance: dict, dockerfiles: dict[str, str]
    ) -> None:
        artifacts = provenance["agent_dx_platform_artifacts"]
        entry = subprocess.check_output(
            ["git", "ls-files", "--stage", "--", "src/agent-dx"], cwd=ROOT, text=True
        ).split()
        self.assertEqual(entry[0], "160000", "ADX source reference must remain a gitlink")
        self.assertEqual(entry[1], artifacts["source_commit"])
        self.assertEqual(entry[1], provenance["candidate_gitlinks"]["agent_dx"])
        for component, prefix, artifact in (
            ("node", "ADX_RELEASE", "platform"),
            ("runtime", "ADX_EXECD", "execd"),
        ):
            dockerfile = dockerfiles[component]
            self.assertIn(f'ARG {prefix}_URL={artifacts[artifact + "_url"]}\n', dockerfile)
            self.assertIn(
                f'ARG {prefix}_SHA256={artifacts[artifact + "_sha256"]}\n', dockerfile
            )
            daily = re.search(
                r"/daily/[0-9]{14}-([0-9a-f]{12})/", artifacts[artifact + "_url"]
            )
            if daily is not None:
                self.assertEqual(
                    daily[1], entry[1][:12],
                    "daily artifact URL must match the ADX source gitlink",
                )

    def test_artifact_pins_match_the_source_provenance(self) -> None:
        provenance = json.loads(
            (ROOT / "builder/qualification-sources.json").read_text()
        )
        dockerfiles = {
            name: (ROOT / f"builder/{name}.Dockerfile").read_text()
            for name in ("node", "runtime")
        }
        self.assert_artifact_source_provenance(provenance, dockerfiles)

    def test_daily_artifacts_must_match_the_source_gitlink(self) -> None:
        for changed in (("platform",), ("execd",), ("platform", "execd")):
            with self.subTest(changed=changed):
                provenance = json.loads(
                    (ROOT / "builder/qualification-sources.json").read_text()
                )
                dockerfiles = {
                    name: (ROOT / f"builder/{name}.Dockerfile").read_text()
                    for name in ("node", "runtime")
                }
                artifacts = provenance["agent_dx_platform_artifacts"]
                for component, artifact in (("node", "platform"), ("runtime", "execd")):
                    if artifact not in changed:
                        continue
                    old_url = artifacts[artifact + "_url"]
                    old_sha = artifacts[artifact + "_sha256"]
                    other_url = re.sub(
                        r"/(?:daily|release)/[^/]+/",
                        "/daily/20000101000000-000000000000/",
                        old_url,
                    )
                    dockerfiles[component] = dockerfiles[component].replace(
                        old_url, other_url
                    ).replace(old_sha, "0" * 64)
                    artifacts[artifact + "_url"] = other_url
                    artifacts[artifact + "_sha256"] = "0" * 64
                # Even matching Dockerfiles and provenance cannot substitute
                # another build while retaining the current source gitlink.
                with self.assertRaisesRegex(
                    AssertionError, "daily artifact URL must match the ADX source gitlink"
                ):
                    self.assert_artifact_source_provenance(provenance, dockerfiles)

    def test_artifact_contract_rejects_unpinned_or_mismatched_builds(self) -> None:
        node = (ROOT / "builder/node.Dockerfile").read_text(encoding="utf-8")
        runtime = (ROOT / "builder/runtime.Dockerfile").read_text(encoding="utf-8")
        mutations = {
            "mutable URL": re.sub(
                r"/(daily|release)/[^/]+/", r"/\1/latest/", node
            ),
            "missing version": re.sub(
                r"^ARG ADX_VERSION=.+\n", "", node, flags=re.MULTILINE
            ),
            "missing checksum": re.sub(
                r"^ARG ADX_RELEASE_SHA256=.+\n", "", node, flags=re.MULTILINE
            ),
            "invalid checksum": re.sub(
                r"^ARG ADX_RELEASE_SHA256=.+$",
                "ARG ADX_RELEASE_SHA256=invalid",
                node,
                flags=re.MULTILINE,
            ),
            "mismatched build": re.sub(
                r"v[0-9]+\.[0-9]+\.[0-9]+(?:rc[0-9]+)?",
                "v0.0.0rc1",
                node,
            ),
            "unchecked checksum": node.replace("| sha256sum -c -;", "| cat;"),
        }
        for name, mutated_node in mutations.items():
            with self.subTest(name=name), self.assertRaises(AssertionError):
                self.assert_matching_artifact_pins(mutated_node, runtime)

    def test_collector_archive_is_checksum_pinned_before_extraction(self) -> None:
        node = (ROOT / "builder/node.Dockerfile").read_text(encoding="utf-8")
        for architecture in ("AMD64", "ARM64"):
            self.assertRegex(
                node, rf"(?m)^ARG OTELCOL_CONTRIB_{architecture}_SHA256=[0-9a-f]{{64}}$"
            )
        self.assertIn('"${archive_url}" -o "${archive}"', node)
        self.assertIn('"${archive_sha}" "${archive}" | sha256sum -c -;', node)
        collector = node.split("\nARG OTELCOL_CONTRIB_VERSION\n", 1)[1]
        self.assertLess(
            collector.index('"${archive_sha}" "${archive}" | sha256sum'),
            collector.index('tar -xzf "${archive}"'),
        )
        self.assertIn('verify-elf-arch.sh "${temp_dir}/otelcol-contrib" "${TARGETARCH}"', node)

    def test_node_image_copies_from_the_verified_install_tree(self) -> None:
        node = (ROOT / "builder/node.Dockerfile").read_text(encoding="utf-8")
        self.assertNotIn("/adx-package", node)
        self.assertIn(
            "COPY --from=adx-release /opt/adx/current/bin/ "
            "/opt/adx/current/bin/",
            node,
        )
        self.assertIn(
            "COPY --from=adx-release /opt/adx/current/runtime/adx-execd ",
            node,
        )

    def test_runtime_rootfs_has_only_the_adx_layout(self) -> None:
        runtime = (ROOT / "builder/runtime.Dockerfile").read_text(encoding="utf-8")
        self.assertNotIn("/adx-package", runtime)
        self.assertNotIn("/var/task/code", runtime)
        self.assertNotIn("/__yuanrong", runtime)
        self.assertIn("mkdir -p /var/task /__adx", runtime)
        self.assertNotIn("/usr/local/bin/adx-execd", runtime)
        node = (ROOT / "builder/node.Dockerfile").read_text()
        for path in ("runtime/init/", "runtime/execd/", "runtime/envd/", "current/runtime/adx-bootstrap.img"):
            self.assertIn("COPY --from=adx-release /opt/adx/" + path, node)

    def test_build_targets_the_release_architecture(self) -> None:
        build = (ROOT / "deploy/scripts/build-image.sh").read_text(encoding="utf-8")
        self.assertIn('AKERNEL_TARGETARCH', build)
        self.assertIn('DOCKER_DEFAULT_PLATFORM', build)
        self.assertEqual(build.count('--platform "linux/${target_arch}"'), 2)
        self.assertIn('architecture-matched ADX_RELEASE and ADX_EXECD', build)

    def test_image_uses_current_adx_component_names(self) -> None:
        node = (ROOT / "builder/node.Dockerfile").read_text(encoding="utf-8")
        runtime = (ROOT / "builder/runtime.Dockerfile").read_text(encoding="utf-8")
        for component in ("adx-coordinator", "adxlet", "adx-apiserver"):
            self.assertIn(component, node)
        self.assertIn("adx-execd", runtime)
        for retired in ("adx-master", "adx-node-manager", "adx-api-server"):
            self.assertNotIn(retired, node)
        self.assertNotIn("rrt-runtime", runtime)


if __name__ == "__main__":
    unittest.main()
