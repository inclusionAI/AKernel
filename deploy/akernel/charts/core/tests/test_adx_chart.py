#!/usr/bin/env python3

"""Rendered-contract tests for the default ADX Kubernetes deployment."""

from __future__ import annotations

import ast
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

import yaml

CHART = Path(__file__).resolve().parents[1]


def offline_upgrade_snippets(markdown: str | None = None) -> list[str]:
    if markdown is None:
        markdown = (CHART.parents[2] / "README.md").read_text()
    section = markdown.split("### ADX rc21/rc22 offline upgrade and rollback\n", 1)[1]
    section = section.split("\n## Memory-pressure admission\n", 1)[0]
    snippets = []
    lines = iter(section.splitlines())
    for line in lines:
        fence = re.fullmatch(r"( *)```bash", line)
        if fence is None:
            continue
        indent = fence[1]
        body = []
        for line in lines:
            if line == indent + "```":
                break
            if line.strip() and not line.startswith(indent):
                raise AssertionError("Bash body escapes its Markdown fence indentation")
            # CommonMark removes the opening fence's indentation from its body.
            body.append(line[len(indent):] if line.strip() else "")
        else:
            raise AssertionError("Unclosed offline-upgrade Bash fence")
        snippets.append("\n".join(body) + "\n")
    if len(snippets) != 7:
        raise AssertionError(f"Expected seven offline-upgrade Bash blocks, found {len(snippets)}")
    return snippets


def heredoc_python(snippet: str) -> str:
    match = re.search(r"(?ms)^[^\n]*<<'PY'\n(.*?)^PY$", snippet)
    if match is None:
        raise AssertionError("Complete Python heredoc missing from copied Bash block")
    return match[1]


def render(*settings: str, values: dict | None = None, umbrella: bool = False,
           chart: Path = CHART, extra_values: str | None = None) -> tuple[list[dict], str]:
    result = subprocess.run(
        [
            "helm",
            "template",
            "akernel",
            str(CHART.parents[1] if umbrella else chart),
            "--namespace",
            "akernel-system",
            "--set",
            ("core." if umbrella else "") + "adx.tls.existingSecret=adx-test-tls",
            "-f", "-",
            *(["-f", extra_values] if extra_values else []),
            *[argument for value in settings for argument in ("--set", value)],
        ],
        # JSON preserves strings such as "1e2" through Helm's YAML parser.
        input=json.dumps(values or {}),
        check=True,
        capture_output=True,
        text=True,
    )
    return [item for item in yaml.safe_load_all(result.stdout) if item], result.stdout


class AdxChartTest(unittest.TestCase):
    def test_reboot_inventory_registers_only_selected_runtimes(self):
        for settings, expected in [
            ([], {"runsc"}),
            (["enableKata=true"], {"runsc", "kata"}),
            (["enableFirecracker=true", "enableRunc=true"], {"runsc", "runc", "firecracker"}),
            (["firecrackerBackend=pvm"], {"runsc", "firecracker-pvm"}),
        ]:
            with self.subTest(settings=settings):
                objects, _ = render(*(f"node.config.sandboxd.{s}" for s in settings))
                node = next(o for o in objects if o["metadata"]["name"] == "akernel-node-config")
                config = tomllib.loads(node["data"]["sandboxd_config.toml"])
                self.assertEqual(set(config["plugin"]["runtime"]["runtime_binary"]), expected)

    def run_offline_snippet(self, snippet: str, node_result: str = "empty") -> tuple:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            kubectl = root / "kubectl"
            kubectl.write_text("#!" + sys.executable + "\n" + '''import json
import os
from pathlib import Path
import sys

command = Path(sys.argv[0]).name
args = sys.argv[1:]
with Path(os.environ["CALLS"]).open("a") as calls:
    calls.write(json.dumps([command, *args]) + "\\n")
if command == "helm":
    if args == ["version", "--template", "{{.Version}}"]:
        print("v3.17.4")
    elif args[:2] == ["get", "values"]:
        print("{}")
    elif args[0] not in ("get", "upgrade"):
        raise SystemExit("Unexpected Helm command: " + repr(args))
else:
    expected = ["--kubeconfig", os.environ["KUBECONFIG"], "--context",
                os.environ["KUBE_CONTEXT"], "--namespace", os.environ["NS"]]
    if args[:6] != expected:
        raise SystemExit("kubectl target flags changed: " + repr(args))
    args = args[6:]
    if args[:2] == ["get", "nodes"]:
        if os.environ["NODE_RESULT"] == "forbidden":
            print("Error from server (Forbidden): nodes is forbidden", file=sys.stderr)
            raise SystemExit(1)
        if os.environ["NODE_RESULT"] == "held":
            print("node/held-worker")
    elif args[:2] == ["get", "namespace"]:
        print("fixture-namespace-uid")
    elif args[:1] == ["exec"]:
        Path(os.environ["LEASE_INPUT"]).write_text(sys.stdin.read())
    elif args[:2] != ["rollout", "status"]:
        raise SystemExit("Unexpected kubectl command: " + repr(args))
''')
            kubectl.chmod(0o755)
            (root / "helm").symlink_to(kubectl)
            calls, captured, proceeded = root / "calls", root / "lease.py", root / "proceeded"
            env = dict(os.environ, PATH=str(root) + os.pathsep + os.environ["PATH"],
                       KUBECONFIG=str(root / "kubeconfig"), KUBE_CONTEXT="fixture-context",
                       NS="fixture-namespace", RELEASE="fixture-release", TARGET_CHART=str(CHART),
                       TARGET_VALUES=str(root / "target.yaml"), UPGRADE_DIR=str(root / "upgrade"),
                       CALLS=str(calls), LEASE_INPUT=str(captured), PROCEEDED=str(proceeded),
                       NODE_RESULT=node_result)
            # Later blocks inherit these shell settings and definitions from preflight.
            prelude = ('set -euo pipefail\n'
                       'K=(kubectl --kubeconfig "$KUBECONFIG" --context "$KUBE_CONTEXT" --namespace "$NS")\n'
                       'HOLD=fixture-hold\nwait_zero_pods() { return 0; }\n')
            result = subprocess.run(["bash"], input=prelude + snippet + '\nprintf proceeded > "$PROCEEDED"\n',
                                    env=env, capture_output=True, text=True)
            return (result, [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else [],
                    captured.read_text() if captured.exists() else "", proceeded.exists())

    def test_documented_offline_blocks_preserve_copyable_bash(self) -> None:
        for index, snippet in enumerate(offline_upgrade_snippets()):
            with self.subTest(block=index):
                result = subprocess.run(["bash", "-n"], input=snippet, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
        malformed = ("### ADX rc21/rc22 offline upgrade and rollback\n"
                     "   ```bash\n   echo before\necho escaped\n   ```\n")
        with self.assertRaisesRegex(AssertionError, "fence indentation"):
            offline_upgrade_snippets(malformed)

    def test_documented_coordinator_gate_receives_complete_python(self) -> None:
        snippet = offline_upgrade_snippets()[5]
        result, calls, captured, proceeded = self.run_offline_snippet(snippet)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertTrue(proceeded)
        self.assertEqual(sum(call[0] == "kubectl" and "exec" in call for call in calls), 1)
        self.assertEqual(captured, heredoc_python(snippet))
        statements = ast.parse(captured).body
        self.assertIn("lease_sample", [s.name for s in statements if isinstance(s, ast.FunctionDef)])
        loop = next(s for s in statements if isinstance(s, ast.For))
        self.assertEqual(ast.dump(loop.iter), ast.dump(ast.parse("range(60)", mode="eval").body))
        self.assertTrue(any(isinstance(s, ast.Raise) for s in loop.orelse))
        self.assertIn("Coordinator gate failed; keep workers held and traffic closed", captured)

    def test_documented_node_hold_guards_fail_closed(self) -> None:
        snippets = offline_upgrade_snippets()
        for index in (0, 4):
            for node_result in ("forbidden", "held", "empty"):
                with self.subTest(block=index, node_result=node_result):
                    result, calls, _, proceeded = self.run_offline_snippet(snippets[index], node_result)
                    self.assertEqual(result.returncode == 0, node_result == "empty", result.stderr)
                    self.assertEqual(proceeded, node_result == "empty")
                    upgrades = [call for call in calls if call[:2] == ["helm", "upgrade"]]
                    self.assertEqual(bool(upgrades), index == 4 and node_result == "empty")
                    if node_result == "forbidden":
                        self.assertIn("Forbidden", result.stderr)

    def test_documented_coordinator_gate_rejects_invalid_or_stale_leases(self) -> None:
        script = heredoc_python(offline_upgrade_snippets()[5])
        definitions = [statement for statement in ast.parse(script).body
                       if isinstance(statement, ast.FunctionDef)]
        namespace = {}
        exec(compile(ast.Module(body=definitions, type_ignores=[]), "documented-lease-gate", "exec"),
             namespace)
        sample = namespace["lease_sample"]
        def metrics(epoch, renewed):
            return (f"adx_coordinator_lease_epoch {epoch}\n"
                    f"adx_coordinator_lease_renewed_at_milliseconds {renewed}\n")
        self.assertEqual(sample(metrics(7, 19_000), 20_000), (7, 19_000))
        for epoch, renewed in ((0, 19_000), (7, 0), (7, 10_000), (7, 20_001), ("bad", 19_000)):
            with self.subTest(epoch=epoch, renewed=renewed):
                with self.assertRaises(ValueError):
                    sample(metrics(epoch, renewed), 20_000)
        with self.assertRaises(KeyError):
            sample("", 20_000)

    def test_documented_offline_transition_holds_workers_until_coordinator_release(self) -> None:
        # Execute the documented overlay generator, then render the real chart.
        script = heredoc_python(offline_upgrade_snippets()[1])
        key, hold = "akernel.io/adx-upgrade-hold", "fixture-offline-transition"
        with tempfile.TemporaryDirectory() as directory:
            for umbrella in (False, True):
                subprocess.run([sys.executable, "-", directory, hold,
                                "umbrella" if umbrella else "core"],
                               input=script, text=True, check=True)
                patch = json.loads((Path(directory) / "worker-hold-patch.json").read_text())
                self.assertEqual(patch["spec"]["template"]["spec"]["nodeSelector"], {key: hold})
                for kruise in (False, True):
                    target = {
                        "image": {"repository": "registry.example.com/qualified", "tag": "rc22"},
                        "node": {"nodeSelector": {"fixture-worker": "eligible"}},
                        "adx": {
                            "coordinator": {"nodeSelector": {"fixture-control": "eligible"}},
                            "ingressApi": {"replicas": 2, "publicService": {"enabled": True}},
                        },
                        "kruise": {"enabled": kruise},
                    }
                    baseline = {"core": target} if umbrella else target
                    for stage in ("all-held", "workers-held", "probe", "open"):
                        overlay = (json.loads((Path(directory) / (stage + ".json")).read_text())
                                   if stage != "open" else {})
                        # Helm's -f merge, rather than a Python map merge, is the contract.
                        with tempfile.NamedTemporaryFile(mode="w", suffix=".json") as values:
                            json.dump(overlay, values)
                            values.flush()
                            objects, _ = render(values=baseline, umbrella=umbrella,
                                                extra_values=values.name)
                        indexed = {(o["kind"], o["metadata"]["name"]): o for o in objects}
                        node = indexed["DaemonSet", "akernel-node"]
                        coordinator = indexed["Deployment", "akernel-adx-coordinator"]
                        api = indexed["Deployment", "akernel-adx-ingress-api"]
                        public = indexed["Service", "akernel-adx-public"]
                        with self.subTest(umbrella=umbrella, kruise=kruise, stage=stage):
                            self.assertEqual(node["apiVersion"],
                                             "apps.kruise.io/v1alpha1" if kruise else "apps/v1")
                            for workload, base_key, held in (
                                (node, "fixture-worker", stage in ("all-held", "workers-held")),
                                (coordinator, "fixture-control", stage == "all-held"),
                            ):
                                selector = workload["spec"]["template"]["spec"]["nodeSelector"]
                                self.assertEqual(selector[base_key], "eligible")
                                self.assertEqual(selector.get(key), hold if held else None)
                            self.assertEqual(api["spec"]["replicas"],
                                             0 if stage in ("all-held", "workers-held") else 2)
                            self.assertEqual(public["spec"]["selector"].get("akernel.io/maintenance"),
                                             None if stage == "open" else "true")

    def test_coordinator_image_affinity(self) -> None:
        for umbrella in (False, True):
            for enabled in (None, True, False):
                with self.subTest(umbrella=umbrella, enabled=enabled):
                    values = {} if enabled is None else {"adx": {"coordinator": {"imageAffinity": enabled}}}
                    resources, _ = render(values={"core": values} if umbrella else values, umbrella=umbrella)
                    data = next(r["data"] for r in resources
                                if r["kind"] == "ConfigMap" and r["metadata"]["name"] == "akernel-adx-config")
                    for filename in ("coordinator.yaml", "node.yaml", "ingress-api.yaml"):
                        for service in yaml.safe_load(data[filename])["services"]:
                            config = service["config"]
                            if service["role"] == "apiserver":
                                self.assertEqual(config["create_mode"], "central")
                            if enabled is False and service["role"] == "coordinator":
                                self.assertIs(config["image_affinity"], False)
                            else:
                                self.assertNotIn("image_affinity", config)

    def test_coordinator_image_affinity_rejects_string(self) -> None:
        with self.assertRaises(subprocess.CalledProcessError) as error:
            render(values={"adx": {"coordinator": {"imageAffinity": "false"}}})
        self.assertIn("adx.coordinator.imageAffinity must be a boolean", error.exception.stderr)

    def test_coordinator_reclamation_is_defaulted_and_role_scoped(self) -> None:
        default = self.resource("ConfigMap", "akernel-adx-config")["data"]["coordinator.yaml"]
        self.assertNotIn("memory", yaml.safe_load(default)["services"][0]["config"])
        for umbrella in (False, True):
            for interval in (0, 60, 86400):
                values = {"adx": {"coordinator": {"memory": {"reclaimIntervalSeconds": interval}}}}
                if umbrella:
                    values = {"core": values}
                with self.subTest(umbrella=umbrella, interval=interval):
                    resources, _ = render(values=values, umbrella=umbrella)
                    data = next(r["data"] for r in resources
                                if r["kind"] == "ConfigMap" and r["metadata"]["name"] == "akernel-adx-config")
                    for filename in ("coordinator.yaml", "node.yaml", "ingress-api.yaml"):
                        for service in yaml.safe_load(data[filename])["services"]:
                            memory = service["config"].get("memory")
                            if interval and service["role"] == "coordinator":
                                self.assertEqual(memory, {"reclaim_interval_seconds": interval})
                            else:
                                self.assertIsNone(memory)

    def test_coordinator_reclamation_defaults_when_reused_values_omit_memory(self) -> None:
        defaults = yaml.safe_load((CHART / "values.yaml").read_text())
        with tempfile.TemporaryDirectory() as directory:
            chart = Path(directory) / "core"
            shutil.copytree(CHART, chart)
            for missing in ("memory", "reclaimIntervalSeconds"):
                prior_values = copy.deepcopy(defaults)
                coordinator = prior_values["adx"]["coordinator"]
                if missing == "memory":
                    del coordinator["memory"]
                else:
                    del coordinator["memory"]["reclaimIntervalSeconds"]
                # Reuse the prior base defaults: passing these as an overlay
                # would merge the new defaults back in and hide the regression.
                (chart / "values.yaml").write_text(yaml.safe_dump(prior_values))
                with self.subTest(missing=missing):
                    resources, _ = render(chart=chart)
                    data = next(r["data"] for r in resources
                                if r["kind"] == "ConfigMap" and r["metadata"]["name"] == "akernel-adx-config")
                    coordinator_config = yaml.safe_load(data["coordinator.yaml"])["services"][0]["config"]
                    self.assertNotIn("memory", coordinator_config)

    def test_coordinator_reclamation_digit_strings_render_as_decimal(self) -> None:
        for interval, expected in (("0", 0), ("00000", 0), ("00060", 60), ("08", 8), ("0" * 400 + "60", 60)):
            with self.subTest(interval=interval):
                resources, _ = render(values={"adx": {"coordinator": {"memory": {
                    "reclaimIntervalSeconds": interval}}}})
                data = next(r["data"] for r in resources
                            if r["kind"] == "ConfigMap" and r["metadata"]["name"] == "akernel-adx-config")
                config = yaml.safe_load(data["coordinator.yaml"])["services"][0]["config"]
                if expected:
                    self.assertEqual(config["memory"], {"reclaim_interval_seconds": expected})
                    self.assertIs(type(config["memory"]["reclaim_interval_seconds"]), int)
                else:
                    self.assertNotIn("memory", config)

    def test_coordinator_reclamation_rejects_invalid_intervals(self) -> None:
        for interval in (-1, 86401, 1.5, True, False, "", "bad", "-1", "86401", "1.5", "1e2", " 60", "+60", "0x10", "9" * 400):
            with self.subTest(interval=interval):
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    render(values={"adx": {"coordinator": {"memory": {"reclaimIntervalSeconds": interval}}}})
                self.assertIn("adx.coordinator.memory.reclaimIntervalSeconds must be an integer between 0 and 86400",
                              error.exception.stderr)

    @classmethod
    def setUpClass(cls) -> None:
        cls.resources, cls.rendered = render()

    def resource(self, kind: str, name: str) -> dict:
        for resource in self.resources:
            if resource.get("kind") == kind and resource["metadata"]["name"] == name:
                return resource
        self.fail(f"missing {kind}/{name}")

    def test_wildcard_egress_matches_pod_runtime_control(self):
        self.assertIn("selective_egress_port", self.rendered)
        resources, _ = render("adx.bridgeOnly=false", "adx.runtimeControl.port=19103",
                              "node.config.sandboxd.enableRunc=true")
        node = next(r["data"]["node.yaml"] for r in resources if "node.yaml" in r.get("data", {}))
        config = yaml.safe_load(node)["services"][0]["config"]
        self.assertEqual(config["runtime_control"]["listen"], "0.0.0.0:19103")
        self.assertEqual(config["runtime_control"]["advertised_address"], "http://${INSTANCE_IP}:19103")
        self.assertEqual(config["egress"]["endpoint"], "0.0.0.0:19004")
        pod = next(r for r in resources if r["kind"] == "DaemonSet")["spec"]["template"]["spec"]
        init = next(c for c in pod["initContainers"] if c["name"] == "prepare-selective-egress")
        self.assertEqual(init["env"][0]["valueFrom"]["fieldRef"]["fieldPath"], "status.podIP")
        template = next(r["data"]["sandboxd_config.toml"] for r in resources
                        if "sandboxd_config.toml" in r.get("data", {}))
        with tempfile.TemporaryDirectory() as directory:
            source, output = Path(directory) / "source", Path(directory) / "result"
            script = init["args"][0].replace("/config/sandboxd_config.toml", str(source)).replace(
                "/rendered/sandboxd_config.toml", str(output))
            for backend in ("iptables", "bpfnat"):
                source.write_text(template.replace('nat_backend="iptables"', f'nat_backend="{backend}"'))
                subprocess.run([sys.executable, "-c", script], check=True,
                               env=dict(os.environ, INSTANCE_IP="192.0.2.19"))
                network = tomllib.loads(output.read_text())["plugin"]["network"]
                self.assertEqual(network["selective_egress_port"], 19004)
                self.assertEqual(network["trusted_local_endpoints"], ["192.0.2.19:19103"])
                self.assertEqual(network["nat_backend"], backend)
        with self.assertRaises(subprocess.CalledProcessError):
            render("adx.runtimeControl.port=19004")
        _, vm = render("adx.bootstrapMode=erofs")
        self.assertIn("/opt/adx/current/runtime/adx-bootstrap.img", vm)

    def test_default_uses_sandbox_gateway_with_or_without_egress(self):
        default = yaml.safe_load((CHART / "values.yaml").read_text())
        template = default["node"]["config"]["sandboxd"]["config"].replace(
            'ip_range="10.88.0.1/16"', 'ip_range = "10.99.0.7/16"\ntrusted_local_endpoints=["10.99.0.7:15272"]')
        for enabled in (True, False):
            with self.subTest(egress=enabled), tempfile.TemporaryDirectory() as directory:
                resources, _ = render("adx.runtimeControl.port=19103",
                                      values={"node": {"config": {"sandboxd": {"config": template}}},
                                              "adx": {"egress": {"enabled": enabled}}})
                node = next(r["data"]["node.yaml"] for r in resources if "node.yaml" in r.get("data", {}))
                config = yaml.safe_load(node)["services"][0]["config"]
                self.assertEqual(config["runtime_control"]["listen"], "10.99.0.7:19103")
                self.assertEqual(config["runtime_control"]["advertised_address"], "http://10.99.0.7:19103")
                pod = next(r for r in resources if r["kind"] == "DaemonSet")["spec"]["template"]["spec"]
                env = {item["name"]: item for item in pod["containers"][0]["env"]}
                self.assertEqual(env["AKERNEL_ADX_BRIDGE_IP"]["value"], "10.99.0.7")
                self.assertEqual(env["INSTANCE_IP"]["valueFrom"]["fieldRef"]["fieldPath"], "status.podIP")
                init = next(c for c in pod["initContainers"] if c["name"] == "prepare-selective-egress")
                source, output = Path(directory) / "source", Path(directory) / "result"
                script = init["args"][0].replace("/config/sandboxd_config.toml", str(source)).replace(
                    "/rendered/sandboxd_config.toml", str(output))
                source.write_text(template)
                subprocess.run([sys.executable, "-c", script], check=True)
                network = tomllib.loads(output.read_text())["plugin"]["network"]
                self.assertEqual(network["bridge_control_port"], 19103)
                self.assertIn("10.99.0.7:15272", network["trusted_local_endpoints"])
                if enabled:
                    self.assertEqual(config["egress"]["endpoint"], "10.99.0.7:19004")
                    self.assertEqual(network["selective_egress_port"], 19004)
                    self.assertIn("10.99.0.7:19103", network["trusted_local_endpoints"])
                else:
                    self.assertNotIn("egress", config)
                    self.assertNotIn("selective_egress_port", network)
                source.write_text(template.replace("10.99.0.7/16", "10.99.0.0/16"))
                result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
                self.assertIn("invalid sandbox0 gateway", result.stderr)

    def test_umbrella_default_keeps_bridge_control_when_egress_is_disabled(self):
        resources, _ = render("core.adx.egress.enabled=false", umbrella=True)
        node = next(r["data"]["node.yaml"] for r in resources if "node.yaml" in r.get("data", {}))
        config = yaml.safe_load(node)["services"][0]["config"]
        self.assertNotIn("egress", config)
        self.assertEqual(config["runtime_control"]["listen"], "10.88.0.1:19003")
        pod = next(r for r in resources if r["kind"] == "DaemonSet"
                   and r["metadata"]["name"] == "akernel-node")["spec"]["template"]["spec"]
        init = next(c for c in pod["initContainers"] if c["name"] == "prepare-selective-egress")
        self.assertIn("bridge_control_port=19003", init["args"][0])
        self.assertNotIn("selective_egress_port=19004", init["args"][0])

    def test_egress_access_peer_cidrs_is_opt_in_and_node_scoped(self) -> None:
        default_data = self.resource("ConfigMap", "akernel-adx-config")["data"]
        for filename in ("coordinator.yaml", "ingress-api.yaml", "node.yaml"):
            for service in yaml.safe_load(default_data[filename])["services"]:
                self.assertNotIn("access_peer_cidrs", service["config"])

        # Reused base values that omit accessPeerCidrs continue to render unchanged,
        # including when an override explicitly sets accessPeerCidrs to null in either chart.
        default_node_checksum = self.resource("DaemonSet", "akernel-node")["spec"]["template"]["metadata"]["annotations"]["checksum/adx-config"]
        umbrella_default_resources, _ = render(umbrella=True)
        umbrella_default_data = next(r["data"] for r in umbrella_default_resources
                                     if r["kind"] == "ConfigMap" and r["metadata"]["name"] == "akernel-adx-config")
        umbrella_default_checksum = next(
            r["spec"]["template"]["metadata"]["annotations"]["checksum/adx-config"]
            for r in umbrella_default_resources
            if r["kind"] == "DaemonSet" and r["metadata"]["name"] == "akernel-node"
        )
        defaults = yaml.safe_load((CHART / "values.yaml").read_text())
        with tempfile.TemporaryDirectory() as directory:
            umbrella_chart = Path(directory) / "akernel"
            shutil.copytree(CHART.parents[1], umbrella_chart)
            core_chart = umbrella_chart / "charts" / "core"
            prior_values = copy.deepcopy(defaults)
            del prior_values["adx"]["egress"]["accessPeerCidrs"]
            (core_chart / "values.yaml").write_text(yaml.safe_dump(prior_values))
            for is_umbrella in (False, True):
                expected_data = umbrella_default_data if is_umbrella else default_data
                expected_checksum = umbrella_default_checksum if is_umbrella else default_node_checksum
                for override in (None, {"adx": {"egress": {"accessPeerCidrs": None}}}):
                    values = override
                    if is_umbrella and override is not None:
                        values = {"core": override}
                    with self.subTest(reused_defaults=True, umbrella=is_umbrella, override=override):
                        if is_umbrella:
                            result = subprocess.run(
                                [
                                    "helm",
                                    "template",
                                    "akernel",
                                    str(umbrella_chart),
                                    "--namespace",
                                    "akernel-system",
                                    "--set",
                                    "core.adx.tls.existingSecret=adx-test-tls",
                                    "-f", "-",
                                ],
                                input=json.dumps(values or {}),
                                check=True,
                                capture_output=True,
                                text=True,
                            )
                            resources = [item for item in yaml.safe_load_all(result.stdout) if item]
                        else:
                            resources, _ = render(chart=core_chart, values=values)
                        data = next(r["data"] for r in resources
                                    if r["kind"] == "ConfigMap" and r["metadata"]["name"] == "akernel-adx-config")
                        checksum = next(
                            r["spec"]["template"]["metadata"]["annotations"]["checksum/adx-config"]
                            for r in resources
                            if r["kind"] == "DaemonSet" and r["metadata"]["name"] == "akernel-node"
                        )
                        self.assertEqual(data["node.yaml"], expected_data["node.yaml"])
                        self.assertEqual(checksum, expected_checksum)
                # Non-map overrides still fail when older base defaults omit accessPeerCidrs.
                bad_values = {"adx": {"egress": {"accessPeerCidrs": False}}}
                if is_umbrella:
                    bad_values = {"core": bad_values}
                with self.subTest(reused_defaults=True, umbrella=is_umbrella, invalid=bad_values):
                    with self.assertRaises(subprocess.CalledProcessError) as error:
                        if is_umbrella:
                            subprocess.run(
                                [
                                    "helm",
                                    "template",
                                    "akernel",
                                    str(umbrella_chart),
                                    "--namespace",
                                    "akernel-system",
                                    "--set",
                                    "core.adx.tls.existingSecret=adx-test-tls",
                                    "-f", "-",
                                ],
                                input=json.dumps(bad_values),
                                check=True,
                                capture_output=True,
                                text=True,
                            )
                        else:
                            render(chart=core_chart, values=bad_values)
                    self.assertIn("must be a map", error.exception.stderr)

        # Clearing accessPeerCidrs with null in a Helm override omits the key unchanged.
        resources, _ = render(values={"adx": {"egress": {"accessPeerCidrs": None}}})
        data = next(r["data"] for r in resources
                    if r["kind"] == "ConfigMap" and r["metadata"]["name"] == "akernel-adx-config")
        self.assertEqual(data["node.yaml"], default_data["node.yaml"])

        mapping = {
            "zebra.internal.example": ["192.0.2.20/32"],
            "api.internal.example": ["192.0.2.10/32", "198.51.100.0/24"],
        }
        for umbrella in (False, True):
            values = {"adx": {"egress": {"accessPeerCidrs": mapping}}}
            if umbrella:
                values = {"core": values}
            with self.subTest(umbrella=umbrella):
                resources, _ = render(values=values, umbrella=umbrella)
                data = next(r["data"] for r in resources
                            if r["kind"] == "ConfigMap" and r["metadata"]["name"] == "akernel-adx-config")
                for filename in ("coordinator.yaml", "ingress-api.yaml"):
                    for service in yaml.safe_load(data[filename])["services"]:
                        self.assertNotIn("access_peer_cidrs", service["config"])
                node_yaml = data["node.yaml"]
                node_config = yaml.safe_load(node_yaml)["services"][0]["config"]
                self.assertEqual(node_config["access_peer_cidrs"], mapping)
                self.assertLess(
                    node_yaml.index('"api.internal.example"'),
                    node_yaml.index('"zebra.internal.example"'),
                )

    def test_egress_access_peer_cidrs_rejects_invalid_values(self) -> None:
        cases = [
            ({"adx": {"egress": {"accessPeerCidrs": []}}}, "must be a map"),
            ({"adx": {"egress": {"accessPeerCidrs": ""}}}, "must be a map"),
            ({"adx": {"egress": {"accessPeerCidrs": "bad"}}}, "must be a map"),
            ({"adx": {"egress": {"accessPeerCidrs": 0}}}, "must be a map"),
            ({"adx": {"egress": {"accessPeerCidrs": 123}}}, "must be a map"),
            ({"adx": {"egress": {"accessPeerCidrs": True}}}, "must be a map"),
            ({"adx": {"egress": {"accessPeerCidrs": False}}}, "must be a map"),
            (
                {"adx": {"egress": {"enabled": False, "accessPeerCidrs": {"api.internal.example": ["192.0.2.10/32"]}}}},
                "requires adx.egress.enabled",
            ),
            ({"adx": {"egress": {"accessPeerCidrs": {"": ["192.0.2.10/32"]}}}}, "exact domain name"),
            ({"adx": {"egress": {"accessPeerCidrs": {"*.example.test": ["192.0.2.10/32"]}}}}, "exact domain name"),
            ({"adx": {"egress": {"accessPeerCidrs": {"192.0.2.10": ["192.0.2.10/32"]}}}}, "exact domain name"),
            ({"adx": {"egress": {"accessPeerCidrs": {"api.example.test..": ["192.0.2.10/32"]}}}}, "exact domain name"),
            (
                {"adx": {"egress": {"accessPeerCidrs": {
                    "api.example.test": ["192.0.2.10/32"],
                    "API.EXAMPLE.TEST.": ["192.0.2.10/32"],
                }}}},
                "duplicate equivalent host",
            ),
            ({"adx": {"egress": {"accessPeerCidrs": {"api.example.test": []}}}}, "non-empty list"),
            ({"adx": {"egress": {"accessPeerCidrs": {"api.example.test": "192.0.2.10/32"}}}}, "non-empty list"),
            ({"adx": {"egress": {"accessPeerCidrs": {"api.example.test": [123]}}}}, "IPv4 CIDR strings"),
            ({"adx": {"egress": {"accessPeerCidrs": {"api.example.test": ["192.0.2.10"]}}}}, "non-default IPv4 CIDR"),
            ({"adx": {"egress": {"accessPeerCidrs": {"api.example.test": ["0.0.0.0/0"]}}}}, "non-default IPv4 CIDR"),
            ({"adx": {"egress": {"accessPeerCidrs": {"api.example.test": ["192.0.2.10/33"]}}}}, "non-default IPv4 CIDR"),
            ({"adx": {"egress": {"accessPeerCidrs": {"api.example.test": ["010.0.0.1/32"]}}}}, "non-default IPv4 CIDR"),
            ({"adx": {"egress": {"accessPeerCidrs": {"api.example.test": ["2001:db8::/32"]}}}}, "non-default IPv4 CIDR"),
            ({"adx": {"egress": {"accessPeerCidrs": {"api.example.test": ["256.0.2.10/32"]}}}}, "invalid IPv4 octet"),
        ]
        for values, expected in cases:
            with self.subTest(values=values):
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    render(values=values)
                self.assertIn(expected, error.exception.stderr)

    def test_disabling_bridge_and_egress_preserves_unmodified_network_config(self):
        for umbrella in (False, True):
            with self.subTest(umbrella=umbrella):
                prefix = "core." if umbrella else ""
                resources, output = render(prefix + "adx.egress.enabled=false", prefix + "adx.bridgeOnly=false",
                                           umbrella=umbrella)
                node = next(r["data"]["node.yaml"] for r in resources if "node.yaml" in r.get("data", {}))
                self.assertNotIn("egress", yaml.safe_load(node)["services"][0]["config"])
                self.assertNotIn("prepare-selective-egress", output)
                self.assertNotIn("selective_egress_port", output)
                pod = next(r for r in resources if r["kind"] == "DaemonSet"
                           and r["metadata"]["name"] == "akernel-node")["spec"]["template"]["spec"]
                mounts = pod["containers"][0]["volumeMounts"]
                config = next(m for m in mounts if m.get("subPath") == "sandboxd_config.toml")
                self.assertEqual(config["name"], "akernel-node-config")

    def test_dind_buildkit_config_is_optional_and_read_only(self):
        settings = {"address": "tcp://builder:1234", "outputPrefix": "harbor.test/team",
                    "driverOpts": "cacert=/ca.pem,cert=/cert.pem,key=/key.pem"}
        for cfg in ({}, settings):
            resources, _ = render(values={"node": {"config": {"dind": {"buildkit": cfg}}}})
            data = next(r["data"] for r in resources if r["metadata"]["name"] == "akernel-node-config")
            pod = next(r["spec"]["template"]["spec"] for r in resources
                       if r["kind"] == "DaemonSet" and r["metadata"]["name"] == "akernel-node")
            mounts = [m for m in pod["containers"][0]["volumeMounts"] if m.get("subPath") == "buildkit.conf"]
            self.assertEqual(bool(mounts), bool(cfg))
            self.assertEqual("buildkit.conf" in data, bool(cfg))
            if cfg:
                self.assertEqual(dict(line.split("=", 1) for line in data["buildkit.conf"].splitlines()), cfg)
                self.assertTrue(mounts[0]["readOnly"])
                self.assertEqual(mounts[0]["mountPath"], "/opt/akernel/dind/buildkit.conf")

    def test_runc_filesystem_preparation_is_opt_in(self) -> None:
        default = self.resource("DaemonSet", "akernel-node")["spec"]["template"]["spec"]
        self.assertNotIn("prepare-runc-filesystems", [c["name"] for c in default["initContainers"]])
        self.assertNotIn("runc-host-modules", [v["name"] for v in default["volumes"]])
        resources, _ = render("node.config.sandboxd.enableRunc=true",
                              "node.image.repository=registry.example.com/runc",
                              "node.image.tag=qualified",
                              "node.image.pullPolicy=Always")
        pod = next(r for r in resources if r["kind"] == "DaemonSet")["spec"]["template"]["spec"]
        prepare = pod["initContainers"][0]
        self.assertEqual(prepare["name"], "prepare-runc-filesystems")
        self.assertEqual(prepare["image"], pod["containers"][0]["image"])
        self.assertEqual(prepare["imagePullPolicy"], "Always")
        self.assertEqual(prepare["imagePullPolicy"], pod["containers"][0]["imagePullPolicy"])
        self.assertEqual(prepare["securityContext"], {"privileged": True, "runAsUser": 0, "readOnlyRootFilesystem": True})
        self.assertEqual(prepare["volumeMounts"], [{"name": "runc-host-modules", "mountPath": "/host/lib", "readOnly": True}])
        volume = next(v for v in pod["volumes"] if v["name"] == "runc-host-modules")
        self.assertEqual(volume["hostPath"], {"path": "/lib", "type": "Directory"})

    def test_runc_volume_prerequisite_allows_missing_module_directory(self) -> None:
        resources, _ = render("node.config.sandboxd.enableRunc=true")
        pod = next(r for r in resources if r["kind"] == "DaemonSet")["spec"]["template"]["spec"]
        volume = next(v for v in pod["volumes"] if v["name"] == "runc-host-modules")
        source = volume["hostPath"]
        self.assertEqual(source["type"], "Directory")
        with tempfile.TemporaryDirectory() as directory:
            host = Path(directory)
            (host / "lib").mkdir()
            # Model the rendered Directory prerequisite before any init command.
            def directory_available(host_path: dict) -> bool:
                self.assertEqual(host_path["type"], "Directory")
                return (host / host_path["path"].lstrip("/")).is_dir()

            self.assertTrue(directory_available(source))
            # The previous /lib/modules Directory prerequisite rejects this host.
            self.assertFalse(directory_available({"path": "/lib/modules", "type": "Directory"}))

    def test_runc_filesystem_preparation_loads_only_missing_and_fails_closed(self) -> None:
        resources, _ = render("node.config.sandboxd.enableRunc=true")
        pod = next(r for r in resources if r["kind"] == "DaemonSet")["spec"]["template"]["spec"]
        script = pod["initContainers"][0]["command"][-1]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            filesystems, calls = root / "filesystems", root / "calls"
            modprobe = root / "modprobe"
            (root / "grep").symlink_to(shutil.which("grep"))
            uname = root / "uname"
            uname.write_text('#!/bin/sh\nprintf "test-kernel\\n"\n')
            uname.chmod(0o755)
            for index, (registered, mode, module_tree, expected_calls, success) in enumerate((
                ("nodev\toverlay\nerofs\n", "missing-command", False, [], True),
                ("nodev\toverlay\n", "load", True, ["-d /host erofs"], True),
                ("", "load", True, ["-d /host overlay", "-d /host erofs"], True),
                ("overlay-extra\nerofs-extra\n", "load", True, ["-d /host overlay", "-d /host erofs"], True),
                ("nodev\toverlay\n", "fail", True, ["-d /host erofs"], False),
                ("nodev\toverlay\n", "noop", True, ["-d /host erofs"], False),
                ("nodev\toverlay\n", "load", False, [], False),
                ("nodev\toverlay\n", "missing-command", True, [], False),
            )):
                with self.subTest(registered=registered, mode=mode, module_tree=module_tree):
                    if modprobe.exists():
                        modprobe.unlink()
                    if mode != "missing-command":
                        modprobe.write_text('#!/bin/sh\nprintf "%s %s %s\\n" "$1" "$2" "$3" >> "$CALLS"\n'
                                            '[ "$#" -eq 3 ] && [ "$1" = -d ] && [ "$2" = /host ] || exit 24\n'
                                            'case "$MODE" in fail) exit 23;; noop) exit 0;; esac\n'
                                            'printf "%s\\n" "$3" >> "$FILESYSTEMS"\n')
                        modprobe.chmod(0o755)
                    module_root = root / str(index) / "lib/modules"
                    if module_tree:
                        (module_root / "test-kernel").mkdir(parents=True)
                    filesystems.write_text(registered)
                    calls.write_text("")
                    env = dict(os.environ, PATH=str(root),
                               CALLS=str(calls), FILESYSTEMS=str(filesystems), MODE=mode)
                    command = script.replace("/proc/filesystems", str(filesystems))
                    command = command.replace("/host/lib/modules", str(module_root))
                    result = subprocess.run(["/bin/sh", "-ec", command],
                                            env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode == 0, success, result.stderr)
                    self.assertEqual(calls.read_text().splitlines(), expected_calls)
                    if mode == "noop":
                        self.assertIn("runc requires host filesystem erofs", result.stderr)
                        self.assertIn("module load did not register it", result.stderr)
                    if not success:
                        self.assertIn("erofs", result.stderr)
                        self.assertIn("test-kernel", result.stderr)
                    if not success and not module_tree:
                        self.assertIn("missing module directory", result.stderr)
                    if not success and mode in ("fail", "missing-command"):
                        self.assertIn("failed to load host filesystem erofs", result.stderr)

    def test_direct_ingress_has_no_external_proxy_resources(self) -> None:
        names = {item["metadata"]["name"] for item in self.resources}
        self.assertFalse(any("traefik" in name for name in names))
        self.assertFalse((CHART / "templates" / "traefik").exists())

    def test_supervisor_retries_without_a_restart_budget(self) -> None:
        configs = self.resource("ConfigMap", "akernel-adx-config")["data"]
        for name in ("coordinator.yaml", "ingress-api.yaml", "node.yaml"):
            with self.subTest(config=name):
                deployment = yaml.safe_load(configs[name])
                self.assertNotIn("restart_limit", deployment)
                self.assertEqual(deployment["restart_delay_ms"], 1000)

    def test_pod_shutdown_drains_before_container_stop(self) -> None:
        node = self.resource("DaemonSet", "akernel-node")["spec"]["template"]["spec"]
        self.assertGreaterEqual(node["terminationGracePeriodSeconds"], 150)
        container = next(c for c in node["containers"] if c["name"] == "akernel-node")
        self.assertEqual(container["lifecycle"]["preStop"]["exec"]["command"],
                         ["systemctl", "stop", "adx.service"])
        for name, config, budget in (("coordinator", "coordinator", 120),
                                      ("ingress-api", "ingress-api", 210)):
            pod = self.resource("Deployment", "akernel-adx-" + name)["spec"]["template"]["spec"]
            self.assertGreaterEqual(pod["terminationGracePeriodSeconds"], budget)
            container = next(c for c in pod["containers"] if c["name"] == name)
            self.assertEqual(container["lifecycle"]["preStop"]["exec"]["command"],
                             ["/opt/adx/current/bin/adxctl", "--config", f"/etc/akernel/adx-{config}.yaml", "stop"])

    def test_uses_current_adx_role_names(self) -> None:
        config = self.resource("ConfigMap", "akernel-adx-config")["data"]
        self.assertIn("coordinator.yaml", config)
        self.assertIn("ingress-api.yaml", config)
        self.assertIn("role: coordinator", config["coordinator.yaml"])
        self.assertIn("role: apiserver", config["ingress-api.yaml"])
        self.assertIn("role: ingress", config["ingress-api.yaml"])
        self.assertIn("role: adxlet", config["node.yaml"])
        self.assertIn("ADX_EXECD_CONTROL_SOCKET_PATH", config["node.yaml"])
        self.assertIn("ADX_DATA_PLANE_RELAY_BIND", config["node.yaml"])

        self.assertIn("ADX_DATA_PLANE_ALLOWED_INGRESS_CIDRS", config["node.yaml"])
        self.assertIn("/__adx_init/adx-init", config["node.yaml"])
        self.assertIn("/opt/adx/runtime/execd", config["node.yaml"])
        self.assertNotIn("role: master", self.rendered)
        self.assertNotIn("role: node-manager", self.rendered)
        self.assertNotIn("role: api-server", self.rendered)
        self.assertNotIn("role: edge", self.rendered)

    def test_collectors_receive_term_instead_of_the_image_systemd_signal(self) -> None:
        rendered = subprocess.check_output([
            "helm", "template", "akernel", str(CHART),
            "--set", "adx.tls.existingSecret=adx-test-tls",
            "--set", "monitoring.prometheusEndpoint=http://prometheus:9090/api/v1/write",
        ], text=True)
        pods = [r["spec"]["template"]["spec"] for r in yaml.safe_load_all(rendered)
                if r and r["kind"] == "Deployment"
                and r["metadata"]["name"] in ("akernel-adx-coordinator", "akernel-adx-ingress-api")]
        self.assertEqual(len(pods), 2)
        for pod in pods:
            collector = next(c for c in pod["containers"] if c["name"] == "otel-collector")
            self.assertEqual(collector["command"], ["/usr/local/bin/otelcol-contrib"])
            self.assertEqual(collector["lifecycle"]["preStop"]["exec"]["command"],
                             ["/bin/sh", "-c", "kill -TERM 1"])

    def test_port_host_domain_is_only_sent_to_ingress_when_configured(self) -> None:
        default_config = self.resource("ConfigMap", "akernel-adx-config")["data"]
        self.assertNotIn(
            "ADX_DATA_PLANE_INGRESS_PORT_HOST_DOMAIN",
            default_config["ingress-api.yaml"],
        )
        result = subprocess.run(
            [
                "helm",
                "template",
                "akernel",
                str(CHART),
                "--set",
                "adx.ingressApi.portHostDomain=sandbox.example.test",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        config = next(
            item["data"]
            for item in yaml.safe_load_all(result.stdout)
            if item
            and item.get("kind") == "ConfigMap"
            and item["metadata"]["name"] == "akernel-adx-config"
        )
        ingress_api = yaml.safe_load(config["ingress-api.yaml"])
        ingress = next(
            service
            for service in ingress_api["services"]
            if service["role"] == "ingress"
        )
        self.assertEqual(
            ingress["env"]["ADX_DATA_PLANE_INGRESS_PORT_HOST_DOMAIN"],
            "sandbox.example.test",
        )
        self.assertNotIn("ADX_DATA_PLANE_INGRESS_PORT_HOST_DOMAIN", config["node.yaml"])

    def test_ingress_routes_scheduler_administration_to_api_server(self) -> None:
        config = self.resource("ConfigMap", "akernel-adx-config")["data"]
        ingress_api = yaml.safe_load(config["ingress-api.yaml"])
        ingress = next(
            service
            for service in ingress_api["services"]
            if service["role"] == "ingress"
        )
        routes = ingress["env"]["ADX_DATA_PLANE_INGRESS_CONTROL_PLANE_ROUTES"]
        self.assertIn("prefix:/global-scheduler", routes.split(","))

    def test_api_server_uses_central_create(self) -> None:
        config = self.resource("ConfigMap", "akernel-adx-config")["data"]
        ingress_api = yaml.safe_load(config["ingress-api.yaml"])
        api_server = next(
            service
            for service in ingress_api["services"]
            if service["role"] == "apiserver"
        )
        self.assertEqual(api_server["config"]["create_mode"], "central")

    def test_default_replaces_legacy_control_plane(self) -> None:
        self.resource("StatefulSet", "akernel-adx-redis")
        self.resource("Deployment", "akernel-adx-coordinator")
        self.resource("Service", "akernel-adx-coordinator")
        self.resource("Deployment", "akernel-adx-ingress-api")
        self.resource("Service", "akernel-adx-ingress-api")
        self.resource("DaemonSet", "akernel-node")
        names = {item["metadata"]["name"] for item in self.resources}
        self.assertNotIn("akernel-master", names)
        self.assertNotIn("akernel-frontend", names)
        self.assertNotIn("akernel-etcd", names)

    def test_coordinator_and_ingress_api_preserve_control_image_override(self) -> None:
        result = subprocess.run(
            [
                "helm",
                "template",
                "akernel",
                str(CHART),
                "--set",
                "coordinator.image.repository=example.test/control,"
                "coordinator.image.tag=release",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        resources = [item for item in yaml.safe_load_all(result.stdout) if item]
        for name in ("akernel-adx-coordinator", "akernel-adx-ingress-api"):
            deployment = next(
                item
                for item in resources
                if item["kind"] == "Deployment" and item["metadata"]["name"] == name
            )
            image = deployment["spec"]["template"]["spec"]["containers"][0]["image"]
            self.assertEqual(image, "example.test/control:release")

    def test_coordinator_and_ingress_api_have_independent_adxctl_parents(self) -> None:
        config = self.resource("ConfigMap", "akernel-adx-config")["data"]
        coordinator = yaml.safe_load(config["coordinator.yaml"])
        ingress_api = yaml.safe_load(config["ingress-api.yaml"])
        self.assertEqual(
            [item["role"] for item in coordinator["services"]], ["coordinator"]
        )
        self.assertEqual(
            [item["role"] for item in ingress_api["services"]], ["apiserver", "ingress"]
        )
        expected = {
            "akernel-adx-coordinator": "/etc/akernel/adx-coordinator.yaml",
            "akernel-adx-ingress-api": "/etc/akernel/adx-ingress-api.yaml",
        }
        for name, path in expected.items():
            container = self.resource("Deployment", name)["spec"]["template"]["spec"]
            container = container["containers"][0]
            self.assertEqual(container["command"], ["/opt/adx/current/bin/adxctl"])
            self.assertEqual(container["args"], ["--config", path, "run"])

    def test_node_migrates_only_retired_adx_supervisor_state(self) -> None:
        pod = self.resource("DaemonSet", "akernel-node")["spec"]["template"]["spec"]
        migration = next(
            item
            for item in pod["initContainers"]
            if item["name"] == "migrate-adx-state"
        )
        command = migration["command"][2]
        self.assertIn("/home/akernel/adx/run/control", command)
        self.assertIn("/home/akernel/adx/run/config-[0-9]*", command)
        self.assertNotIn("/home/akernel/adx/checkpoints", command)
        self.assertNotIn("/home/akernel/adx/degraded", command)
        self.assertEqual(
            migration["volumeMounts"],
            [{"mountPath": "/home/akernel", "name": "home-disk"}],
        )

    def test_node_upgrade_control_uses_pod_storage(self) -> None:
        for ephemeral in (False, True):
            with self.subTest(ephemeral_home=ephemeral):
                resources, _ = render(values={"node": {"homeDisk": {"useEphemeralPVC": ephemeral}}})
                index = {(r["kind"], r["metadata"]["name"]): r for r in resources}
                config = index["ConfigMap", "akernel-adx-config"]["data"]
                deployment = yaml.safe_load(config["node.yaml"])
                service = next(s for s in deployment["services"] if s["role"] == "adxlet")
                directory = service["env"]["ADX_DATA_PLANE_RELAY_ACTIVITY_UDS_DIR"]
                self.assertEqual(directory, "/opt/adx/relay")
                self.assertEqual(service["config"]["proxy_socket"], f"{directory}/route.sock")

                pod = index["DaemonSet", "akernel-node"]["spec"]["template"]["spec"]
                node = next(c for c in pod["containers"] if c["name"] == "akernel-node")
                mounts = {m["mountPath"]: m for m in node["volumeMounts"]}
                self.assertIn(directory, mounts)
                mount = mounts[directory]
                self.assertFalse(mount.get("readOnly", False))
                volume = next(v for v in pod["volumes"] if v["name"] == mount["name"])
                self.assertEqual(volume["emptyDir"], {})
                self.assertEqual(mounts["/home/akernel"]["name"], "home-disk")
                self.assertEqual(deployment["state_dir"], "/home/akernel/adx/run/node")

    def test_node_collector_reads_only_the_node_supervisor_logs(self) -> None:
        result = subprocess.run(
            [
                "helm",
                "template",
                "akernel",
                str(CHART),
                "--set",
                "monitoring.lokiEndpoint=loki:3100",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        resources = [item for item in yaml.safe_load_all(result.stdout) if item]
        config = next(
            item
            for item in resources
            if item["kind"] == "ConfigMap"
            and item["metadata"]["name"] == "akernel-otel-collector-config"
        )
        collector = config["data"]["otel_config.yaml"]
        self.assertIn("/home/akernel/adx/run/node/logs/*.log", collector)
        self.assertNotIn("/home/akernel/adx/run/control", collector)
        self.assertNotIn("/home/akernel/adx/run/logs/*.log", collector)

    def test_retired_templates_are_removed(self) -> None:
        for directory in ("etcd", "frontend", "master", "traefik"):
            self.assertFalse((CHART / "templates" / directory).exists())
        self.assertNotIn("ETCD_ADDRESS", self.rendered)
        self.assertNotIn("YR_IMAGE_PROCESS_CONFIG", self.rendered)

    def test_internal_rpc_uses_network_identity_without_node_certificates(self) -> None:
        config = self.resource("ConfigMap", "akernel-adx-config")["data"]
        self.assertNotIn("node-pool:", config["coordinator.yaml"])
        self.assertIn("mode: network", config["coordinator.yaml"])
        self.assertIn("internal_security: network", config["ingress-api.yaml"])
        self.assertIn("mode: network", config["node.yaml"])
        self.assertNotIn(
            ".der",
            config["coordinator.yaml"]
            + config["ingress-api.yaml"]
            + config["node.yaml"],
        )
        self.assertIn(
            "state_dir: /home/akernel/adx/run/coordinator", config["coordinator.yaml"]
        )
        self.assertIn(
            "state_dir: /home/akernel/adx/run/ingress-api", config["ingress-api.yaml"]
        )
        self.assertIn("state_dir: /home/akernel/adx/run/node", config["node.yaml"])
        self.assertIn("node_id: ${NODE_NAME}", config["node.yaml"])
        self.assertIn("advertised_address: ${INSTANCE_IP}:19001", config["node.yaml"])
        daemonset = self.resource("DaemonSet", "akernel-node")
        container = daemonset["spec"]["template"]["spec"]["containers"][0]
        env = {item["name"]: item.get("value") for item in container["env"]}
        self.assertNotIn("AKERNEL_CONTROL_PLANE", env)
        self.assertEqual(env["AKERNEL_ADX_CONFIG"], "/etc/akernel/adx-node.yaml")

        volumes = {
            item["name"]: item
            for item in daemonset["spec"]["template"]["spec"]["volumes"]
        }
        self.assertNotIn("adx-credentials", volumes)
        coordinator = self.resource("Deployment", "akernel-adx-coordinator")
        coordinator_secret = next(
            v["secret"]
            for v in coordinator["spec"]["template"]["spec"]["volumes"]
            if v["name"] == "credentials"
        )
        self.assertEqual({i["key"] for i in coordinator_secret["items"]}, {"admin-key"})
        ingress_api = self.resource("Deployment", "akernel-adx-ingress-api")
        ingress_secret = next(
            v["secret"]
            for v in ingress_api["spec"]["template"]["spec"]["volumes"]
            if v["name"] == "credentials"
        )
        self.assertEqual(
            {i["key"] for i in ingress_secret["items"]}, {"public.pem", "public.key"}
        )

    def test_ingress_api_keeps_control_and_data_ports_separate(self) -> None:
        service = self.resource("Service", "akernel-adx-ingress-api")
        ports = {port["name"]: port["port"] for port in service["spec"]["ports"]}
        self.assertEqual(ports["control"], 8443)
        self.assertEqual(ports["data"], 8080)

    def test_public_ingress_service_is_opt_in(self) -> None:
        names = {
            item["metadata"]["name"]
            for item in self.resources
            if item.get("kind") == "Service"
        }
        self.assertNotIn("akernel-adx-public", names)

    def test_public_ingress_service_exposes_standard_sdk_ports(self) -> None:
        result = subprocess.run(
            [
                "helm",
                "template",
                "akernel",
                str(CHART),
                "--namespace",
                "akernel-system",
                "--set",
                "adx.ingressApi.publicService.enabled=true",
                "--set",
                "adx.ingressApi.publicService.type=LoadBalancer",
                "--set-string",
                "adx.ingressApi.publicService.annotations.example\\.com/exposure=trial",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        service = next(
            item
            for item in yaml.safe_load_all(result.stdout)
            if item
            and item.get("kind") == "Service"
            and item["metadata"]["name"] == "akernel-adx-public"
        )
        self.assertEqual(service["spec"]["type"], "LoadBalancer")
        self.assertEqual(
            service["metadata"]["annotations"]["example.com/exposure"],
            "trial",
        )
        self.assertEqual(
            service["spec"]["selector"], {"app": "akernel-adx-ingress-api"}
        )
        ports = {port["name"]: port for port in service["spec"]["ports"]}
        self.assertEqual(ports["control"]["port"], 443)
        self.assertEqual(ports["control"]["targetPort"], "control")
        self.assertEqual(ports["data"]["port"], 80)
        self.assertEqual(ports["data"]["targetPort"], "data")

    def test_public_ingress_accepts_custom_ports_and_rejects_conflicts(self) -> None:
        arguments = [
            "helm",
            "template",
            "akernel",
            str(CHART),
            "--set",
            "adx.ingressApi.publicService.enabled=true",
            "--set",
            "adx.ingressApi.publicService.controlPort=9443",
            "--set",
            "adx.ingressApi.publicService.dataPort=9080",
        ]
        result = subprocess.run(arguments, check=True, capture_output=True, text=True)
        service = next(
            item
            for item in yaml.safe_load_all(result.stdout)
            if item
            and item["kind"] == "Service"
            and item["metadata"]["name"] == "akernel-adx-public"
        )
        ports = {p["name"]: p["port"] for p in service["spec"]["ports"]}
        self.assertEqual(ports, {"control": 9443, "data": 9080})
        for port in ("9443", "0", "65536", "9080.5"):
            with self.subTest(data_port=port):
                invalid = subprocess.run(
                    arguments
                    + ["--set", f"adx.ingressApi.publicService.dataPort={port}"],
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(invalid.returncode, 0)
                self.assertIn("distinct ports", invalid.stderr)

    def test_public_service_handles_private_and_nodeport_exposure(self) -> None:
        for service_type in ("ClusterIP", "NodePort"):
            with self.subTest(service_type=service_type):
                result = subprocess.run(
                    [
                        "helm",
                        "template",
                        "akernel",
                        str(CHART),
                        "--set",
                        "adx.ingressApi.publicService.enabled=true",
                        "--set",
                        f"adx.ingressApi.publicService.type={service_type}",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                service = next(
                    item
                    for item in yaml.safe_load_all(result.stdout)
                    if item
                    and item["kind"] == "Service"
                    and item["metadata"]["name"] == "akernel-adx-public"
                )
                self.assertEqual(service["spec"]["type"], service_type)
                self.assertEqual(
                    "externalTrafficPolicy" in service["spec"],
                    service_type == "NodePort",
                )

    def test_redis_is_single_member_aof_with_persistent_storage(self) -> None:
        redis = self.resource("StatefulSet", "akernel-adx-redis")
        self.assertEqual(redis["spec"]["replicas"], 1)
        container = redis["spec"]["template"]["spec"]["containers"][0]
        self.assertIn("--appendonly", container["args"])
        self.assertIn("everysec", container["args"])
        claims = redis["spec"]["volumeClaimTemplates"]
        self.assertEqual(claims[0]["metadata"]["name"], "data")

    def test_managed_redis_accepts_only_control_and_node_pods(self) -> None:
        redis = self.resource("StatefulSet", "akernel-adx-redis")
        args = redis["spec"]["template"]["spec"]["containers"][0]["args"]
        self.assertIn("--protected-mode", args)
        self.assertEqual(args[args.index("--protected-mode") + 1], "no")
        policy = self.resource("NetworkPolicy", "akernel-adx-redis")
        self.assertEqual(
            policy["spec"]["podSelector"]["matchLabels"], {"app": "akernel-adx-redis"}
        )
        rule = policy["spec"]["ingress"][0]
        self.assertEqual(rule["ports"], [{"protocol": "TCP", "port": 6379}])
        self.assertEqual(
            rule["from"],
            [
                {
                    "podSelector": {
                        "matchExpressions": [
                            {
                                "key": "app",
                                "operator": "In",
                                "values": [
                                    "akernel-adx-coordinator",
                                    "akernel-adx-ingress-api",
                                    "node",
                                ],
                            }
                        ]
                    }
                }
            ],
        )

    def test_managed_redis_requires_a_separate_secret(self) -> None:
        import base64

        secret = self.resource("Secret", "akernel-adx-redis-auth")
        password = base64.b64decode(secret["data"]["password"]).decode()
        self.assertRegex(password, r"^[A-Za-z0-9]{64}$")
        redis = self.resource("StatefulSet", "akernel-adx-redis")["spec"]["template"][
            "spec"
        ]["containers"][0]
        self.assertIn("--requirepass", " ".join(redis["command"]))
        self.assertEqual(
            redis["env"][0]["valueFrom"]["secretKeyRef"],
            {"name": "akernel-adx-redis-auth", "key": "password"},
        )
        for kind, name in (
            ("Deployment", "akernel-adx-coordinator"),
            ("Deployment", "akernel-adx-ingress-api"),
            ("DaemonSet", "akernel-node"),
        ):
            env = self.resource(kind, name)["spec"]["template"]["spec"]["containers"][
                0
            ]["env"]
            auth = next(
                i for i, item in enumerate(env) if item["name"] == "ADX_REDIS_PASSWORD"
            )
            url = next(
                i for i, item in enumerate(env) if item["name"] == "ADX_REDIS_URL"
            )
            self.assertLess(auth, url)
            self.assertEqual(
                env[auth]["valueFrom"]["secretKeyRef"],
                {"name": "akernel-adx-redis-auth", "key": "password"},
            )
            self.assertIn(":$(ADX_REDIS_PASSWORD)@", env[url]["value"])

    def test_coordinator_and_ingress_api_have_independent_probes(self) -> None:
        coordinator = self.resource("Deployment", "akernel-adx-coordinator")
        container = coordinator["spec"]["template"]["spec"]["containers"][0]
        for probe in ("readinessProbe", "livenessProbe"):
            command = " ".join(container[probe]["exec"]["command"])
            self.assertIn("/dev/tcp/127.0.0.1/19000", command)
            self.assertNotIn("18080", command)
        ingress_api = self.resource("Deployment", "akernel-adx-ingress-api")
        container = ingress_api["spec"]["template"]["spec"]["containers"][0]
        for probe in ("readinessProbe", "livenessProbe"):
            self.assertEqual(
                container[probe]["httpGet"], {"path": "/healthz", "port": "health"}
            )

    def test_control_generated_state_is_reset_on_container_restart(self) -> None:
        for name in ("akernel-adx-coordinator", "akernel-adx-ingress-api"):
            pod = self.resource("Deployment", name)["spec"]["template"]["spec"]
            mounts = pod["containers"][0]["volumeMounts"]
            self.assertNotIn("/home/akernel", [item["mountPath"] for item in mounts])

    def test_external_redis_uses_a_secret_and_omits_managed_redis(self) -> None:
        result = subprocess.run(
            [
                "helm",
                "template",
                "akernel",
                str(CHART),
                "--namespace",
                "akernel-system",
                "--set",
                "adx.redis.mode=external",
                "--set",
                "adx.redis.external.existingSecret=external-redis",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        resources = [item for item in yaml.safe_load_all(result.stdout) if item]
        names = {item["metadata"]["name"] for item in resources}
        self.assertNotIn("akernel-adx-redis", names)
        deployments = [
            item
            for item in resources
            if item["kind"] == "Deployment"
            and item["metadata"]["name"]
            in {"akernel-adx-coordinator", "akernel-adx-ingress-api"}
        ]
        self.assertEqual(len(deployments), 2)
        node = next(item for item in resources if item["kind"] == "DaemonSet")
        for workload in (*deployments, node):
            environment = workload["spec"]["template"]["spec"]["containers"][0]["env"]
            redis = next(
                item for item in environment if item["name"] == "ADX_REDIS_URL"
            )
            self.assertEqual(
                redis["valueFrom"]["secretKeyRef"],
                {"name": "external-redis", "key": "redis-url"},
            )

    def test_external_redis_requires_a_secret(self) -> None:
        result = subprocess.run(
            [
                "helm",
                "template",
                "akernel",
                str(CHART),
                "--set",
                "adx.redis.mode=external",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("adx.redis.external.existingSecret is required", result.stderr)

    def test_adx_mode_does_not_render_unused_legacy_control_secrets(self) -> None:
        names = {item["metadata"]["name"] for item in self.resources}
        self.assertNotIn("akernel-component-tls", names)
        self.assertNotIn("akernel-master-secret", names)

    def test_production_profile_renders_in_core_and_umbrella(self) -> None:
        profile = yaml.safe_load((CHART / "values-production.yaml").read_text())
        for umbrella in (False, True):
            with self.subTest(umbrella=umbrella):
                values = {"core": profile, "monitor": {"enabled": False}} if umbrella else profile
                resources, _ = render(values=values, umbrella=umbrella)
                objects = {(r["kind"], r["metadata"]["name"]): r for r in resources}
                for kind, name, role in (
                    ("Deployment", "akernel-adx-coordinator", "coordinator"),
                    ("Deployment", "akernel-adx-ingress-api", "ingressApi"),
                    ("StatefulSet", "akernel-adx-redis", "redis"),
                ):
                    spec = objects[kind, name]["spec"]
                    self.assertEqual(spec["template"]["spec"]["containers"][0]["resources"],
                                     profile["adx"][role]["resources"])
                self.assertEqual(objects["StatefulSet", "akernel-adx-redis"]["spec"]
                                 ["volumeClaimTemplates"][0]["spec"]["resources"]["requests"]["storage"],
                                 profile["adx"]["redis"]["persistence"]["size"])
                for kind, name in (("DaemonSet", "akernel-node"), ("ConfigMap", "akernel-adx-config")):
                    self.assertEqual(objects[kind, name], self.resource(kind, name))

    def test_production_api_host_separation_and_disruption_budget(self) -> None:
        for replicas in (4, 8):
            with self.subTest(replicas=replicas):
                resources, _ = render(f"adx.ingressApi.replicas={replicas}",
                                      values=yaml.safe_load((CHART / "values-production.yaml").read_text()))
                objects = {(r["kind"], r["metadata"]["name"]): r for r in resources}
                api = objects["Deployment", "akernel-adx-ingress-api"]["spec"]
                self.assertEqual(api["replicas"], replicas)
                pod = api["template"]["spec"]
                rule = pod["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"][0]
                self.assertEqual(rule["topologyKey"], "kubernetes.io/hostname")
                self.assertEqual(rule["labelSelector"]["matchLabels"], api["selector"]["matchLabels"])
                self.assertEqual(pod["topologySpreadConstraints"][0]["whenUnsatisfiable"], "ScheduleAnyway")
                self.assertEqual(api["strategy"]["rollingUpdate"], {"maxSurge": 0, "maxUnavailable": 1})
                self.assertEqual(objects["PodDisruptionBudget", "akernel-adx-ingress-api"]["spec"]["minAvailable"],
                                 replicas - 1)

    def test_redis_placement_preserves_storage_and_container_configuration(self) -> None:
        placement = {
            "nodeSelector": {"pool": "control"},
            "tolerations": [{"key": "control", "operator": "Exists", "effect": "NoSchedule"}],
            "affinity": {"podAntiAffinity": {"preferredDuringSchedulingIgnoredDuringExecution": [{
                "weight": 100, "podAffinityTerm": {
                    "topologyKey": "kubernetes.io/hostname",
                    "labelSelector": {"matchLabels": {"app": "akernel-adx-coordinator"}},
                },
            }]}},
        }
        resources, _ = render(values={"adx": {"redis": placement}})
        actual = next(r for r in resources if r["kind"] == "StatefulSet" and
                      r["metadata"]["name"] == "akernel-adx-redis")
        expected = copy.deepcopy(self.resource("StatefulSet", "akernel-adx-redis"))
        expected["spec"]["template"]["spec"].update(placement)
        self.assertEqual(actual, expected)

    def test_multiple_coordinator_replicas_are_rejected(self) -> None:
        result = subprocess.run(
            [
                "helm",
                "template",
                "akernel",
                str(CHART),
                "--set",
                "adx.coordinator.replicas=2",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("adx.coordinator.replicas must be 1", result.stderr)

    def test_execd_auth_wiring_when_enabled(self) -> None:
        defaults = yaml.safe_load((CHART / "values.yaml").read_text())
        self.assertIs(defaults["adx"]["execdAuth"]["enabled"], False)
        self.assertIs(defaults["adx"]["execdAuth"]["filteredExecdQualified"], False)

        default_cm = self.resource("ConfigMap", "akernel-adx-config")
        self.assertNotIn("environment-files.json", default_cm["data"])
        self.assertNotIn("EXECD_HTTP_TOKEN", default_cm["data"]["node.yaml"])
        self.assertNotIn("EXECD_HTTP_TOKEN", default_cm["data"]["ingress-api.yaml"])
        self.assertNotIn("EXECD_HTTP_TOKEN", default_cm["data"]["coordinator.yaml"])

        for umbrella in (False, True):
            with self.subTest(umbrella=umbrella):
                execd_auth = {
                    "enabled": True,
                    "filteredExecdQualified": True,
                    "existingSecret": "custom-execd-secret",
                    "key": "custom-token-key",
                }
                values = {"adx": {"execdAuth": execd_auth}}
                if umbrella:
                    values = {"core": values, "monitor": {"enabled": False}}
                resources, _ = render(values=values, umbrella=umbrella)
                cm = next(
                    r for r in resources
                    if r["kind"] == "ConfigMap" and r["metadata"]["name"] == "akernel-adx-config"
                )
                files_cfg = json.loads(cm["data"]["environment-files.json"])
                self.assertEqual(files_cfg, {"port": 50090, "token_env": "ADX_EXECD_HTTP_TOKEN"})

                node_cfg = yaml.safe_load(cm["data"]["node.yaml"])
                self.assertEqual(
                    node_cfg["services"][0]["config"]["execd_env"]["EXECD_HTTP_TOKEN"],
                    "${ADX_EXECD_HTTP_TOKEN}",
                )
                self.assertNotIn("EXECD_HTTP_TOKEN", node_cfg["runtime_profile"]["env"])

                ingress_cfg = yaml.safe_load(cm["data"]["ingress-api.yaml"])
                ingress_svc = next(s for s in ingress_cfg["services"] if s["id"] == "ingress")
                self.assertEqual(
                    ingress_svc["env"]["ADX_ENVIRONMENT_FILES_CONFIG"],
                    "/etc/adx-iac/environment-files.json",
                )
                self.assertEqual(
                    ingress_svc["env"]["ADX_EXECD_HTTP_TOKEN"],
                    "${ADX_EXECD_HTTP_TOKEN}",
                )
                self.assertNotIn("EXECD_HTTP_TOKEN", ingress_cfg["runtime_profile"]["env"])
                self.assertEqual(cm["data"]["coordinator.yaml"], default_cm["data"]["coordinator.yaml"])

                expected_secret_ref = {"name": "custom-execd-secret", "key": "custom-token-key"}
                ds = next(
                    r for r in resources
                    if r["kind"] == "DaemonSet" and r["metadata"]["name"] == "akernel-node"
                )
                ds_env = {e["name"]: e for e in ds["spec"]["template"]["spec"]["containers"][0]["env"]}
                self.assertEqual(
                    ds_env["ADX_EXECD_HTTP_TOKEN"]["valueFrom"]["secretKeyRef"],
                    expected_secret_ref,
                )

                dep = next(
                    r for r in resources
                    if r["kind"] == "Deployment" and r["metadata"]["name"] == "akernel-adx-ingress-api"
                )
                dep_container = dep["spec"]["template"]["spec"]["containers"][0]
                dep_env = {e["name"]: e for e in dep_container["env"]}
                self.assertEqual(
                    dep_env["ADX_EXECD_HTTP_TOKEN"]["valueFrom"]["secretKeyRef"],
                    expected_secret_ref,
                )
                self.assertIn(
                    {
                        "name": "config",
                        "mountPath": "/etc/adx-iac/environment-files.json",
                        "subPath": "environment-files.json",
                        "readOnly": True,
                    },
                    dep_container["volumeMounts"],
                )

                # Token Secret must only reach the main akernel-node and ingress-api containers.
                for workload in resources:
                    if workload["kind"] not in {"Deployment", "DaemonSet", "StatefulSet"}:
                        continue
                    pod_spec = workload["spec"]["template"]["spec"]
                    for container in pod_spec.get("initContainers", []):
                        env_names = {e["name"] for e in container.get("env", [])}
                        self.assertNotIn("ADX_EXECD_HTTP_TOKEN", env_names)
                    for container in pod_spec.get("containers", []):
                        env_names = {e["name"] for e in container.get("env", [])}
                        expected = (
                            (workload["metadata"]["name"] == "akernel-node" and container["name"] == "akernel-node")
                            or (workload["metadata"]["name"] == "akernel-adx-ingress-api" and container["name"] == "ingress-api")
                        )
                        self.assertEqual("ADX_EXECD_HTTP_TOKEN" in env_names, expected)

    def test_execd_auth_keeps_runtime_profile_identical_across_enable_and_rotation(self) -> None:
        default_cm = self.resource("ConfigMap", "akernel-adx-config")
        default_node_profile = yaml.safe_load(default_cm["data"]["node.yaml"])["runtime_profile"]
        default_ingress_profile = yaml.safe_load(default_cm["data"]["ingress-api.yaml"])["runtime_profile"]
        self.assertEqual(default_ingress_profile, default_node_profile)
        self.assertNotIn("EXECD_HTTP_TOKEN", default_node_profile["env"])

        for secret_name, key_name in (
            ("execd-auth-secret-a", "token-a"),
            ("execd-auth-secret-b", "token-b"),
        ):
            with self.subTest(secret=secret_name, key=key_name):
                resources, _ = render(
                    values={
                        "adx": {
                            "execdAuth": {
                                "enabled": True,
                                "filteredExecdQualified": True,
                                "existingSecret": secret_name,
                                "key": key_name,
                            }
                        }
                    }
                )
                cm = next(
                    r for r in resources
                    if r["kind"] == "ConfigMap" and r["metadata"]["name"] == "akernel-adx-config"
                )
                node_cfg = yaml.safe_load(cm["data"]["node.yaml"])
                ingress_cfg = yaml.safe_load(cm["data"]["ingress-api.yaml"])
                self.assertEqual(node_cfg["runtime_profile"], default_node_profile)
                self.assertEqual(ingress_cfg["runtime_profile"], default_ingress_profile)
                self.assertNotIn("EXECD_HTTP_TOKEN", node_cfg["runtime_profile"]["env"])
                self.assertNotIn("EXECD_HTTP_TOKEN", ingress_cfg["runtime_profile"]["env"])
                self.assertEqual(
                    node_cfg["services"][0]["config"]["execd_env"]["EXECD_HTTP_TOKEN"],
                    "${ADX_EXECD_HTTP_TOKEN}",
                )
                ingress_svc = next(s for s in ingress_cfg["services"] if s["id"] == "ingress")
                self.assertEqual(
                    ingress_svc["env"]["ADX_ENVIRONMENT_FILES_CONFIG"],
                    "/etc/adx-iac/environment-files.json",
                )
                self.assertEqual(
                    ingress_svc["env"]["ADX_EXECD_HTTP_TOKEN"],
                    "${ADX_EXECD_HTTP_TOKEN}",
                )
                self.assertEqual(
                    json.loads(cm["data"]["environment-files.json"]),
                    {"port": 50090, "token_env": "ADX_EXECD_HTTP_TOKEN"},
                )
                expected_ref = {"name": secret_name, "key": key_name}
                for kind, name in (
                    ("DaemonSet", "akernel-node"),
                    ("Deployment", "akernel-adx-ingress-api"),
                ):
                    workload = next(
                        r for r in resources
                        if r["kind"] == kind and r["metadata"]["name"] == name
                    )
                    env = {e["name"]: e for e in workload["spec"]["template"]["spec"]["containers"][0]["env"]}
                    self.assertEqual(env["ADX_EXECD_HTTP_TOKEN"]["valueFrom"]["secretKeyRef"], expected_ref)

    def test_execd_auth_requires_filtered_execd_qualification(self) -> None:
        base_args = [
            "helm",
            "template",
            "akernel",
            str(CHART),
            "--set",
            "adx.tls.existingSecret=adx-test-tls",
            "--set",
            "adx.execdAuth.enabled=true",
            "--set",
            "adx.execdAuth.existingSecret=foo",
        ]
        for template in (
            None,
            "templates/adx/configmap.yaml",
            "templates/adx/ingress-api.yaml",
            "templates/node/daemonset.yaml",
        ):
            with self.subTest(template=template):
                cmd = [*base_args, *(["-s", template] if template else [])]
                result = subprocess.run(cmd, check=False, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("adx.execdAuth.filteredExecdQualified=true", result.stderr)
                self.assertIn("agent-dx #700", result.stderr)

        qualified = subprocess.run(
            [*base_args, "--set", "adx.execdAuth.filteredExecdQualified=true"],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(qualified.returncode, 0, qualified.stderr)

        # Marking a runtime qualified while keeping auth disabled must stay off.
        disabled_resources, _ = render(
            values={"adx": {"execdAuth": {"enabled": False, "filteredExecdQualified": True}}}
        )
        disabled_cm = next(
            r for r in disabled_resources
            if r["kind"] == "ConfigMap" and r["metadata"]["name"] == "akernel-adx-config"
        )
        self.assertEqual(disabled_cm, self.resource("ConfigMap", "akernel-adx-config"))

    def test_execd_auth_rejects_invalid_settings(self) -> None:
        cli_cases = [
            (
                "enabled-int",
                ["--set", "adx.execdAuth.enabled=1"],
                "adx.execdAuth.enabled must be a boolean",
            ),
            (
                "enabled-uppercase-string",
                ["--set-string", "adx.execdAuth.enabled=TRUE"],
                "adx.execdAuth.enabled must be a boolean",
            ),
            (
                "enabled-lowercase-string",
                ["--set-string", "adx.execdAuth.enabled=true"],
                "adx.execdAuth.enabled must be a boolean",
            ),
            (
                "enabled-false-string",
                ["--set-string", "adx.execdAuth.enabled=false"],
                "adx.execdAuth.enabled must be a boolean",
            ),
            (
                "enabled-null",
                ["--set", "adx.execdAuth.enabled=null"],
                "adx.execdAuth.enabled must be a boolean",
            ),
            (
                "qualified-int",
                ["--set", "adx.execdAuth.filteredExecdQualified=1"],
                "adx.execdAuth.filteredExecdQualified must be a boolean",
            ),
            (
                "qualified-string",
                ["--set-string", "adx.execdAuth.filteredExecdQualified=TRUE"],
                "adx.execdAuth.filteredExecdQualified must be a boolean",
            ),
            (
                "qualified-null",
                ["--set", "adx.execdAuth.filteredExecdQualified=null"],
                "adx.execdAuth.filteredExecdQualified must be a boolean",
            ),
            (
                "execdAuth-non-mapping",
                ["--set", "adx.execdAuth=true"],
                "adx.execdAuth must be a mapping",
            ),
            (
                "empty-secret",
                [
                    "--set", "adx.execdAuth.enabled=true",
                    "--set", "adx.execdAuth.filteredExecdQualified=true",
                    "--set", "adx.execdAuth.existingSecret=",
                ],
                "adx.execdAuth.existingSecret",
            ),
            (
                "whitespace-secret",
                [
                    "--set", "adx.execdAuth.enabled=true",
                    "--set", "adx.execdAuth.filteredExecdQualified=true",
                    "--set-string", "adx.execdAuth.existingSecret=   ",
                ],
                "adx.execdAuth.existingSecret",
            ),
            (
                "secret-with-space",
                [
                    "--set", "adx.execdAuth.enabled=true",
                    "--set", "adx.execdAuth.filteredExecdQualified=true",
                    "--set-string", "adx.execdAuth.existingSecret=bad secret",
                ],
                "adx.execdAuth.existingSecret",
            ),
            (
                "non-string-secret",
                [
                    "--set", "adx.execdAuth.enabled=true",
                    "--set", "adx.execdAuth.filteredExecdQualified=true",
                    "--set", "adx.execdAuth.existingSecret=123",
                ],
                "adx.execdAuth.existingSecret",
            ),
            (
                "null-secret",
                [
                    "--set", "adx.execdAuth.enabled=true",
                    "--set", "adx.execdAuth.filteredExecdQualified=true",
                    "--set", "adx.execdAuth.existingSecret=null",
                ],
                "adx.execdAuth.existingSecret",
            ),
            (
                "empty-key",
                [
                    "--set", "adx.execdAuth.enabled=true",
                    "--set", "adx.execdAuth.filteredExecdQualified=true",
                    "--set", "adx.execdAuth.existingSecret=valid-secret",
                    "--set", "adx.execdAuth.key=",
                ],
                "adx.execdAuth.key",
            ),
            (
                "whitespace-key",
                [
                    "--set", "adx.execdAuth.enabled=true",
                    "--set", "adx.execdAuth.filteredExecdQualified=true",
                    "--set", "adx.execdAuth.existingSecret=valid-secret",
                    "--set-string", "adx.execdAuth.key=   ",
                ],
                "adx.execdAuth.key",
            ),
            (
                "key-with-space",
                [
                    "--set", "adx.execdAuth.enabled=true",
                    "--set", "adx.execdAuth.filteredExecdQualified=true",
                    "--set", "adx.execdAuth.existingSecret=valid-secret",
                    "--set-string", "adx.execdAuth.key=bad key",
                ],
                "adx.execdAuth.key",
            ),
            (
                "non-string-key",
                [
                    "--set", "adx.execdAuth.enabled=true",
                    "--set", "adx.execdAuth.filteredExecdQualified=true",
                    "--set", "adx.execdAuth.existingSecret=valid-secret",
                    "--set", "adx.execdAuth.key=123",
                ],
                "adx.execdAuth.key",
            ),
            (
                "null-key",
                [
                    "--set", "adx.execdAuth.enabled=true",
                    "--set", "adx.execdAuth.filteredExecdQualified=true",
                    "--set", "adx.execdAuth.existingSecret=valid-secret",
                    "--set", "adx.execdAuth.key=null",
                ],
                "adx.execdAuth.key",
            ),
        ]
        for label, extra_args, expected_error in cli_cases:
            for template in (
                None,
                "templates/adx/configmap.yaml",
                "templates/adx/ingress-api.yaml",
                "templates/node/daemonset.yaml",
            ):
                with self.subTest(case=label, template=template):
                    cmd = [
                        "helm",
                        "template",
                        "akernel",
                        str(CHART),
                        "--set",
                        "adx.tls.existingSecret=adx-test-tls",
                        *extra_args,
                        *(["-s", template] if template else []),
                    ]
                    result = subprocess.run(cmd, check=False, capture_output=True, text=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(expected_error, result.stderr)

        for field, bad_value in (
            ("existingSecret", "\t\n "),
            ("key", "\t\n "),
        ):
            with self.subTest(field=field, bad_value=bad_value):
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    render(
                        values={
                            "adx": {
                                "execdAuth": {
                                    "enabled": True,
                                    "filteredExecdQualified": True,
                                    "existingSecret": "valid-secret",
                                    "key": "valid-key",
                                    field: bad_value,
                                }
                            }
                        }
                    )
                self.assertIn(f"adx.execdAuth.{field}", error.exception.stderr)

    def test_execd_auth_defaults_when_reused_values_omit_section(self) -> None:
        defaults = yaml.safe_load((CHART / "values.yaml").read_text())
        with tempfile.TemporaryDirectory() as directory:
            chart = Path(directory) / "core"
            shutil.copytree(CHART, chart)
            prior_values = copy.deepcopy(defaults)
            del prior_values["adx"]["execdAuth"]
            (chart / "values.yaml").write_text(yaml.safe_dump(prior_values))
            resources, _ = render(chart=chart)
            cm = next(
                r for r in resources
                if r["kind"] == "ConfigMap" and r["metadata"]["name"] == "akernel-adx-config"
            )
            self.assertEqual(cm, self.resource("ConfigMap", "akernel-adx-config"))


if __name__ == "__main__":
    unittest.main()
