#!/usr/bin/env python3
"""Check log, trace and dashboard scope in isolated Grafana fixtures."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

import yaml

ROOT = Path(__file__).resolve().parents[3]
MONITOR = ROOT / "deploy/akernel/charts/monitor"
HTTP = build_opener(ProxyHandler({}))


def request(url: str, value: dict | None = None) -> dict:
    data = None if value is None else json.dumps(value).encode()
    with HTTP.open(Request(url, data=data, headers={"Content-Type": "application/json"}), timeout=10) as reply:
        body = reply.read()
        return json.loads(body) if body else {}


def wait(predicate, seconds: int = 90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            result = predicate()
            if result:
                return result
        except OSError:
            pass
        time.sleep(2)
    raise TimeoutError("signal query did not reach the expected result")


def check_control_severity(output, start, loki_url, name, checks):
    """Run the shipped filelog/normalization pipeline before checking normalized severity."""
    control = ROOT / "deploy/akernel/charts/core/files/otel-collector/control.yaml"
    version = re.search(r"^ARG OTELCOL_CONTRIB_VERSION=(.+)$", (ROOT / "builder/node.Dockerfile").read_text(), re.MULTILINE)[1]
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    begin = time.time_ns() - 60000000000
    for index, cluster in enumerate(("cluster.a", "clusterxa")):
        logs = output / ("collector-input-" + str(index))
        logs.mkdir()
        def record(level, message):
            return json.dumps({"timestamp": stamp, "level": level, "fields": {"message": message}}) + "\n"
        (logs / "coordinator.log").write_text(
            record("WARN", "ordinary warning from " + cluster)
            + record("ERROR", "ordinary error from " + cluster)
            + record("INFO", "ordinary information from " + cluster))
        (logs / "adx-runtime.log").write_text(record("WARN", "runtime warning must be excluded " + cluster))
        cfg = yaml.safe_load(control.read_text())
        # Keep the actual filelog operators and all shipped log processors.
        # Only isolate the input directory, state and exporter endpoint.
        cfg["receivers"] = {"filelog/adx": cfg["receivers"]["filelog/adx"]}
        cfg["extensions"]["file_storage"]["directory"] = "/tmp/collector-state"
        cfg["exporters"] = {"otlphttp/loki": cfg["exporters"]["otlphttp/loki"]}
        cfg["exporters"]["otlphttp/loki"]["endpoint"] = "http://" + name + "-loki:3100/otlp"
        pipeline = cfg["service"]["pipelines"]["logs"]
        pipeline["receivers"] = ["filelog/adx"]
        cfg["processors"] = {key: cfg["processors"][key] for key in pipeline["processors"]}
        cfg["service"]["pipelines"] = {"logs": pipeline}
        start("collector-" + str(index), "otel/opentelemetry-collector-contrib:" + version, [], cfg,
              ["--tmpfs", "/tmp:rw,mode=1777", "-v", str(logs) + ":/logs:ro",
               "-e", "AKERNEL_CLUSTER_NAME=" + cluster,
               "-e", "AKERNEL_ENV=shared"], ["--config=/config.yaml"])
    expr = ('sum by (cluster, adx_env) (count_over_time({cluster=~"$cluster",adx_env=~"$adx_env",'
            'component_name!="adx-runtime"} | level=~"(?i)error|warn" [5m]))')
    all_value = ".+"
    def evaluate(selected, metric=True):
        regex = selected if selected == all_value else re.escape(selected)
        query = expr.replace("$cluster", regex.replace("\\", "\\\\")).replace("$adx_env", "shared")
        path = "/loki/api/v1/query?" if metric else "/loki/api/v1/query_range?"
        if not metric:
            query = '{cluster=~"' + regex.replace("\\", "\\\\") + '",adx_env="shared",component_name="adx-coordinator"}'
        params = {"query": query}
        if not metric:
            params.update(start=str(begin), end=str(time.time_ns()), limit=100)
        return request(loki_url + path + urlencode(params))["data"]["result"]
    for cluster in ("cluster.a", "clusterxa", all_value):
        expected = {cluster: 2} if cluster != all_value else {"cluster.a": 2, "clusterxa": 2}
        wait(lambda: {row["metric"]["cluster"]: float(row["value"][1]) for row in evaluate(cluster)} == expected)
        checks.append("Collector normalized control severity " + cluster)
    rows = evaluate(all_value, metric=False)
    messages = [line for row in rows for _, line in row["values"]]
    assert len(messages) == 6 and all(not line.startswith("{") for line in messages), rows
    checks.append("shipped Collector normalized plain log bodies")


def browser_pages(profile):
    port = (profile / "DevToolsActivePort").read_text().splitlines()[0]
    return [page for page in request("http://127.0.0.1:" + port + "/json/list") if page.get("type") == "page"]


def browse_dashboard(chrome, output, case, url, observe):
    from websockets.sync.client import connect

    profile = output / ("chrome-profile-" + case)
    with (output / ("chrome-" + case + ".log")).open("w") as log:
        process = subprocess.Popen(
            [chrome, "--headless=new", "--no-sandbox", "--disable-gpu",
             "--disable-dev-shm-usage", "--disable-background-networking", "--no-first-run",
             "--remote-debugging-port=0", "--user-data-dir=" + str(profile),
             "--window-size=1800,3000", url],
            stdout=subprocess.DEVNULL, stderr=log,
        )
        try:
            return observe(profile)
        finally:
            # Keep the rendered DOM even when waiting or assertions fail.
            try:
                page = browser_pages(profile)[0]
                with connect(page["webSocketDebuggerUrl"], open_timeout=10, max_size=8 * 1024 * 1024) as ws:
                    ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {
                        "expression": "document.documentElement.outerHTML", "returnByValue": True}}))
                    reply = json.loads(ws.recv(timeout=10))
                (output / ("chrome-" + case + ".html")).write_text(reply["result"]["result"]["value"])
            except Exception as error:
                (output / ("chrome-" + case + "-capture-error.txt")).write_text(str(error))
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)


def browser_evaluate(ws, expression, *, user_gesture=False):
    ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {
        "expression": expression, "returnByValue": True, "userGesture": user_gesture}}))
    return json.loads(ws.recv(timeout=10))["result"]["result"].get("value")


def check_dashboard(chrome, output, grafana, uid, variables, expected):
    from websockets.sync.client import connect

    def observe(profile):
        def loaded():
            if not (profile / "DevToolsActivePort").exists():
                return False
            pages = browser_pages(profile)
            if not pages:
                return False
            with connect(pages[0]["webSocketDebuggerUrl"], open_timeout=10) as ws:
                text = browser_evaluate(ws, "document.body?.innerText") or ""
                return all(item in text for item in expected) and "node-east" not in text and "coordinator-east" not in text
        wait(loaded, 60)

    params = {"var-cluster": "cluster.a", "var-adx_env": "shared", "from": "now-15m", **variables}
    browse_dashboard(chrome, output, uid, grafana + "/d/" + uid + "?" + urlencode(params), observe)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--browser", action="store_true", help="exercise real Grafana TemplateSrv in headless Chrome")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    owned = {}
    network = False
    checks = []
    result = {"checks": checks, "cleanup_errors": []}
    name = "adx-signal-contract-" + uuid.uuid4().hex[:10]

    def start(role: str, image: str, ports: list[int], config: dict | None,
              options: list[str] | None = None, command_args: list[str] | None = None) -> dict[int, str]:
        path = output / (role + ".yaml")
        if config is not None:
            path.write_text(yaml.safe_dump(config))
        command = ["docker", "run", "-d", "--name", name + "-" + role,
                   "--label", "akernel.task=signal-contract", "--cpus=1", "--memory=512m", "--network", name]
        for port in ports:
            command += ["-p", f"127.0.0.1::{port}"]
        command += options or []
        if config is not None:
            command += ["-v", str(path) + ":/config.yaml:ro"]
        command += [image] + (command_args if command_args is not None else ["-config.file=/config.yaml"])
        identity = subprocess.check_output(command, text=True).strip()
        owned[role] = identity
        metadata = json.loads(subprocess.check_output(["docker", "inspect", identity], text=True))[0]
        bindings = metadata["NetworkSettings"]["Ports"]
        return {port: "http://127.0.0.1:" + bindings[f"{port}/tcp"][0]["HostPort"] for port in ports}

    try:
        subprocess.run(["docker", "network", "create", name], check=True, stdout=subprocess.DEVNULL)
        network = True
        loki = yaml.safe_load((MONITOR / "files/loki/local-config.yaml").read_text())
        tempo = yaml.safe_load((MONITOR / "files/tempo/config.yaml").read_text())
        # The fixture tests search/ingestion; metric generation has its own Prometheus acceptance.
        tempo.pop("metrics_generator", None)
        tempo.pop("overrides", None)
        tempo["storage"]["trace"]["local"]["path"] = "/tmp/tempo/traces"
        tempo["storage"]["trace"]["wal"]["path"] = "/tmp/tempo/wal"
        lp = start("loki", "grafana/loki:3.4.2", [3100], loki)[3100]
        tp = start("tempo", "grafana/tempo:2.7.1", [3200, 4318], tempo)
        wait(lambda: request(lp + "/loki/api/v1/status/buildinfo"))
        wait(lambda: request(tp[3200] + "/api/search?" + urlencode({"q": "{}"})))
        now = time.time_ns()
        trace_ids = {}
        for index, cluster in enumerate(("cluster.a", "clusterxa"), 1):
            attrs = [{"key": key, "value": {"stringValue": value}} for key, value in (
                ("cluster", cluster), ("adx_env", "shared"), ("service.name", "adx-apiserver"),
                ("component_name", "adx-runtime"),
            )]
            request(lp + "/otlp/v1/logs", {"resourceLogs": [{"resource": {"attributes": attrs},
                "scopeLogs": [{"scope": {}, "logRecords": [{"timeUnixNano": str(now),
                    "body": {"stringValue": "cluster-scope-marker " + cluster},
                    "attributes": [{"key": "runtime_id", "value": {"stringValue": "same-runtime"}}]}]}]}]})
            trace_id = f"{index:032x}"
            trace_ids[cluster] = trace_id
            request(tp[4318] + "/v1/traces", {"resourceSpans": [{"resource": {"attributes": attrs},
                "scopeSpans": [{"scope": {}, "spans": [{"traceId": trace_id, "spanId": f"{index:016x}",
                    "name": "environment.create", "kind": 2,
                    "startTimeUnixNano": str(now), "endTimeUnixNano": str(now + 1000000),
                    "attributes": [{"key": "http.route", "value": {"stringValue": "/api/environment/v1/environments"}},
                                   {"key": "http.response.status_code", "value": {"intValue": "200"}}]}]}]}]})
        log_query = '{cluster=~"$cluster",adx_env=~"$adx_env",component_name="adx-runtime"}'
        trace_query = '{ resource.cluster = "${cluster:raw}" && resource.adx_env = "shared" }'
        all_value = ".+"
        for selected, expected in (("cluster.a", {"cluster.a"}), ("clusterxa", {"clusterxa"}),
                                   (all_value, set(trace_ids))):
            regex = selected if selected == all_value else re.escape(selected)
            # Match Grafana's quoted-label regex escaping for Loki.
            expr = (log_query.replace("$cluster", regex.replace("\\", "\\\\"))
                    .replace("$adx_env", "shared"))
            url = lp + "/loki/api/v1/query_range?" + urlencode({"query": expr, "start": str(now - 60000000000),
                                                               "end": str(now + 60000000000)})
            wait(lambda: {r["stream"]["cluster"] for r in request(url)["data"]["result"]} == expected)
            checks.append("LogQL scope " + selected)
            query = '{ resource.adx_env = "shared" }' if selected == all_value else trace_query.replace("${cluster:raw}", selected)
            url = tp[3200] + "/api/search?" + urlencode({"q": query, "limit": 20})
            expected_ids = {trace_ids[c] for c in expected}
            wait(lambda: {r["traceID"].zfill(32) for r in request(url).get("traces", [])} == expected_ids)
            checks.append("TraceQL scope " + selected)
        check_control_severity(output, start, lp, name, checks)
        if args.browser:
            chrome = shutil.which("google-chrome") or shutil.which("chromium")
            if not chrome:
                candidate = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
                chrome = str(candidate) if candidate.is_file() else None
            if not chrome:
                raise RuntimeError("headless Chrome required for Grafana interpolation regression")
            fixture = str(Path(__file__).with_name("grafana_variable_fixture.py").resolve()) + ":/fixture.py:ro"
            start("fixture", "python:3.12-slim", [], None, ["-v", fixture], ["python", "/fixture.py"])
            prom_config = {"global": {"scrape_interval": "1s"}, "scrape_configs": [
                {"job_name": "fixture", "honor_labels": True,
                 "static_configs": [{"targets": [name + "-fixture:8001"]}]}]}
            prom = start("prom", "prom/prometheus:v3.2.1", [9090], prom_config, [],
                         ["--config.file=/config.yaml"])[9090]
            query = urlencode({"query": "adx_coordinator_node_capacity_cpu_millis"})
            wait(lambda: len(request(prom + "/api/v1/query?" + query)["data"]["result"]) == 2)
            rendered = subprocess.check_output(["helm", "template", "monitor", str(MONITOR)], text=True)
            resources = {(r["kind"], r["metadata"]["name"]): r
                         for r in yaml.safe_load_all(rendered) if r}
            mounts = []
            for cm, folder, destination in (
                ("grafana-datasources", "datasources", "/etc/grafana/provisioning/datasources"),
                ("grafana-dashboards-provider", "providers", "/etc/grafana/provisioning/dashboards"),
                ("grafana-dashboards", "dashboards", "/var/lib/grafana/dashboards"),
            ):
                directory = output / folder
                directory.mkdir(exist_ok=True)
                for filename, content in resources["ConfigMap", cm]["data"].items():
                    if cm == "grafana-datasources":
                        sources = yaml.safe_load(content)
                        urls = {"tempo": "http://" + name + "-tempo:3200",
                                "loki": "http://" + name + "-loki:3100",
                                "prometheus": "http://" + name + "-prom:9090"}
                        for source in sources["datasources"]:
                            if source["uid"] in urls:
                                source["url"] = urls[source["uid"]]
                        content = yaml.safe_dump(sources)
                    (directory / filename).write_text(content)
                mounts += ["-v", str(directory) + ":" + destination + ":ro"]
            gf = start("grafana", "grafana/grafana:11.5.2", [3000], None,
                       mounts + ["-e", "GF_AUTH_ANONYMOUS_ENABLED=true", "-e", "GF_AUTH_ANONYMOUS_ORG_ROLE=Viewer",
                                 "-e", "GF_AUTH_BASIC_ENABLED=false", "-e", "GF_USERS_VIEWERS_CAN_EDIT=false",
                                 "-e", "GF_ANALYTICS_REPORTING_ENABLED=false"], [])[3000]
            wait(lambda: request(gf + "/api/health").get("database") == "ok")
            models = resources["ConfigMap", "grafana-dashboards"]["data"]
            expected = {json.loads(model)["uid"] for model in models.values()}
            wait(lambda: {row["uid"] for row in request(gf + "/api/search?type=dash-db")} == expected)
            checks.append("All dashboard UIDs provisioned")
            for uid, variables, text in [
                ("adx-schedule", {}, ["Total Running Cluster Instances", "137"]),
                ("sandbox-metrics", {"var-environment_id": "same-env"}, ["same-env", "node-west", "64 MiB"]),
                ("akernel-control-plane-pods", {}, ["Core Processes", "coordinator-west", "128 MiB"]),
                ("akernel-sandbox-job-resources", {"var-job_token": "demo"}, ["Sandboxes observed", "same-env"]),
            ]:
                check_dashboard(chrome, output, gf, uid, variables, text)
                checks.append("Grafana selects cluster.a in " + uid)
        result["status"] = "passed"
    except BaseException as error:
        result.update(status="failed", error=type(error).__name__ + ": " + str(error))
        raise
    finally:
        for role, identity in reversed(list(owned.items())):
            with (output / (role + ".log")).open("w") as stream:
                subprocess.run(["docker", "logs", identity], stdout=stream, stderr=subprocess.STDOUT, check=False)
            if subprocess.run(["docker", "rm", "-fv", identity], stdout=subprocess.DEVNULL, check=False).returncode:
                result["cleanup_errors"].append(role)
        if network and subprocess.run(["docker", "network", "rm", name], stdout=subprocess.DEVNULL, check=False).returncode:
            result["cleanup_errors"].append("network")
        (output / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    assert not result["cleanup_errors"], result
    print(f"PASS: {len(checks)} Grafana signal-scope cases")


if __name__ == "__main__":
    main()
