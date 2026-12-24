#!/usr/bin/env python3
"""Evaluate provisioned ADX queries with colliding identities in two clusters.

Requires helm, PyYAML and promtool (or --docker). Writes the exact rule/input
fixtures to --output so failures can be replayed independently of this runner.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
MONITOR = ROOT / "deploy/akernel/charts/monitor"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--docker", action="store_true")
    parser.add_argument("--producer-samples", type=Path,
                        help="startup/first-event expositions emitted by ADX producer tests")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    rendered = subprocess.check_output(
        ["helm", "template", "monitor", str(MONITOR)], text=True
    )
    resources = {(r["kind"], r["metadata"]["name"]): r
                 for r in yaml.safe_load_all(rendered) if r}
    data = resources["ConfigMap", "grafana-dashboards"]["data"]
    dashboards = {model["uid"]: model for model in map(json.loads, data.values())}
    rules = resources["ConfigMap", "prometheus-config"]["data"]["adx-rules.yaml"]
    (output / "adx-rules.yaml").write_text(rules)

    def panel(uid: str, title: str) -> str:
        dashboard = dashboards[uid]
        return next(p["targets"][0]["expr"] for row in dashboard["panels"]
                    for p in row.get("panels", [row]) if p["title"] == title)

    def scope(expr: str, cluster: str = "a", sandbox: str = "same-env") -> str:
        return (expr.replace("$cluster", cluster).replace("$adx_env", "shared")
                .replace("${environment_id:doublequote}", json.dumps(sandbox))
                .replace("$__range", "2m").replace("$__rate_interval", "2m"))

    # Parse every shipped PromQL expression, including collapsed diagnostics.
    # Empty input allows us to validate syntax without inventing sample values.
    macros = {
        "${environment_namespace:regex}": "default", "${job_token:regex}": "demo",
        "${job_token:doublequote}": '"demo"', "${sandbox_env_id:doublequote}": '""',
        "${sandbox_env_id:percentencode}": "",
    }
    parse_checks = []
    for dashboard in dashboards.values():
        for section in dashboard["panels"]:
            for model in section.get("panels", [section]):
                for target in model.get("targets", []):
                    if target.get("datasource", model["datasource"])["uid"] != "prometheus":
                        continue
                    expr = scope(target["expr"])
                    for macro, value in macros.items():
                        expr = expr.replace(macro, value)
                    expr = re.sub(r"\$(?:component|pod|pvc_namespace|akernel_env|host_name|namespace|seed_pod|scheduler_pod)\b", ".+", expr)
                    assert "$__" not in expr and "${" not in expr, expr
                    parse_checks.append({"expr": "(" + expr + ") and on() (vector(0) > 0)",
                                         "eval_time": "2m", "exp_samples": []})

    series = []
    for cluster, memory, step, state, admitted in (
        ("a", 128, 15, "Running", 1), ("b", 256, 30, "Paused", 0)
    ):
        labels = f'cluster="{cluster}",adx_env="shared"'
        identity = labels + ',environment_id="same-env",instance="node:19091",runtime_id="same-runtime"'
        node = labels + ',node_id="same-node"'
        for metric, suffix, values in (
            ("adx_environment_memory_usage_bytes", identity, f"{memory}+0x8"),
            ("adx_environment_cpu_usage_seconds_total", identity, f"0+{step}x8"),
            ("adx_environment_stats_age_seconds", identity, f"{0 if admitted else 60}+0x8"),
            ("adx_environment_info", node + f',environment_id="same-env",state="{state}"', "1+0x8"),
            ("adx_environment_create_requests_total", labels, f"0+{step}x8"),
            ("adx_environment_created_total", labels, f"0+{step}x8"),
            ("adx_coordinator_node_schedulable", node, f"{admitted}+0x8"),
            ("adx_coordinator_node_reachable", node, "1+0x8"),
            ("adx_coordinator_node_capacity_cpu_millis", node, "1000+0x8"),
            ("adx_coordinator_environments", node + ',state="Running"', f"{admitted * 3}+0x8"),
            ("adx_observability_started_timestamp_seconds", labels, "1793059200+0x8"),
        ):
            series.append({"series": metric + "{" + suffix + "}", "values": values})

    # A detail selection must stay scoped even when hundreds of other live
    # environments occupy the same cluster, node and resource endpoint.
    for index in range(500):
        labels = f'cluster="a",adx_env="shared",environment_id="unselected-{index}",instance="node:19091",runtime_id="runtime-{index}"'
        for metric, values in (("adx_environment_memory_usage_bytes", "64+0x8"),
                               ("adx_environment_cpu_usage_seconds_total", "0+15x8"),
                               ("adx_environment_stats_age_seconds", "0+0x8")):
            series.append({"series": metric + "{" + labels + "}", "values": values})
        series.append({"series": f'adx_environment_info{{cluster="a",adx_env="shared",node_id="same-node",environment_id="unselected-{index}",state="Running"}}', "values": "1+0x8"})

    # Overview histories stay aggregated when a deployment grows to 1,000 nodes.
    for index in range(1000):
        series.append({"series": f'data_plane_relay_active_streams{{cluster="a",adx_env="shared",k8s_node_name="node-{index}"}}', "values": "3+0x8"})
    series.append({"series": 'data_plane_relay_active_streams{cluster="b",adx_env="shared",k8s_node_name="node-0"}', "values": "7+0x8"})

    checks = []

    def check(expr: str, samples: list[dict]) -> None:
        checks.append({"expr": expr, "eval_time": "2m", "exp_samples": samples})

    # Memory diagnostics must keep colliding Pod names separate and must not
    # turn unsupported/absent allocator values into zero.
    for cluster, value in (("a", 128), ("b", 256)):
        identity = (f'cluster="{cluster}",adx_env="shared",k8s_namespace_name="ns",'
                    'k8s_node_name="node",k8s_pod_name="coordinator",component_name="adx-coordinator"')
        series.append({"series": 'adx_coordinator_memory_allocator_process_rss_bytes{' + identity + '}',
                       "values": f"{value}+0x8"})
        expression = scope(panel("akernel-control-plane-pods", "Coordinator Memory"), cluster)
        check(expression, [{"labels": "{}", "value": value}])
    check(scope(panel("akernel-control-plane-pods", "Coordinator Reclamation")), [])

    for title, value in (("Sandbox CPU Usage", 0.9999999999999999), ("Sandbox Memory Usage", 128)):
        expr = panel("sandbox-metrics", title)
        labels = ('{cluster="a",adx_env="shared",environment_id="same-env",'
                  'instance="node:19091",runtime_id="same-runtime"}')
        name = "adx_environment_memory_usage_bytes" if value == 128 else ""
        check(scope(expr), [{"labels": name + labels, "value": value}])
        check(scope(expr, "b"), [])
        check(scope(expr, sandbox=""), [])
        check(scope(expr, sandbox=".*"), [])

    for cluster, count in (("a", 3000), ("b", 7)):
        check(scope(panel("adx-data-plane", "Relay Active Streams"), cluster),
              [{"labels": "{}", "value": count}])

    for record in ("adx:environment_created_qps:rate1m",):
        check(record + '{adx_env="shared"}', [
            {"labels": record + '{cluster="a",adx_env="shared"}', "value": 0.9999999999999999},
            {"labels": record + '{cluster="b",adx_env="shared"}', "value": 1.9999999999999998},
        ])
        for cluster, expected in (("a", 0.9999999999999999), ("b", 1.9999999999999998)):
            check(f'sum({record}{{cluster="{cluster}",adx_env="shared"}})',
                  [{"labels": "{}", "value": expected}])
    check('sandbox_running{adx_env="shared"}', [
        {"labels": 'sandbox_running{cluster="a",adx_env="shared",node_id="same-node"}', "value": 3},
        {"labels": 'sandbox_running{cluster="b",adx_env="shared",node_id="same-node"}', "value": 0},
    ])
    capacity = panel("adx-schedule", "Cluster CPU Resources (Capacity vs Allocated)")
    check(scope(capacity), [{"labels": "{}", "value": 1}])
    check(scope(capacity, "b"), [])
    # Prior zero scrapes must make both the first event and first burst visible
    # through the exact provisioned diagnostic queries. Optionally validate the
    # input against real producer expositions from ADX's Rust tests.
    lifecycle = dashboards["adx-sandbox-lifecycle"]
    for producer, metric, suffix in (
        ("apiserver", "adx_environment_create_errors_total",
         'outcome="unknown",stage="unknown",reason="transport"'),
        ("apiserver", "adx_environment_create_rejections_total", 'reason="unauthenticated"'),
        ("adxlet", "adx_environment_lifecycle_operations_total",
         'operation="pause",intent="idle",outcome="success"'),
    ):
        name = metric + "{" + suffix + "}"
        if args.producer_samples:
            for phase, count in (("before", 0), ("after", 1)):
                rows = (args.producer_samples / (producer + "-" + phase + ".prom")).read_text().splitlines()
                assert name + " " + str(count) in rows, (name, phase)
        expr = next(t["expr"] for p in lifecycle["panels"] for t in p.get("targets", [])
                    if metric + "{" in t.get("expr", ""))
        for cluster, count in (("a", 1), ("b", 3)):
            labels = f'cluster="{cluster}",adx_env="shared",' + suffix
            series.append({"series": metric + "{" + labels + "}", "values": f"0 0 {count}+0x6"})
            group = suffix if "errors" in metric else suffix.split(",")[0]
            for when, multiplier in (("15s", 0), ("2m", 1)):
                expected = [] if "errors" in metric and not multiplier else [
                    {"labels": "{" + group + "}", "value": count * multiplier}]
                checks.append({"expr": scope(expr, cluster), "eval_time": when, "exp_samples": expected})

    # A 200-point dashboard uses wider steps on 6h/24h/7d views. Put an entire
    # burst between two evaluation points: fixed short rate windows miss it.
    sampled_tests = []
    for step in (120, 600, 3600):
        inputs, assertions = [], []
        for uid, title, metric, labels, expected in (
            ("adx-data-plane", "HTTP Request Rate", "data_plane_ingress_http_requests_total", "", "{}"),
            ("adx-sandbox-lifecycle", "Sandbox Creation QPS", "adx_environment_create_responses_total",
             'outcome="success"', '{}'),
            ("adx-data-plane", "HTTP Response Header Latency",
             "data_plane_ingress_http_request_duration_seconds_bucket", 'le="1"', '{}'),
        ):
            expression = scope(panel(uid, title).replace("$__rate_interval", f"{step + 30}s"), "a")
            identity = 'cluster="a",adx_env="shared"' + (',' + labels if labels else '')
            values = f"0+0x{step // 15 + step // 30} 60+0x{step // 15}"
            inputs.append({"series": metric + '{' + identity + '}', "values": values})
            if metric.endswith("_bucket"):
                inputs.append({"series": metric + '{' + identity.replace('le="1"', 'le="+Inf"') + '}', "values": values})
            assertions.append({"expr": '(' + expression + ') > bool 0', "eval_time": f"{step * 2}s",
                               "exp_samples": [{"labels": expected, "value": 1}]})
        sampled_tests.append({"interval": "15s", "input_series": inputs, "promql_expr_test": assertions})

    # Offset 15s scrapes from the evaluation grid. A datasource configured as
    # 10s misses the increment straddling the preceding query boundary.
    datasource = yaml.safe_load(resources["ConfigMap", "grafana-datasources"]["data"]["prometheus.yaml"])
    prometheus = next(d for d in datasource["datasources"] if d["type"] == "prometheus")
    scrape = int(prometheus["jsonData"]["timeInterval"].removesuffix("s"))
    expression = scope(panel("adx-data-plane", "HTTP Request Rate").replace(
        "$__rate_interval", f"{max(120 + scrape, 4 * scrape)}s"), "a")
    values = " ".join("_" if t % 15 != 5 else "0" if t < 120 else "60" for t in range(0, 246, 5))
    sampled_tests.append({"interval": "5s", "input_series": [{
        "series": 'data_plane_ingress_http_requests_total{cluster="a",adx_env="shared"}', "values": values}],
        "promql_expr_test": [{"expr": '(' + expression + ') > bool 0', "eval_time": "240s",
                             "exp_samples": [{"labels": "{}", "value": 1}]}]})

    fixture = {"rule_files": ["adx-rules.yaml"], "evaluation_interval": "15s",
               "tests": [{"promql_expr_test": parse_checks},
                         {"interval": "15s", "input_series": series, "promql_expr_test": checks}, *sampled_tests]}
    (output / "queries.yaml").write_text(yaml.safe_dump(fixture, sort_keys=False))
    command = (["docker", "run", "--rm", "--network", "none", "--entrypoint", "/bin/promtool",
                "-v", str(output) + ":/tests:ro", "-w", "/tests", "prom/prometheus:v3.2.1"]
               if args.docker else ["promtool"])
    subprocess.run(command + ["test", "rules", "queries.yaml"], cwd=output, check=True)
    total_checks = len(checks) + len(parse_checks)
    total_checks += sum(len(t["promql_expr_test"]) for t in sampled_tests)
    print(f"PASS: {total_checks} query cases from provisioned dashboards/rules")


if __name__ == "__main__":
    main()
