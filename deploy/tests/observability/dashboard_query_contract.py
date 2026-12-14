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
    rules = resources["ConfigMap", "prometheus-config"]["data"]["adx-rules.yaml"]
    (output / "adx-rules.yaml").write_text(rules)

    def panel(uid: str, title: str) -> str:
        dashboard = json.loads(data[uid + ".json"])
        return next(p["targets"][0]["expr"] for p in dashboard["panels"]
                    if p["title"] == title)

    def scope(expr: str, cluster: str = ".+", state: str = "Running|Paused", fallback: str = "") -> str:
        return (expr.replace("$cluster", cluster).replace("$adx_env", "shared")
                .replace("${scaling_cluster_fallback:percentencode}", fallback)
                .replace("$state", state).replace("${environment_id:raw}", "same-env")
                .replace("$__rate_interval", "2m"))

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
        expression = scope(panel("adx-process-resources", "Coordinator Memory Bytes"), cluster)
        for variable in ("namespace", "node", "pod", "component"):
            expression = expression.replace("$" + variable, ".+")
        check(expression, [{"labels": 'adx_coordinator_memory_allocator_process_rss_bytes{' + identity + '}',
                            "value": value}])
    expression = scope(panel("adx-process-resources", "Coordinator Reclamation Calls"))
    for variable in ("namespace", "node", "pod", "component"):
        expression = expression.replace("$" + variable, ".+")
    check(expression, [])

    calls = json.loads(data["adx-process-resources.json"])
    calls = next(p for p in calls["panels"] if p["title"] == "Coordinator Reclamation Calls")
    for name, target in zip(("attempts", "completed", "failures"), calls["targets"]):
        identity = ('cluster="a",adx_env="calls",k8s_namespace_name="ns",'
                    'k8s_node_name="node",k8s_pod_name="coordinator",component_name="adx-coordinator"')
        series.append({"series": 'adx_coordinator_memory_reclaim_' + name + '_total{' + identity + '}',
                       "values": "0+15x8"})
        expression = scope(target["expr"], "a").replace('adx_env=~"shared"', 'adx_env=~"calls"')
        for variable in ("namespace", "node", "pod", "component"):
            expression = expression.replace("$" + variable, ".+")
        check(expression, [{"labels": '{' + identity + '}', "value": 0.9999999999999999}])

    # B is Paused but still has a last usage sample. Neither panel may show A
    # because B shares its environment/runtime/instance identifiers.
    for uid in ("adx-environments", "sandbox-lifecycle-dashboard"):
        for title in ("Environment Memory Usage", "Environment CPU Usage"):
            expr = panel(uid, title)
            for cluster in ("a", "b", ".+"):
                check(scope(expr, cluster, "Paused"), [])
            metric = "adx_environment_memory_usage_bytes" if "Memory" in title else ""
            labels = metric + '{cluster="a",adx_env="shared",environment_id="same-env",instance="node:19091",runtime_id="same-runtime"}'
            check(scope(expr, "a", "Running"), [{"labels": labels, "value": 128 if metric else 0.9999999999999999}])
            check(scope(expr, "b", "Running"), [])

    # Exercise the provisioned closed default, not only the selected-ID path.
    for uid in ("adx-environments", "sandbox-lifecycle-dashboard"):
        dashboard = json.loads(data[uid + ".json"])
        variable = next(v for v in dashboard["templating"]["list"] if v["name"] == "environment_id")
        default = variable["current"]["value"]
        assert default == variable["query"] == "__select_environment__"
        for p in dashboard["panels"]:
            if p["type"] == "row":
                continue
            expression = p["targets"][0]["expr"]
            check(scope(expression).replace("same-env", default), [])
            # Every side of a resource freshness/inventory join must apply the
            # selection, otherwise a single-ID graph still scans fleet state.
            for metric in ("adx_environment_stats_age_seconds", "adx_environment_info"):
                selected = expression.replace("${environment_id:raw}", "__selected_environment__")
                start = selected.find(metric + "{")
                if start >= 0:
                    selector = selected[start:].split("}", 1)[0]
                    assert 'environment_id=~`__selected_environment__`' in selector
    check(scope(panel("adx-data-plane", "Relay Active Streams (cluster total)")), [
        {"labels": '{cluster="a",adx_env="shared"}', "value": 3000},
        {"labels": '{cluster="b",adx_env="shared"}', "value": 7},
    ])

    for uid, model in data.items():
        dashboard = json.loads(model)
        if not (dashboard.get("uid", "").startswith("adx-") or dashboard.get("uid") == "sandbox-metrics"):
            continue
        assert dashboard.get("refresh", "") in ("", "1m")
        for p in dashboard.get("panels", []):
            if p["type"] == "timeseries":
                assert p["maxDataPoints"] <= 200 and p["interval"] == "1m"
            for t in p.get("targets", []):
                datasource = t.get("datasource", p.get("datasource", {})).get("uid")
                if datasource == "prometheus" and p["type"] in ("stat", "gauge", "table"):
                    assert t["instant"] and not t["range"]
                if datasource == "loki" and "maxLines" in t:
                    assert t["maxLines"] <= 200
                if datasource == "tempo" and "limit" in t:
                    assert t["limit"] <= 20
                if p["type"] == "timeseries" and "rate(" in t.get("expr", ""):
                    assert not re.search(r"\[\d+[smh]\]", t["expr"]), "fixed rate window leaves gaps at wide query steps"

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
    schedule = json.loads(data["adx-schedule.json"])
    cpu_nodes = next(t["expr"] for p in schedule["panels"] for t in p.get("targets", [])
                     if '"node_key"' in t.get("expr", "") and "capacity_cpu_millis" in t["expr"])
    capacity_rows = [
        {"labels": '{cluster="a",adx_env="shared",node_id="same-node",node_key="a/shared/same-node"}', "value": 1},
        {"labels": '{cluster="b",adx_env="shared",node_id="same-node",node_key="b/shared/same-node"}', "value": 0},
    ]
    check(scope(cpu_nodes), capacity_rows)
    all_regex = next(v["allValue"] for v in schedule["templating"]["list"] if v["name"] == "cluster")
    check(scope(cpu_nodes, all_regex.replace("${scaling_cluster_guard:percentencode}", "")), capacity_rows)
    check(scope(cpu_nodes, all_regex.replace("${scaling_cluster_guard:percentencode}", "1"), fallback="a"), [])
    check(scope(cpu_nodes, "", fallback="a"), capacity_rows[:1])
    check(scope(cpu_nodes, "b", fallback="a"), capacity_rows[1:])
    check(scope(panel("adx-sandbox-lifecycle", "Statistics Started At"), "a"), [
        {"labels": '{cluster="a",adx_env="shared"}', "value": 1793059200000},
    ])
    # Prior zero scrapes must make both the first event and first burst visible
    # through the exact provisioned diagnostic queries. Optionally validate the
    # input against real producer expositions from ADX's Rust tests.
    lifecycle = json.loads(data["adx-sandbox-lifecycle.json"])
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
        expr = scope(expr).replace("$__rate_interval", "2m").replace("$__range", "2m")
        for cluster, count in (("a", 1), ("b", 3)):
            labels = f'cluster="{cluster}",adx_env="shared",' + suffix
            series.append({"series": metric + "{" + labels + "}",
                           "values": f"0 0 {count}+0x6"})
        for when, multiplier in (("15s", 0), ("2m", 1)):
            checks.append({"expr": expr, "eval_time": when, "exp_samples": ([] if metric == "adx_environment_create_errors_total" and multiplier == 0 else [
                {"labels": '{cluster="a",adx_env="shared",' + suffix + "}", "value": multiplier},
                {"labels": '{cluster="b",adx_env="shared",' + suffix + "}", "value": 3 * multiplier},
            ])})

    # A replacement Pod resumes the same journal's cumulative counters. The
    # old Pod disappears before it scrapes the events, and the new Pod never
    # exposes the old baseline. Pod and target labels must not split the increase.
    scaling_dashboard = json.loads(data["adx-scaling-operations.json"])
    scaling_panels = {p["id"]: p for p in scaling_dashboard["panels"]}
    other_outcomes = ("partial", "timeout", "policy_cancelled")
    for cluster, pool, direction, success, failed, requested, delivered in (
        ("", "runsc", "up", 1, 0, 3, 3), ("", "runsc", "down", 1, 0, 1, 1),
        ("", "runc", "up", 0, 2, 2, 0), ("", "quiet", "up", 0, 0, 0, 0),
        ("", "node-partial", "up", 1, 0, 2, 1),
        ("east.eu", "runsc", "up", 2, 0, 4, 4), ("eastxeu", "runsc", "up", 0, 3, 3, 0),
        ("__select_cluster__", "runsc", "up", 4, 0, 4, 4),
    ):
        labels = f'pool="{pool}",direction="{direction}",job="auto-discovery-pods"'
        if cluster:
            labels += f',cluster="{cluster}"'
        if pool != "runc":
            labels += ',namespace="akernel",app="scaling-controller"'
        for metric, dimension, end in (
            ("operations", 'outcome="success"', success), ("operations", 'outcome="failed"', failed),
            ("nodes", 'kind="requested"', requested), ("nodes", 'kind="delivered"', delivered),
            *(("operations", f'outcome="{outcome}"', 0) for outcome in other_outcomes),
        ):
            if pool == "node-partial" and dimension == 'kind="delivered"':
                continue
            name = f"akernel_scaling_{metric}_settled_total" + "{" + labels + "," + dimension
            for pod, instance, values in (
                ("old", "10.0.0.1:8080", "0+0x3 stale"),
                ("new", "10.0.0.2:8080", f"_ _ _ _ {end}+0x4"),
            ):
                series.append({"series": name + f',pod="{pod}",instance="{instance}"' + "}", "values": values})

    def scaling_expression(panel_id: int, target: int, pool: str, window: str, cluster: str = "",
                           basis: str = "settled") -> str:
        expr = scaling_panels[panel_id]["targets"][target]["expr"]
        extra = {"settled": "timeout|policy_cancelled", "finalized": "a^"}[basis]
        return (expr.replace("$pool", pool).replace("$__range", window)
                .replace("${cluster:percentencode}", cluster)
                .replace("${scaling_basis:raw}", basis).replace("${scaling_basis:text}", extra))

    def scaling_check(panel_id: int, target: int, pool: str, samples: list[dict], cluster: str = "") -> None:
        check(scaling_expression(panel_id, target, pool, "2m", cluster), samples)

    for pool, up_rate, success, operations, down_rate in (
        ("runsc", 1, 1, 1, 1), ("runc", 0, 0, 2, -1),
        ("quiet", -1, 0, 0, -1), ("missing", -1, -1, -1, -1),
    ):
        for panel_id, target, value in ((1, 0, up_rate), (2, 0, success), (2, 1, operations), (3, 0, down_rate)):
            scaling_check(panel_id, target, pool, [{"labels": "{}", "value": value}])
    for target in (0, 1):
        scaling_check(4, target, "runsc", [{"labels": "{}", "value": 1}])
    scaling_check(5, 0, "runsc", [
        {"labels": f'{{pool="runsc",direction="{direction}",outcome="success"}}', "value": 1}
        for direction in ("up", "down")
    ])
    scaling_check(6, 0, "runsc|runc|node-partial", [
        {"labels": f'{{pool="{pool}",direction="{direction}",kind="{kind}"}}', "value": value}
        for pool, direction, requested, delivered in (("runsc", "up", 3, 3), ("runsc", "down", 1, 1), ("runc", "up", 2, 0))
        for kind, value in (("requested", requested), ("delivered", delivered))
    ])
    scaling_check(6, 0, "quiet", [])
    # All three clusters share the same pool, namespace, app and Pod names.
    # A dot in a selected cluster is literal, and empty selects only unlabeled data.
    for cluster, rate, operations in (("east.eu", 1, 2), ("eastxeu", 0, 3),
                                      ("", 1, 1), ("__select_cluster__", -1, -1)):
        scaling_check(1, 0, "runsc", [{"labels": "{}", "value": rate}], cluster)
        scaling_check(2, 1, "runsc", [{"labels": "{}", "value": operations}], cluster)

    # Raw scrape t=61 must count at t=65 for a 1m window even though the
    # legacy 15s subquery last evaluated at t=60. Check offset and startup
    # baselines, late handoff, a stale target, and a detected journal reset.
    samples, assertions = [], []
    ordinary_points = {1: 0, 16: 0, 31: 0, 46: 0, 61: 1}
    first_pod = {1: 0, 16: 10, 20: "stale"}
    middle_pod_after_reset = {26: 1, 41: 15, 45: "stale"}
    middle_pod_continuous = {26: 10, 41: 15, 45: "stale"}
    last_pod = {51: 15, 61: 16}
    returning_pod = {1: 50, 16: 120, 61: 130}
    intermediate_pod = {31: 100, 46: 105, 50: "stale"}

    def boundary_series(metric, labels, points):
        samples.append({"series": f"akernel_scaling_{metric}_settled_total{{{labels}}}",
                        "values": " ".join(str(points.get(t, "_")) for t in range(68))})

    for pool, source, points in (
        ("late", "one", ordinary_points),
        ("late-handoff", "old", {1: 100, 16: 100, 31: 100, 46: 100, 50: "stale"}),
        ("late-handoff", "new", {61: 101}),
        ("stale-end-handoff", "old", {1: 100, 16: 100, 31: 100, 46: 100, 50: "stale"}),
        ("stale-end-handoff", "new", {61: 101, 62: "stale"}),
        ("startup", "one", {16: 20, 31: 20, 46: 20, 61: 21}),
        ("startup-handoff", "old", {16: 10, 31: 20, 35: "stale"}),
        ("startup-handoff", "new", {46: 20, 61: 30}),
        ("single-scrape", "one", {61: 21}),
        ("duplicate-initial", "one", {61: 21}),
        ("duplicate-initial", "two", {61: 21}),
        ("reset", "one", {1: 10, 16: 10, 31: 0, 46: 6, 61: 11}),
        ("boundary-reset", "one", {1: 10, 16: 1, 31: 5, 46: 10, 61: 11}),
        ("boundary-handoff", "old", {1: 10, 5: "stale"}),
        ("boundary-handoff", "new", {16: 1, 31: 5, 46: 10, 61: 11}),
        ("later-handoff-reset", "old", {1: 0, 16: 5, 31: 10, 35: "stale"}),
        ("later-handoff-reset", "new", {46: 1, 61: 11}),
        ("lookback-handoff-reset", "old", {1: 10, 16: 20}),
        ("lookback-handoff-reset", "new", {31: 12, 46: 25, 61: 30}),
        ("multi-handoff-reset", "first", first_pod),
        ("multi-handoff-reset", "middle", middle_pod_after_reset),
        ("multi-handoff-reset", "last", last_pod),
        ("multi-handoff-reset", "healthy-down", ordinary_points),
        ("multi-handoff-continuous", "first", first_pod),
        ("multi-handoff-continuous", "middle", middle_pod_continuous),
        ("multi-handoff-continuous", "last", last_pod),
        ("multi-handoff-offset", "first", {1: 0, 4: "stale"}),
        ("multi-handoff-offset", "middle", middle_pod_after_reset),
        ("multi-handoff-offset", "last", last_pod),
        ("returning-target", "returning", returning_pod),
        ("returning-target", "intermediate", intermediate_pod),
        ("node-only-handoffs", "one", ordinary_points),
        ("node-only-reentry", "one", ordinary_points),
        ("baseline-only", "one", {1: 12}),
        ("partial-start", "one", {1: 0, 16: 0, 31: 0, 46: 0, 61: 1}),
        ("partial-end", "one", {1: 0, 16: 0, 31: 0, 46: 0, 61: 1}),
        ("partial-middle", "one", {1: 0, 16: 0, 31: 0, 46: 0, 61: 1}),
        ("new-outcome", "one", {1: 0, 16: 0, 31: 0, 46: 0, 61: 1}),
        ("stopped", "one", {1: 0, 16: 0, 31: 0, 46: 0, 61: 1, 62: "stale"}),
        ("same-pool", "valid-app", {1: 0, 16: 0, 31: 0, 46: 0, 61: 1}),
        ("same-pool", "reset-app", {1: 10, 16: 1, 31: 5, 46: 10, 61: 11}),
    ):
        direction = "down" if source == "healthy-down" else "up"
        labels = f'pool="{pool}",direction="{direction}",pod="{source}"'
        if pool == "same-pool":
            labels += f',app="{source}"'
        outcomes = ("success", "failed", *other_outcomes)
        if pool == "new-outcome":
            outcomes += ("unexpected",)
        for outcome, outcome_points in (
            (outcome, points if outcome == "success" else {
                t: "stale" if v == "stale" else 3 if outcome == "failed" and
                pool in {"reset", "boundary-reset", "boundary-handoff", "later-handoff-reset"} and t >= 61 else 0
                for t, v in points.items()
            }) for outcome in outcomes
        ):
            if outcome == "partial" and pool in {"partial-start", "partial-end", "partial-middle"}:
                missing_at = {"partial-start": 1, "partial-end": 61, "partial-middle": 31}[pool]
                outcome_points.pop(missing_at, None)
            boundary_series("operations", f'{labels},outcome="{outcome}"', outcome_points)
    # A lower retired source outside the range did not contribute to its
    # offset anchor. The two targets that did contribute can still be compared.
    for source, points, other_value in (
        ("retired", {0: 1, 2: "stale"}, 0),
        ("old", {1: 10, 16: 10, 31: 10, 46: 10, 50: "stale"}, 1),
        ("new", {61: 11}, 1),
    ):
        for outcome in ("success", "failed", *other_outcomes):
            labels = f'pool="handoff-with-retired-source",direction="up",pod="{source}",outcome="{outcome}"'
            outcome_points = points if outcome == "success" else {
                t: "stale" if value == "stale" else other_value for t, value in points.items()
            }
            boundary_series("operations", labels, outcome_points)

    for pool, direction, source, points in (
        ("multi-handoff-reset", "down", "healthy-down", ordinary_points),
        ("node-only-handoffs", "up", "first", first_pod),
        ("node-only-handoffs", "up", "middle", middle_pod_after_reset),
        ("node-only-handoffs", "up", "last", last_pod),
        ("node-only-reentry", "up", "returning", returning_pod),
        ("node-only-reentry", "up", "intermediate", intermediate_pod),
    ):
        for kind in ("requested", "delivered"):
            boundary_series("nodes", f'pool="{pool}",direction="{direction}",pod="{source}",kind="{kind}"', points)

    # A controller can reappear between the first and final observations of
    # its successor. Raw samples before stale markers still occupy their 5s
    # cells. The cells prove order only when the two target histories separate.
    ordered_pods = (("old", {1: 100, 16: 101, 20: "stale"}), ("new", {26: 101, 61: 102}))
    alternating_pods = (("old", {1: 100, 16: 101, 20: "stale", 41: 102, 45: "stale"}),
                        ("new", {26: 110, 30: "stale", 61: 111}))
    same_bin_pods = (ordered_pods[0], ("new", {19: 101, 61: 102}))
    trailing_pods = (("old", {1: 100, 16: 101, 20: "stale", 66: 102}),
                     ("new", {26: 110, 30: "stale", 67: 111}))
    for pool, directions, operations, nodes in (
        ("ordered-handoff", ("up", "down"), ordered_pods, ordered_pods),
        ("alternating-targets", ("up", "down"), alternating_pods, alternating_pods),
        ("node-alternating-targets", ("up",), ordered_pods, alternating_pods),
        ("same-bin-handoff", ("up",), same_bin_pods, same_bin_pods),
        ("trailing-return", ("up",), trailing_pods, trailing_pods),
    ):
        for direction in directions:
            for source, points in operations:
                for outcome in ("success", "failed", *other_outcomes):
                    labels = f'pool="{pool}",direction="{direction}",pod="{source}",outcome="{outcome}"'
                    outcome_points = points if outcome == "success" else {
                        t: "stale" if value == "stale" else 0 for t, value in points.items()
                    }
                    boundary_series("operations", labels, outcome_points)
            for source, points in nodes:
                for kind in ("requested", "delivered"):
                    boundary_series("nodes", f'pool="{pool}",direction="{direction}",pod="{source}",kind="{kind}"', points)

    for pool, expected in (("late", 1), ("late-handoff", 1), ("startup", 1),
                           ("stale-end-handoff", -1), ("startup-handoff", -1), ("returning-target", -1),
                           ("single-scrape", -1), ("duplicate-initial", -1), ("reset", -1), ("boundary-reset", -1),
                           ("boundary-handoff", -1), ("later-handoff-reset", -1), ("lookback-handoff-reset", -1),
                           ("multi-handoff-reset", -1), ("multi-handoff-continuous", -1), ("multi-handoff-offset", -1),
                           ("node-only-handoffs", 1), ("node-only-reentry", 1), ("handoff-with-retired-source", 1),
                           ("baseline-only", -1), ("partial-start", -1), ("partial-end", -1),
                           ("partial-middle", -1), ("new-outcome", -1), ("stopped", 1), ("same-pool", -1),
                           ("late|boundary-reset", -1), ("late|baseline-only", -1), (".*", -1)):
        for panel_id, target in ((1, 0), (2, 0), (2, 1)):
            assertions.append({"expr": scaling_expression(panel_id, target, pool, "1m"), "eval_time": "65s",
                               "exp_samples": [{"labels": "{}", "value": expected}]})
    for panel_id, target in ((3, 0), (4, 0), (4, 1)):
        assertions.append({"expr": scaling_expression(panel_id, target, "multi-handoff-reset", "1m"), "eval_time": "65s",
                           "exp_samples": [{"labels": "{}", "value": 1}]})
    for pool, directions, when, rate, count in (
        ("ordered-handoff", ("up", "down"), "65s", 1, 2),
        ("alternating-targets", ("up", "down"), "65s", -1, -1),
        ("ordered-handoff|alternating-targets", ("up", "down"), "65s", -1, -1),
        ("node-alternating-targets", ("up",), "65s", 1, 2),
        ("same-bin-handoff", ("up",), "65s", -1, -1),
        ("trailing-return", ("up",), "67s", -1, -1),
    ):
        for direction in directions:
            rate_panel = 1 if direction == "up" else 3
            for panel_id, target, value in ((rate_panel, 0, rate), (rate_panel + 1, 0, count), (rate_panel + 1, 1, count)):
                assertions.append({"expr": scaling_expression(panel_id, target, pool, "1m"), "eval_time": when,
                                   "exp_samples": [{"labels": "{}", "value": value}]})
    for pool, expected in (
        ("late|boundary-reset|baseline-only", [{"labels": '{pool="late",direction="up",outcome="success"}', "value": 1}]),
        ("multi-handoff-reset|multi-handoff-continuous|returning-target",
         [{"labels": '{pool="multi-handoff-reset",direction="down",outcome="success"}', "value": 1}]),
        ("same-pool", []),
    ):
        assertions.append({"expr": scaling_expression(5, 0, pool, "1m"), "eval_time": "65s",
                           "exp_samples": expected})
    assertions.append({"expr": scaling_expression(6, 0, "multi-handoff-reset|node-only-handoffs|node-only-reentry", "1m"), "eval_time": "65s",
                       "exp_samples": [{"labels": f'{{pool="multi-handoff-reset",direction="down",kind="{kind}"}}', "value": 1}
                                       for kind in ("requested", "delivered")]})
    pool = "ordered-handoff|alternating-targets|node-alternating-targets"
    assertions.append({"expr": scaling_expression(5, 0, pool, "1m"), "eval_time": "65s",
                       "exp_samples": [{"labels": f'{{pool="{name}",direction="{direction}",outcome="success"}}', "value": 2}
                                       for name, direction in (("ordered-handoff", "up"), ("ordered-handoff", "down"),
                                                               ("node-alternating-targets", "up"))]})
    assertions.append({"expr": scaling_expression(6, 0, pool, "1m"), "eval_time": "65s",
                       "exp_samples": [{"labels": f'{{pool="ordered-handoff",direction="{direction}",kind="{kind}"}}', "value": 2}
                                       for direction in ("up", "down") for kind in ("requested", "delivered")]})

    probe = next(v["query"]["query"] for v in scaling_dashboard["templating"]["list"]
                 if v["name"] == "scaling_basis").removeprefix("query_result(").removesuffix(")")
    for cluster, basis, extra in (("final.test", "finalized", "a^"), ("legacy.test", "settled", "timeout|policy_cancelled"),
                                  ("__select_cluster__", "settled", "timeout|policy_cancelled")):
        assertions.append({"expr": probe.replace("${cluster:percentencode}", cluster).replace("$__range", "1m"),
                           "eval_time": "65s",
                           "exp_samples": [{"labels": f'{{basis="{basis}",rate_extra="{extra}"}}', "value": 1}]})

    def add_final_fixture(cluster: str, pool: str, direction: str, outcomes: dict[str, int],
                          *, basis: str = "finalized", requested: int = 0, delivered: int = 0,
                          deadline_count: int | None = None) -> None:
        identity = f'cluster="{cluster}",pool="{pool}",direction="{direction}",pod="one"'
        for outcome, count in outcomes.items():
            samples.append({"series": f'akernel_scaling_operations_{basis}_total{{{identity},outcome="{outcome}"}}',
                            "values": " ".join("0" if t < 61 else str(count) for t in range(68))})
        for kind, count in (("requested", requested), ("delivered", delivered)):
            samples.append({"series": f'akernel_scaling_nodes_{basis}_total{{{identity},kind="{kind}"}}',
                            "values": " ".join("0" if t < 61 else str(count) for t in range(68))})
        if deadline_count is not None:
            samples.append({"series": f'akernel_scaling_operations_deadline_exceeded_total{{{identity}}}',
                            "values": " ".join("0" if t < 61 else str(deadline_count) for t in range(68))})

    good = {"success": 2, "partial": 1, "failed": 1, "policy_cancelled": 10}
    for direction in ("up", "down"):
        add_final_fixture("final.test", "actual", direction, good, requested=8, delivered=5, deadline_count=3)
        add_final_fixture("final.test", "only-cancelled", direction, dict.fromkeys(good, 0) | {"policy_cancelled": 3})
        add_final_fixture("final.test", "incomplete-final", direction,
                          {k: v for k, v in good.items() if k != "policy_cancelled"}, deadline_count=3)
        add_final_fixture("final.test", "bad-final-outcome", direction,
                          {k: v for k, v in good.items() if k != "policy_cancelled"} | {"timeout": 1})
        for cluster, pool in (("final.test", "legacy-only"), ("final.test", "actual"),
                              ("final.test", "incomplete-final"), ("legacy.test", "actual")):
            add_final_fixture(cluster, pool, direction, dict.fromkeys(good, 0) | {"timeout": 6, "success": 2},
                              basis="settled", requested=8, delivered=2)

    def check_final(panel_id, target, pool, expected, *, basis="finalized", cluster="final.test"):
        assertions.append({"expr": scaling_expression(panel_id, target, pool, "1m", cluster, basis),
                           "eval_time": "65s", "exp_samples": expected})

    for rate, count in ((1, 2), (3, 4)):
        for panel_id, target, expected in ((rate, 0, 0.5), (count, 0, 2), (count, 1, 4), (count, 2, 3)):
            check_final(panel_id, target, "actual", [{"labels": "{}", "value": expected}])
        for pool in ("legacy-only", "incomplete-final", "bad-final-outcome", "actual|legacy-only", "actual|incomplete-final"):
            for panel_id, target in ((rate, 0), (count, 0), (count, 1)):
                check_final(panel_id, target, pool, [{"labels": "{}", "value": -1}])
        check_final(count, 2, "actual|legacy-only", [{"labels": "{}", "value": -1}])
        check_final(rate, 0, "only-cancelled", [{"labels": "{}", "value": -1}])
        check_final(count, 1, "only-cancelled", [{"labels": "{}", "value": 0}])
        check_final(rate, 0, "actual", [{"labels": "{}", "value": 0.25}], basis="settled", cluster="legacy.test")
        check_final(count, 2, "actual", [{"labels": "{}", "value": -1}], basis="settled", cluster="legacy.test")
    check_final(5, 0, "actual|legacy-only", [
        {"labels": f'{{pool="actual",direction="{direction}",outcome="{outcome}"}}', "value": value}
        for direction in ("up", "down") for outcome, value in good.items()
    ])
    check_final(6, 0, "actual|legacy-only", [
        {"labels": f'{{pool="actual",direction="{direction}",kind="{kind}"}}', "value": value}
        for direction in ("up", "down") for kind, value in (("requested", 8), ("delivered", 5))
    ])

    # The final metrics inherit the same source-order and no-reset proof as
    # the original settled counters, including across a Pod handoff.
    checked_pools = {"ordered-handoff", "alternating-targets", "boundary-reset", "partial-end"}
    for sample in list(samples):
        label = re.search(r'pool="([^"]+)"', sample["series"])
        if not label or label[1] not in checked_pools or 'outcome="timeout"' in sample["series"]:
            continue
        name = sample["series"].replace("_settled_total{", '_finalized_total{cluster="final.test",')
        samples.append({"series": name, "values": sample["values"]})
    for pool, expected in (("ordered-handoff", 1), ("alternating-targets", -1), ("boundary-reset", -1), ("partial-end", -1)):
        check_final(1, 0, pool, [{"labels": "{}", "value": expected}])
    # Promtool loads input points through its evaluation interval. Use a 1s
    # interval in this fixture so the t=61 scrape is visible at t=65.
    boundary_fixture = {"rule_files": [], "evaluation_interval": "1s",
                        "tests": [{"interval": "1s", "input_series": samples, "promql_expr_test": assertions}]}
    (output / "scaling-window-boundary.yaml").write_text(yaml.safe_dump(boundary_fixture, sort_keys=False))

    # A 200-point dashboard uses wider steps on 6h/24h/7d views. Put an entire
    # burst between two evaluation points: fixed short rate windows miss it.
    sampled_tests = []
    for step in (120, 600, 3600):
        inputs, assertions = [], []
        for uid, title, metric, labels, expected in (
            ("adx-schedule", "Created Throughput", "adx_environment_created_total",
             '', '{cluster="a",adx_env="shared"}'),
            ("adx-schedule", "Create Call Outcomes", "adx_environment_create_responses_total",
             'outcome="failure"', '{outcome="failure"}'),
            ("adx-schedule", "Collector Refused / Enqueue Failed", "otelcol_receiver_refused_log_records_total",
             '', '{cluster="a",adx_env="shared"}'),
            ("adx-data-plane", "Ingress Response Header Latency P50 / P95 / P99",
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
    expression = scope(panel("adx-schedule", "Created Throughput").replace(
        "$__rate_interval", f"{max(120 + scrape, 4 * scrape)}s"), "a")
    values = " ".join("_" if t % 15 != 5 else "0" if t < 120 else "60" for t in range(0, 246, 5))
    sampled_tests.append({"interval": "5s", "input_series": [{
        "series": 'adx_environment_created_total{cluster="a",adx_env="shared"}', "values": values}],
        "promql_expr_test": [{"expr": '(' + expression + ') > bool 0', "eval_time": "240s",
                             "exp_samples": [{"labels": '{cluster="a",adx_env="shared"}', "value": 1}]}]})

    fixture = {"rule_files": ["adx-rules.yaml"], "evaluation_interval": "15s",
               "tests": [{"interval": "15s", "input_series": series, "promql_expr_test": checks}, *sampled_tests]}
    (output / "queries.yaml").write_text(yaml.safe_dump(fixture, sort_keys=False))
    command = (["docker", "run", "--rm", "--network", "none", "--entrypoint", "/bin/promtool",
                "-v", str(output) + ":/tests:ro", "-w", "/tests", "prom/prometheus:v3.2.1"]
               if args.docker else ["promtool"])
    subprocess.run(command + ["test", "rules", "queries.yaml", "scaling-window-boundary.yaml"], cwd=output, check=True)
    total_checks = len(checks) + len(boundary_fixture["tests"][0]["promql_expr_test"])
    total_checks += sum(len(t["promql_expr_test"]) for t in sampled_tests)
    print(f"PASS: {total_checks} query cases from provisioned dashboards/rules")


if __name__ == "__main__":
    main()
