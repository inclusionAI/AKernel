#!/usr/bin/env python3
"""Check ADX log, trace and process navigation scope in isolated Grafana fixtures."""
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
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlencode, urlparse
from urllib.request import ProxyHandler, Request, build_opener

import yaml

from grafana_variable_fixture import (
    LARGE_CLUSTER_SELECTION, PROCESS_METRICS, PROCESS_SCOPES, REQUEST_LINE_LIMIT, SCRAPED_PROCESS_SCOPES,
    SPECIAL_SCALING_POOL, process_samples,
)

ROOT = Path(__file__).resolve().parents[3]
MONITOR = ROOT / "deploy/akernel/charts/monitor"
HTTP = build_opener(ProxyHandler({}))
PROCESS_DASHBOARD_UID = "adx-process-resources"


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
    """Run the shipped filelog/normalization pipeline before the exact panel."""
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
    dashboard = json.loads((MONITOR / "dashboards/adx-schedule.json").read_text())
    expr = next(p["targets"][0]["expr"] for p in dashboard["panels"]
                if p["title"] == "Control Warnings / Errors (last 5m)")
    all_value = next(v["allValue"] for v in dashboard["templating"]["list"] if v["name"] == "cluster")
    all_value = all_value.replace("${scaling_cluster_guard:percentencode}", "")
    def evaluate(selected, metric=True):
        regex = selected if selected == all_value else re.escape(selected)
        query = (expr.replace("$cluster", regex.replace("\\", "\\\\")).replace("$adx_env", "shared")
                 .replace("${scaling_cluster_fallback:percentencode}", ""))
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


def check_scaling_history(loki_url, checks):
    dashboard = json.loads((MONITOR / "dashboards/optional/adx-scaling-operations.json").read_text())
    table = next(panel for panel in dashboard["panels"] if panel["title"] == "Scaling operation triggers")
    expr = table["targets"][0]["expr"]
    now = time.time_ns()
    retired_pool = 'retired.pool+id'
    special_pool = SPECIAL_SCALING_POOL
    streams = {}
    def add(cluster, pool, operation, delivered, *, stage="", outcome="success",
            direction="up", timed_out=None, observed_seconds=0):
        component = "scaling-operation-results" if stage else "scaling-operations"
        phase = "InProgress" if stage == "in_progress" else "Completed"
        basis = {"in_progress": "deadline", "final": "final"}.get(stage, "settlement")
        if operation == "old":
            basis = "legacy_terminal"
        entry = {"msg": "Scaling journal operation", "pool": pool, "operation": operation,
                 "history_basis": basis, "phase": phase, "outcome": outcome,
                 "delivered_nodes": delivered, "direction": direction,
                 "started_at": datetime.fromtimestamp(now / 1e9 - 4000, timezone.utc).isoformat(),
                 "recorded_at": datetime.fromtimestamp(now / 1e9 + observed_seconds, timezone.utc).isoformat(),
                 "requested_nodes": 1 if direction == "down" else 8}
        if timed_out is not None:
            entry["timed_out"] = timed_out
        streams.setdefault((cluster, component, stage), []).append([str(now), json.dumps(entry)])

    for cluster, pool, operation, delivered in (
        ("", retired_pool, "old", None), ("", "current-pool", "zero", 0),
        ("", "current-pool", "positive", 2), ("", special_pool, "special", 3),
        ("", "$__all", "literal-all-pool", 7),
        ("east.eu", "current-pool", "east", 4), ("eastXeu", "current-pool", "other-cluster", 5),
        ("__select_cluster__", "current-pool", "reserved-cluster", 6),
    ):
        add(cluster, pool, operation, delivered)
    add("", "current-pool", "late-baremetal", 1, stage="final", direction="down", timed_out=True)
    add("", "current-pool", "late-baremetal", 0, stage="final", direction="down",
        timed_out=True, outcome="failed", observed_seconds=-10)
    add("", "current-pool", "late-baremetal", 0, stage="in_progress", direction="down",
        timed_out=True, outcome="in_progress", observed_seconds=-600)
    add("", "current-pool", "late-baremetal", 0, direction="down", outcome="timeout", observed_seconds=-600)
    add("", "current-pool", "waiting-for-drain", 0, stage="in_progress", direction="down",
        timed_out=True, outcome="in_progress", observed_seconds=-60)
    add("", "current-pool", "policy-cancel", 0, stage="final", direction="down",
        timed_out=False, outcome="policy_cancelled")
    add("", special_pool, "late-expansion", 8, stage="final", timed_out=True)
    add("", special_pool, "unknown-delivery", None, stage="final", timed_out=False, outcome="unknown")
    add("east.eu", "current-pool", "late-baremetal", 0, stage="final", direction="down",
        timed_out=False, outcome="failed")

    def labels_for(cluster, component, stage):
        labels = {"service_name": "scaling-journal", "component_name": component}
        if cluster:
            labels["cluster"] = cluster
        if stage:
            labels["journal_stage"] = stage
        return labels

    request(loki_url + "/loki/api/v1/push", {"streams": [
        {"stream": labels_for(cluster, component, stage), "values": values}
        for (cluster, component, stage), values in streams.items()
    ]})

    def history(cluster="", history_pool="", pools=()):
        pool_args = urlencode([("var-pool", pool) for pool in pools], quote_via=quote) if pools else "var-pool=$__all"
        query = (expr.replace("${cluster:percentencode}", quote(cluster, safe=""))
                 .replace("${pool:queryparam}", pool_args)
                 .replace("${history_pool:percentencode}", quote(history_pool, safe="")))
        params = urlencode({"query": query, "start": str(now - 1_000_000_000),
                            "end": str(now + 1_000_000_000), "limit": 200})
        streams = request(loki_url + "/loki/api/v1/query_range?" + params)["data"]["result"]
        return [json.loads(line) for stream in streams for _, line in stream["values"]]

    def delivery_by_operation(**filters):
        return {row["operation"]: row["delivered_nodes_value"] for row in history(**filters)
                if row["history_priority"] == 0 and row["operation"] != "late-baremetal"}

    wait(lambda: delivery_by_operation() == {"old": "Unknown", "zero": 0, "positive": 2, "special": 3,
                                              "literal-all-pool": 7})
    assert delivery_by_operation(history_pool=retired_pool) == {"old": "Unknown"}
    assert delivery_by_operation(history_pool="retiredXpool+id") == {}
    assert delivery_by_operation(pools=(special_pool,)) == {"special": 3}
    assert delivery_by_operation(pools=("$__all",)) == {"literal-all-pool": 7}
    selected_pools = (special_pool, "current-pool")
    assert delivery_by_operation(pools=selected_pools) == {"zero": 0, "positive": 2, "special": 3}
    assert delivery_by_operation(history_pool=special_pool, pools=selected_pools) == {"special": 3}
    assert delivery_by_operation(history_pool=retired_pool, pools=selected_pools) == {}
    assert delivery_by_operation(cluster="east.eu", pools=("current-pool",)) == {"east": 4}
    assert delivery_by_operation(cluster="eastXeu", pools=("current-pool",)) == {"other-cluster": 5}
    assert delivery_by_operation(cluster="__select_cluster__") == {}
    checks.append("Loki history isolates exact clusters and encoded pool selections, including retired pools and missing delivery")

    rows = [row for row in history(pools=("current-pool",)) if row["operation"] == "late-baremetal"]
    assert sorted((row["history_priority"], row["result"], row["delivered_nodes_value"]) for row in rows) == [
        (0, "timeout", 0), (1, "in_progress", 0), (2, "failed", 0), (2, "success", 1),
    ], rows
    by_result = {row["result"]: row for row in rows}
    assert by_result["success"]["timeout_value"] is True
    assert by_result["success"]["completed_at"] == by_result["success"]["recorded_at"]
    assert by_result["in_progress"]["completed_at"] is None
    assert by_result["timeout"]["result_source"] == "Legacy settlement"
    assert by_result["timeout"]["timeout_value"] is True
    assert by_result["timeout"]["completed_at"] is None
    scoped = history(cluster="east.eu", history_pool="current-pool")
    assert {(row["operation"], row["result"]) for row in scoped} == {
        ("east", "success"), ("late-baremetal", "failed"),
    }, scoped
    special = {row["operation"]: row for row in history(pools=selected_pools, history_pool=special_pool)}
    assert set(special) == {"special", "late-expansion", "unknown-delivery"}, special
    assert special["late-expansion"]["delivered_nodes_value"] == 8
    assert special["unknown-delivery"]["delivered_nodes_value"] == "Unknown"
    assert history(cluster="__select_cluster__") == []
    checks.append("Loki mixed-version history preserves late completion, deadline and legacy result basis under exact filters")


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


def browse_query(chrome, output, case, url, records):
    """Wait for an actual datasource response rather than virtual-time expiry."""
    before = len(records.read_text().splitlines()) if records.exists() else 0

    def received():
        lines = records.read_text().splitlines(keepends=True)[before:] if records.exists() else []
        rows = [json.loads(line) for line in lines if line.endswith("\n")]
        return [row for row in rows if "resource.cluster" in row["query"]]

    return browse_dashboard(chrome, output, case, url, lambda _profile: wait(received))


def browser_evaluate(ws, expression, *, user_gesture=False):
    ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {
        "expression": expression, "returnByValue": True, "userGesture": user_gesture}}))
    return json.loads(ws.recv(timeout=10))["result"]["result"].get("value")


def check_scaling_pool_dropdown(chrome, output, grafana):
    from websockets.sync.client import connect

    uid = "adx-scaling-operations"
    url = grafana + f"/d/{uid}"
    variable = ('document.querySelector(\'[data-testid$="submenu Label Node pool"]\')'
                '.parentElement.querySelector(\'input[role="combobox"]\')')
    visible_cells = ('Array.from(document.querySelectorAll(\'[role="gridcell"], [role="cell"]\'),'
                     'cell => cell.textContent.trim())')

    def click(ws, expression):
        x, y = browser_evaluate(ws, f"""(() => {{
            const element = {expression};
            element.scrollIntoView({{block: 'nearest'}});
            const bounds = element.getBoundingClientRect();
            return [bounds.x + bounds.width / 2, bounds.y + bounds.height / 2];
        }})()""")
        for event in ("mousePressed", "mouseReleased"):
            ws.send(json.dumps({"id": 1, "method": "Input.dispatchMouseEvent", "params": {
                "type": event, "x": x, "y": y, "button": "left", "clickCount": 1,
            }}))
            assert "result" in json.loads(ws.recv(timeout=10))

    def observe(profile):
        page = wait(lambda: next((p for p in browser_pages(profile) if f"/d/{uid}" in p["url"]), None))
        with connect(page["webSocketDebuggerUrl"], open_timeout=10) as ws:
            wait(lambda: browser_evaluate(ws, visible_cells + '.includes("zero")'))
            click(ws, variable)
            option = (f"Array.from(document.querySelectorAll('[id^=' + JSON.stringify("
                      f"{variable}.getAttribute('aria-controls').replace(/-listbox$/, '-option-')) + ']'))"
                      f".find(option => option.textContent.trim() === {json.dumps(SPECIAL_SCALING_POOL)})")
            wait(lambda: browser_evaluate(ws, f"Boolean({option})"))
            click(ws, option)
            for event in ("rawKeyDown", "keyUp"):
                ws.send(json.dumps({"id": 1, "method": "Input.dispatchKeyEvent", "params": {
                    "type": event, "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27,
                }}))
                assert "result" in json.loads(ws.recv(timeout=10))
            wait(lambda: browser_evaluate(ws, f"{variable}.getAttribute('aria-expanded') === 'false'"))
            cells = wait(lambda: current if ("special" in (current := browser_evaluate(ws, visible_cells))
                                              and "zero" not in current and "old" not in current) else None)
            assert "3" in cells, cells

    browse_dashboard(chrome, output, "scaling-pool-dropdown", url, observe)


def process_rows(records, before, query_path):
    lines = records.read_text().splitlines(keepends=True)[before:] if records.exists() else []
    rows = [json.loads(line) for line in lines if line.endswith("\n")]
    return {re.search(r"\b(process_\w+)\{", row["query"])[1]: row for row in rows if row["path"] == query_path}


def target_cluster_matchers(cluster, fallback=""):
    local = quote(fallback, safe="")
    return (f'cluster=~"(?:{cluster})|(?:^(?:{cluster})^\\\\Q{local}\\\\E)",'
            f'cluster=~"(?:.+)|(?:^{local}^)"')


def prepare_legacy_process_dashboard(dashboards):
    path = dashboards / (PROCESS_DASHBOARD_UID + ".json")
    candidate = path.read_text()
    legacy = json.loads(candidate)
    # Restore the previous page shape beside the same four unchanged trends.
    legacy["links"] = [link for link in legacy["links"] if link["title"] != "Processes by Pod"]
    legacy["links"].append({"title": "Process Resources", "type": "link", "url": "/d/" + PROCESS_DASHBOARD_UID,
                            "includeVars": True, "keepTime": True, "targetBlank": False})
    row = next(panel for panel in legacy["panels"] if panel["title"] == "Process Resources")
    legacy["panels"].remove(row)
    table, = row["panels"]
    table["gridPos"]["y"] = max(panel["gridPos"]["y"] + panel["gridPos"]["h"] for panel in legacy["panels"])
    legacy["panels"].append(table)
    path.write_text(json.dumps(legacy))
    return path, candidate


def process_bookmark(history_file):
    # Align the saved absolute interval to the dashboard's one-minute step.
    # Keep the historical data outside the 45-second instant-query freshness
    # window and seed one minute before the first CPU rate evaluation.
    end = int(time.time()) // 60 * 60 - 120
    start = end - 240
    with history_file.open("w") as stream:
        for when in range(start - 60, end + 1, 15):
            for index, (cluster, env) in enumerate((("cluster.a", "shared"), ("clusterxa", "shared"),
                                                    ("cluster.a", "unselected"))):
                stream.writelines(process_samples(cluster, env, 100 + index, (when - start + 60) / 2, f" {when}"))
        stream.write("# EOF\n")
    return {"from": str(start * 1000), "to": str(end * 1000), "orgId": "1", "var-cluster": "cluster.a",
            "var-adx_env": "shared", "var-namespace": "akernel", "var-node": "node", "var-component": "worker",
            "var-pod": "pod"}


def check_process_history(chrome, output, grafana, records, bookmark, after_upgrade):
    from websockets.sync.client import connect

    dashboard_url = grafana + "/d/" + PROCESS_DASHBOARD_UID + "/process-resources?" + urlencode(bookmark)
    before = len(records.read_text().splitlines()) if records.exists() else 0
    metrics = set(PROCESS_METRICS[:4])

    def observe(profile):
        page = wait(lambda: next((p for p in browser_pages(profile) if PROCESS_DASHBOARD_UID in p["url"]), None))
        with connect(page["webSocketDebuggerUrl"], open_timeout=10) as ws:
            selector = json.dumps('a[href*="viewPanel=panel-20"]' if after_upgrade else
                                  'a[href*="/d/adx-process-resources"]')
            wait(lambda: browser_evaluate(ws, f"Boolean(document.querySelector({selector}))"))
            assert browser_evaluate(ws, "window.grafanaBootData.user.orgRole") == "Viewer"
            values = parse_qs(urlparse(browser_evaluate(ws, "window.location.href")).query)
            assert all(values.get(key) == [value] for key, value in bookmark.items() if key not in {"from", "to"}), values
            for key in ("from", "to"):
                value, = values[key]
                timestamp = int(value) if value.isdecimal() else round(datetime.fromisoformat(value).timestamp() * 1000)
                assert timestamp == int(bookmark[key]), (key, value, bookmark[key])
        return wait(lambda: rows if set(rows := process_rows(records, before, "/api/v1/query_range")) == metrics else None)

    title = "after" if after_upgrade else "before"
    rows = browse_dashboard(chrome, output, "process-bookmark-" + title, dashboard_url, observe)
    for row in rows.values():
        assert row["status"] == 200 and any(len(series["values"]) > 1 for series in row["series"]), row
        assert (float(row["range"]["start"]), float(row["range"]["end"])) == (
            int(bookmark["from"]) / 1000, int(bookmark["to"]) / 1000), row
        assert target_cluster_matchers(r"cluster\\.a") in row["query"], row["query"]
        for label, value in (("adx_env", "shared"), ("k8s_namespace_name", "akernel"),
                             ("k8s_node_name", "node"), ("component_name", "worker"), ("k8s_pod_name", "pod")):
            assert f'{label}=~"{value}"' in row["query"], row["query"]
    return rows


def check_process_panel(chrome, output, grafana, records, case, uid, scope, start="now-37m"):
    from websockets.sync.client import connect

    limits = {"from": start, "to": "now"}
    dashboard_url = grafana + f"/d/{uid}?" + urlencode({**limits, **scope}, doseq=True)
    selector = json.dumps(f'a[href*="/d/{PROCESS_DASHBOARD_UID}"][href*="viewPanel=panel-20"]')
    before = len(records.read_text().splitlines()) if records.exists() else 0

    def result_rows():
        return process_rows(records, before, "/api/v1/query")

    def observe(profile):
        page = wait(lambda: next((p for p in browser_pages(profile) if f"/d/{uid}" in p["url"]), None))
        with connect(page["webSocketDebuggerUrl"], open_timeout=10) as ws:
            def process_link():
                href = browser_evaluate(ws, f"document.querySelector({selector})?.href")
                if href:
                    values = parse_qs(urlparse(href).query)
                    if all(sorted(values.get(key, [])) == sorted(expected) for key, expected in scope.items()):
                        return values
                return None

            values = wait(process_link)
            assert all(values[key] == [value] for key, value in limits.items()), values
            for key in {"var-cluster", "var-adx_env"} - scope.keys():
                assert values[key] == ["$__all"], values
            assert browser_evaluate(ws, "window.grafanaBootData.user.orgRole") == "Viewer"
            assert browser_evaluate(ws, f"document.querySelector({selector}).target") == "_blank"
            assert not result_rows(), "collapsed process table queried before navigation"
            browser_evaluate(ws, f"document.querySelector({selector}).click()", user_gesture=True)
        wait(lambda: any(p["id"] != page["id"] and f"/d/{PROCESS_DASHBOARD_UID}" in p["url"]
                         and "viewPanel=panel-20" in p["url"] for p in browser_pages(profile)))
        return wait(lambda: rows if set(rows := result_rows()) == set(PROCESS_METRICS) else None)

    rows = browse_dashboard(chrome, output, "process-" + case, dashboard_url, observe)
    expected = {(cluster, env) for cluster, env in PROCESS_SCOPES
                if ("var-cluster" not in scope or cluster in scope["var-cluster"])
                and ("var-adx_env" not in scope or env in scope["var-adx_env"])}
    expected_pods = {(cluster, env, "pod") for cluster, env in expected}
    if ("cluster.a", "shared") in expected and "var-pod" not in scope:
        expected_pods.add(("cluster.a", "shared", "other-pod"))
    labels = {"cluster", "adx_env", "k8s_namespace_name", "k8s_node_name", "k8s_pod_name", "component_name", "process_pid"}
    for row in rows.values():
        expr = row["query"]
        assert row["status"] == 200 and row["path"] == "/api/v1/query", row
        actual_pods = {(cluster, env, pod) for (cluster, env), pod in zip(row["scopes"], row["pods"], strict=True)}
        assert len(row["scopes"]) == len(expected_pods) and actual_pods == expected_pods, row
        assert set(re.split(r",\s*", re.search(r"sum by\s*\(([^)]*)\)", expr)[1])) == labels, expr
        assert set(re.split(r",\s*", re.search(r"and on\s*\(([^)]*)\)", expr)[1])) == labels, expr
        assert "timestamp(process_open_file_descriptors{" in expr and "< 45" in expr, expr
        for variable, label in (("var-namespace", "k8s_namespace_name"), ("var-node", "k8s_node_name"),
                                ("var-component", "component_name"), ("var-pod", "k8s_pod_name")):
            if variable in scope:
                value, = scope[variable]
                assert f'{label}=~"{value}"' in expr, expr
        if "var-filters" in scope:
            assert 'process_pid="42"' in expr, expr
    cpu = rows[PROCESS_METRICS[0]]["query"]
    window = re.search(r"process_cpu_time_seconds_total\{[^}]*\}\[([0-9hms]+)\]", cpu)
    assert window, cpu
    return sum(int(value) * {"h": 3600, "m": 60, "s": 1}[unit]
               for value, unit in re.findall(r"(\d+)([hms])", window[1]))


def check_legacy_process_panel_share(chrome, output, grafana, records):
    before = len(records.read_text().splitlines())
    scope = {"viewPanel": "panel-20", "from": "now-5m", "to": "now", "var-cluster": "cluster.a",
             "var-adx_env": "shared", "var-pod": "pod"}
    url = grafana + f"/d/{PROCESS_DASHBOARD_UID}/process-resources?" + urlencode(scope)

    def observe(_profile):
        return wait(lambda: rows if set(rows := process_rows(records, before, "/api/v1/query"))
                    == set(PROCESS_METRICS) else None)

    rows = browse_dashboard(chrome, output, "process-legacy-panel-share", url, observe)
    for row in rows.values():
        assert row["status"] == 200 and row["scopes"] == [["cluster.a", "shared"]] and row["pods"] == ["pod"], row


def check_scaling_navigation(chrome, output, grafana, process_records, local_cluster="akernel"):
    from websockets.sync.client import connect

    schedule_records = process_records.with_name("schedule-requests.jsonl")
    source_uid = "adx-scaling-operations"
    limits = {"from": "now-7m", "to": "now"}

    def explore_query(ws):
        href = wait(lambda: browser_evaluate(ws, 'document.querySelector(\'a[href*="/explore"][href*="panes="]\')?.href'))
        panes = json.loads(parse_qs(urlparse(href).query)["panes"][0])
        return panes["a"]["queries"][0]["query"]

    blank_scope = {(local_cluster or None, "shared")}
    blank = None if local_cluster else ""
    cases = (
        ("selected", "clusterxa", "cluster.a", r"cluster\\.a", {("cluster.a", "shared")}, [1]),
        ("blank", blank, blank, "", blank_scope, [1] if local_cluster else [7]),
        ("shared-unset", "__select_cluster__", "__select_cluster__", "__select_cluster__", set(), []),
        ("unknown", "cluster.missing", "cluster.missing", r"cluster\\.missing", set(), []),
        ("typed-all", "cluster.a", "$__all", "..*$1", set(), []),
    )
    for case, initial, selected, matcher, expected_scopes, expected_schedule in cases:
        source_scope = {} if initial is None else {"var-cluster": initial}
        dashboard_url = grafana + f"/d/{source_uid}?" + urlencode({**limits, **source_scope})
        scope = {"var-cluster": [selected or ""], "var-scaling_cluster_guard": ["1"],
                 "var-scaling_cluster_fallback": [local_cluster]}
        expected = {**{key: [value] for key, value in limits.items()}, **scope}
        before_process = len(process_records.read_text().splitlines()) if process_records.exists() else 0
        before_schedule = len(schedule_records.read_text().splitlines()) if schedule_records.exists() else 0

        def observe(profile):
            def tab(uid):
                return next((p for p in browser_pages(profile) if f"/d/{uid}" in p["url"]), None)

            def open_link(ws, uid):
                selector = json.dumps(f'a[href*="/d/{uid}"]')
                href = wait(lambda: browser_evaluate(ws, f"document.querySelector({selector})?.href"))
                values = parse_qs(urlparse(href).query, keep_blank_values=True)
                assert all(values.get(key) == value for key, value in expected.items()), (case, uid, values)
                assert not ({"var-pool", "var-history_pool", "var-adx_env"} & values.keys()), values
                if uid == PROCESS_DASHBOARD_UID:
                    assert values.get("viewPanel") == ["panel-20"], values
                    assert browser_evaluate(ws, f"document.querySelector({selector}).target") == "_blank"
                browser_evaluate(ws, f"document.querySelector({selector}).click()", user_gesture=True)

            source = wait(lambda: tab(source_uid))
            with connect(source["webSocketDebuggerUrl"], open_timeout=10) as ws:
                wait(lambda: browser_evaluate(ws, "window.grafanaBootData?.user?.orgRole") == "Viewer")
                if initial != selected:
                    wait(lambda: browser_evaluate(ws, """(() => {
                        const label = document.querySelector('[data-testid$="submenu Label Cluster"]');
                        const input = label?.parentElement.querySelector('input');
                        if (!input) { return false; }
                        input.focus(); input.select(); return true;
                    })()"""))
                    for method, params in (
                        ("Input.insertText", {"text": selected}),
                        ("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter",
                                                   "windowsVirtualKeyCode": 13}),
                    ):
                        ws.send(json.dumps({"id": 1, "method": method, "params": params}))
                        assert "result" in json.loads(ws.recv(timeout=10))
                    wait(lambda: browser_evaluate(ws, "new URL(location.href).searchParams.get('var-cluster')") == selected)
                open_link(ws, PROCESS_DASHBOARD_UID)
                process = wait(lambda: tab(PROCESS_DASHBOARD_UID))
                assert process["id"] != source["id"], process
                rows = wait(lambda: result if set(result := process_rows(process_records, before_process, "/api/v1/query"))
                            == set(PROCESS_METRICS) else None)
                assert {tuple(pair) for pair in rows["process_open_file_descriptors"]["scopes"]} == expected_scopes, (case, rows)
                values = parse_qs(urlparse(tab(PROCESS_DASHBOARD_UID)["url"]).query, keep_blank_values=True)
                assert all(values.get(key) == value for key, value in scope.items()), values
                with connect(process["webSocketDebuggerUrl"], open_timeout=10) as popup:
                    assert browser_evaluate(popup, "window.grafanaBootData.user.orgRole") == "Viewer"
                    browser_evaluate(popup, "setTimeout(() => window.close(), 50)")
                wait(lambda: tab(PROCESS_DASHBOARD_UID) is None)
                for line in process_records.read_text().splitlines()[before_process:]:
                    row = json.loads(line)
                    assert row["status"] == 200 and target_cluster_matchers(matcher, local_cluster) in row["query"], (case, row)
                    assert {tuple(pair) for pair in row["scopes"]} <= expected_scopes, (case, row)
                open_link(ws, "adx-schedule")
            schedule = wait(lambda: tab("adx-schedule"))
            with connect(schedule["webSocketDebuggerUrl"], open_timeout=10) as current:
                wait(lambda: browser_evaluate(current, "window.grafanaBootData?.user?.orgRole") == "Viewer")
                if case == "typed-all":
                    query = explore_query(current)
                    assert '"var-cluster=$__all" != "var-cluster=$__all"' in query, query
                    assert '"var-cluster=$__all" = "var-cluster=$__all" && "1" = ""' in query, query
                elif case == "selected":
                    query = explore_query(current)
                    assert 'resource.cluster = "cluster.a"' in query, query
                elif case == "blank" and local_cluster:
                    query = explore_query(current)
                    assert f'"" = "" && "{local_cluster}" != "" && resource.cluster = "{local_cluster}"' in query, query
            values = parse_qs(urlparse(tab("adx-schedule")["url"]).query, keep_blank_values=True)
            assert all(values.get(key) == value for key, value in scope.items()), values
            lines = wait(lambda: schedule_records.read_text().splitlines()[before_schedule:])
            for line in lines:
                row = json.loads(line)
                assert row["status"] == 200 and target_cluster_matchers(matcher, local_cluster) in row["query"], (case, row)
                assert [float(value) for value in row["values"]] == expected_schedule, (case, row)

        browse_dashboard(chrome, output, "scaling-navigation-" + case, dashboard_url, observe)

    before = len(schedule_records.read_text().splitlines())

    def unscoped_all(profile):
        schedule = wait(lambda: next((p for p in browser_pages(profile) if "/d/adx-schedule" in p["url"]), None))
        with connect(schedule["webSocketDebuggerUrl"], open_timeout=10) as ws:
            query = explore_query(ws)
            assert browser_evaluate(ws, "window.grafanaBootData.user.orgRole") == "Viewer"
            assert '"var-cluster=$__all" = "var-cluster=$__all" && "" = ""' in query, query
        lines = wait(lambda: schedule_records.read_text().splitlines()[before:])
        for line in lines:
            row = json.loads(line)
            assert row["status"] == 200 and target_cluster_matchers("..*$") in row["query"], row
            assert [float(value) for value in row["values"]] == [len(PROCESS_SCOPES)], row

    browse_dashboard(chrome, output, "scaling-navigation-unscoped-all",
                     grafana + "/d/adx-schedule?" + urlencode(limits), unscoped_all)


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
        dashboard = json.loads((MONITOR / "dashboards/adx-environment-logs.json").read_text())
        log_query = next(t["expr"] for p in dashboard["panels"] for t in p.get("targets", []) if "expr" in t)
        trace_query = next(t["query"] for p in dashboard["panels"] for t in p.get("targets", [])
                           if t.get("queryType") == "traceql")
        all_value = next(v["allValue"] for v in dashboard["templating"]["list"] if v["name"] == "cluster")
        for selected, expected in (("cluster.a", {"cluster.a"}), ("clusterxa", {"clusterxa"}),
                                   (all_value, set(trace_ids))):
            regex = selected if selected == all_value else re.escape(selected)
            # Match Grafana's quoted-label regex escaping for Loki.
            expr = (log_query.replace("$cluster", regex.replace("\\", "\\\\"))
                    .replace("$adx_env", "shared").replace("${runtime_id:raw}", "same-runtime")
                    .replace("${log_search:percentencode}", ""))
            url = lp + "/loki/api/v1/query_range?" + urlencode({"query": expr, "start": str(now - 60000000000),
                                                               "end": str(now + 60000000000)})
            wait(lambda: {r["stream"]["cluster"] for r in request(url)["data"]["result"]} == expected)
            checks.append("LogQL scope " + selected)
            query = trace_query.replace("${cluster:raw}", selected).replace("$adx_env", "shared")
            url = tp[3200] + "/api/search?" + urlencode({"q": query, "limit": 20})
            expected_ids = {trace_ids[c] for c in expected}
            wait(lambda: {r["traceID"].zfill(32) for r in request(url).get("traces", [])} == expected_ids)
            checks.append("TraceQL scope " + selected)
            for filename in ("adx-environment-logs.json", "adx-schedule.json"):
                d = json.loads((MONITOR / "dashboards" / filename).read_text())
                template = next(link["url"] for link in d["links"] if "/explore?" in link.get("url", ""))
                exploring_all = selected == all_value
                cluster_value = all_value if exploring_all else quote(selected, safe="")
                cluster_param = "var-cluster=" + ("$__all" if exploring_all else cluster_value)
                if filename == "adx-schedule.json" and exploring_all:
                    schedule_all = next(v["allValue"] for v in d["templating"]["list"] if v["name"] == "cluster")
                    cluster_value = quote(schedule_all, safe="")
                scopes = [(selected, cluster_value, cluster_param, "", "", expected_ids)]
                if filename == "adx-schedule.json" and exploring_all:
                    scopes.append(("guarded All", cluster_value, cluster_param, "1", "cluster.a", set()))
                if filename == "adx-schedule.json" and selected == "cluster.a":
                    scopes.extend([
                        ("labeled selection", cluster_value, cluster_param, "1", "clusterxa", expected_ids),
                        ("local fallback", "", "var-cluster=", "1", "cluster.a", expected_ids),
                    ])
                for case, value, param, guard, fallback, expected_scope in scopes:
                    link = (template.replace("${cluster:percentencode}", value)
                            .replace("${cluster:queryparam}", param)
                            .replace("${scaling_cluster_guard:percentencode}", guard)
                            .replace("${scaling_cluster_fallback:percentencode}", fallback)
                            .replace("${adx_env:percentencode}", all_value if exploring_all else "shared"))
                    panes = json.loads(parse_qs(urlparse(link).query)["panes"][0])
                    query = next(iter(panes.values()))["queries"][0]["query"]
                    url = tp[3200] + "/api/search?" + urlencode({"q": query, "limit": 20})
                    wait(lambda: {r["traceID"].zfill(32) for r in request(url).get("traces", [])} == expected_scope)
                    checks.append(filename + " Explore scope " + case)
        check_control_severity(output, start, lp, name, checks)
        check_scaling_history(lp, checks)
        if args.browser:
            chrome = shutil.which("google-chrome") or shutil.which("chromium")
            if not chrome:
                candidate = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
                chrome = str(candidate) if candidate.is_file() else None
            if not chrome:
                raise RuntimeError("headless Chrome required for Grafana interpolation regression")
            state = output / "state"
            state.mkdir(exist_ok=True)
            fixture = str(Path(__file__).with_name("grafana_variable_fixture.py").resolve()) + ":/fixture.py:ro"
            start("fixture", "python:3.12-slim", [], None,
                          ["-e", "TEMPO_URL=http://" + name + "-tempo:3200",
                           "-e", "PROMETHEUS_URL=http://" + name + "-prom:9090", "-v", fixture,
                           "-v", str(state) + ":/state"], ["python", "-u", "/fixture.py"])
            prom_config = {"global": {"scrape_interval": "1s"}, "scrape_configs": [
                {"job_name": "fixture", "static_configs": [{"targets": [name + "-fixture:8001"]}]}]}
            history_file = output / "process-history.prom"
            bookmark = process_bookmark(history_file)
            prom = start("prom", "prom/prometheus:v3.2.1", [9090], prom_config,
                         ["--entrypoint", "/bin/sh", "-v", str(history_file) + ":/process-history.prom:ro"],
                         ["-c", "/bin/promtool tsdb create-blocks-from openmetrics -q /process-history.prom /prometheus"
                          " && exec /bin/prometheus --config.file=/config.yaml --storage.tsdb.path=/prometheus"])[9090]
            scrape_query = urlencode({"query": 'adx_coordinator_node_capacity_cpu_millis{job="fixture"}'})

            def process_fixture_ready():
                rows = request(prom + "/api/v1/query?" + scrape_query)["data"]["result"]
                scopes = {(row["metric"].get("cluster", ""), row["metric"]["adx_env"]) for row in rows}
                return scopes == set(SCRAPED_PROCESS_SCOPES)

            wait(process_fixture_ready)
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
                        urls = {"tempo": "http://" + name + "-fixture:8001/tempo",
                                "loki": "http://" + name + "-loki:3100",
                                "prometheus": "http://" + name + "-fixture:8001/prometheus"}
                        for source in sources["datasources"]:
                            if source["uid"] in urls:
                                source["url"] = urls[source["uid"]]
                        content = yaml.safe_dump(sources)
                    (directory / filename).write_text(content)
                mounts += ["-v", str(directory) + ":" + destination + ":ro"]
            process_file, candidate = prepare_legacy_process_dashboard(output / "dashboards")
            gf = start("grafana", "grafana/grafana:11.5.2", [3000], None,
                       mounts + ["-e", "GF_AUTH_ANONYMOUS_ENABLED=true", "-e", "GF_AUTH_ANONYMOUS_ORG_ROLE=Viewer",
                                 "-e", "GF_AUTH_BASIC_ENABLED=false", "-e", "GF_USERS_VIEWERS_CAN_EDIT=false",
                                 "-e", "GF_ANALYTICS_REPORTING_ENABLED=false"], [])[3000]
            wait(lambda: request(gf + "/api/health").get("database") == "ok")
            wait(lambda: request(gf + "/api/dashboards/uid/adx-environment-logs"))
            check_scaling_pool_dropdown(chrome, output, gf)
            checks.append("real Grafana Node pool selection handles backticks, quotes and delimiters")
            records = state / "requests.jsonl"
            for selected, expected in ((None, set(trace_ids.values())), ("cluster.a", {trace_ids["cluster.a"]})):
                case = "all" if selected is None else "specific"
                url = gf + "/d/adx-environment-logs?" + urlencode(
                    {"from": "now-15m", "to": "now", **(
                        {"var-cluster": selected} if selected is not None else {})})
                queries = browse_query(chrome, output, case, url, records)
                assert queries, "Grafana did not issue its interpolated TraceQL query"
                assert all(row["status"] == 200 and set(row["ids"]) == expected for row in queries), queries
                checks.append("real Grafana custom-All interpolation" if selected is None
                              else "real Grafana literal cluster interpolation")
            try:
                with HTTP.open(gf + "/explore", timeout=10) as reply:
                    assert urlparse(reply.url).path != "/explore", "Viewer unexpectedly has Explore access"
            except HTTPError as error:
                assert error.code == 403, error
            checks.append("real Grafana Viewer lacks Explore access")

            # Keep the bookmarked origin stable if Docker allocates a new
            # host port for Grafana when its container restarts.
            proxy = start("grafana-proxy", "python:3.12-slim", [8001], None,
                          ["-e", "GRAFANA_PROXY_HOST=" + name + "-grafana:3000", "-v", fixture],
                          ["python", "-u", "/fixture.py"])[8001]
            wait(lambda: request(proxy + "/api/health").get("database") == "ok")
            process_records = state / "process-requests.jsonl"
            process_api = proxy + "/api/dashboards/uid/" + PROCESS_DASHBOARD_UID
            previous = wait(lambda: request(process_api))["dashboard"]
            old_history = check_process_history(chrome, output, proxy, process_records, bookmark, after_upgrade=False)
            process_file.write_text(candidate)
            subprocess.run(["docker", "restart", owned["grafana"]], check=True, stdout=subprocess.DEVNULL)
            wait(lambda: request(proxy + "/api/health").get("database") == "ok")

            def upgraded_dashboard():
                dashboard = request(process_api)["dashboard"]
                return dashboard if any(link["title"] == "Processes by Pod" for link in dashboard["links"]) else None

            upgraded = wait(upgraded_dashboard)
            assert upgraded["id"] == previous["id"], (previous["id"], upgraded["id"])
            new_history = check_process_history(chrome, output, proxy, process_records, bookmark, after_upgrade=True)
            assert new_history == old_history, (old_history, new_history)
            checks.append("real Grafana Viewer bookmark preserves ID, scope, time and four history queries across upgrade")
            check_legacy_process_panel_share(chrome, output, proxy, process_records)
            checks.append("real Grafana Viewer legacy panel share still focuses panel 20")
            check_scaling_navigation(chrome, output, proxy, process_records)
            checks.append("real Grafana Viewer scaling links preserve exact, unlabeled and unselected cluster scopes")

            check_process_panel(chrome, output, proxy, process_records, "history-filters", PROCESS_DASHBOARD_UID,
                                {"var-cluster": ["cluster.a"], "var-adx_env": ["shared"],
                                 "var-namespace": ["akernel"], "var-node": ["node"], "var-component": ["worker"],
                                 "var-pod": ["pod"], "var-filters": ["process_pid|=|42"]})
            checks.append("real Grafana Viewer history retains process filters in the focused panel and queries")

            literal = {"var-cluster": [".+"], "var-adx_env": [".+"]}
            short = check_process_panel(chrome, output, proxy, process_records, "short-literal", "adx-schedule", literal,
                                        start="now-5m")
            long = check_process_panel(chrome, output, proxy, process_records, "long-literal", "adx-schedule", literal,
                                       start="now-6h")
            assert long > short >= 60, (short, long)
            checks.append(f"real Grafana Viewer literal cluster/environment and CPU rate windows {short}s/{long}s")
            check_process_panel(chrome, output, proxy, process_records, "multi", "adx-environments",
                                {"var-cluster": [".+", "cluster.a"], "var-adx_env": [".+", "shared"]})
            check_process_panel(chrome, output, proxy, process_records, "all", "adx-environments", {})
            checks.append("real Grafana Viewer multi-value literal cluster/environment and All scopes")

            try:
                request(proxy + "/api/health?oversized=" + "x" * REQUEST_LINE_LIMIT)
            except HTTPError as error:
                assert error.code == 414, error
            else:
                raise AssertionError("request-line limit fixture did not reject an oversized URL")
            check_process_panel(chrome, output, proxy, process_records, "large", "adx-environments",
                                {"var-cluster": LARGE_CLUSTER_SELECTION, "var-adx_env": ["shared"]})
            checks.append("real Grafana Viewer 20 selected clusters through an 8 KiB request-line limit")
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
