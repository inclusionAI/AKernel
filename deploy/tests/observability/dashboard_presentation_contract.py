#!/usr/bin/env python3
"""Exercise capacity, readiness, latency and traffic with promtool."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess

import yaml

ROOT = Path(__file__).resolve().parents[3]
DASHBOARDS = ROOT / "deploy/akernel/charts/monitor/dashboards"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    schedule = json.loads((DASHBOARDS / "akernel-schedule.json").read_text())
    lifecycle = json.loads((DASHBOARDS / "akernel-sandbox-lifecycle.json").read_text())
    by_title = {p["title"]: p for d in (schedule, lifecycle) for p in d["panels"]}
    series = []
    checks = []

    def sample(name: str, labels: str, values: str) -> None:
        series.append({"series": name + "{" + labels + "}", "values": values})

    def scope(query: str, cluster: str = "a") -> str:
        # promtool does not expand Grafana macros. Keep the presentation fixture
        # at its original 5m rate window; coarse-window coverage lives in the
        # query contract, which also validates the configured scrape interval.
        scoped = (query.replace("$cluster", cluster).replace("$adx_env", "shared")
                  .replace("$__range", "2m").replace("$__rate_interval", "5m"))
        assert "$__" not in scoped, "unexpanded Grafana macro in presentation fixture"
        return scoped

    def check(query: str, expected: list[dict], when: str = "2m") -> None:
        checks.append({"expr": query, "eval_time": when, "exp_samples": expected})

    # Host capacity must stay distinct from schedulable memory and cgroup limits.
    nodes = json.loads((DASHBOARDS / "akernel-node-resources.json").read_text())
    memory = next(p for p in nodes["panels"] if p["title"] == "Memory — cluster total (bytes)")
    assert [t["legendFormat"] for t in memory["targets"]] == ["usage", "capacity"]
    snapshot = next(p for p in nodes["panels"] if p["title"] == "Per-node snapshot")
    fields = {t["refId"]: t["expr"] for t in snapshot["targets"]}
    assert [t["expr"] for t in memory["targets"]] == [f"sum({fields[key]})" for key in ("C", "D")]
    labels = 'akernel_env="test",host_name="worker"'
    sample("node_memory_usage_bytes", labels, "32+0x8")
    sample("node_memory_physical_total_bytes", labels, "128+0x8")
    sample("node_memory_total_bytes", labels, "112+0x8")
    for target, value in zip(memory["targets"], (32, 128)):
        expr = target["expr"].replace("$akernel_env", "test").replace("$host_name", "worker")
        check(expr, [{"labels": "{}", "value": value}])

    # Percentages use aggregate capacity at each point in the selected range.
    sample("node_cpu_usage", labels, "1+0x8")
    sample("node_cpu_limit", labels, "4+0x8")
    other = 'akernel_env="test",host_name="other"'
    sample("node_cpu_usage", other, "2+0x3 5+0x4")
    sample("node_cpu_limit", other, "8+0x8")
    sample("node_memory_usage_bytes", other, "16+0x3 40+0x4")
    sample("node_memory_physical_total_bytes", other, "64+0x8")
    for title, value in (("CPU Usage", 0.5), ("Memory Usage", 0.375)):
        trend = next(p for p in nodes["panels"] if p["title"] == title)
        target = trend["targets"][0]
        assert trend["type"] == "timeseries" and target["range"] and not target.get("instant")
        defaults = trend["fieldConfig"]["defaults"]
        assert defaults["unit"] == "percentunit"
        assert defaults["custom"]["thresholdsStyle"]["mode"] == "dashed"
        assert defaults["thresholds"]["mode"] == "absolute"
        assert [step["value"] for step in defaults["thresholds"]["steps"]] == [None, 0.5, 0.8]
        expr = target["expr"].replace("$akernel_env", "test").replace("$host_name", ".*")
        check(expr, [{"labels": "{}", "value": 0.25}], when="30s")
        check(expr, [{"labels": "{}", "value": value}])

    # A full node must remain visible alongside a quiet peer. Count recovered
    # capacity failures separately from other writes and history evictions.
    bpf = {p["title"]: p["targets"] for p in nodes["panels"] if p["title"].startswith("BPF map ")}
    peers = [f'cluster="a",akernel_env="test",host_name="{host}",map_name="DOMAIN_V3_MAP"'
             for host in ("busy", "quiet")]
    for index, peer in enumerate(peers):
        sample("node_bpf_map_entries", peer, ("100", "10")[index] + "+0x8")
        sample("node_bpf_map_max_entries", peer, "100+0x8")
        sample("node_bpf_map_history_evictions_total", peer, ("0+2x8", "0+0x8")[index])
        for reason, step in (("capacity", 1), ("other", 0)):
            sample("node_bpf_map_update_failures_total", peer + f',reason="{reason}"',
                   f"0+{step if index == 0 else 0}x8")
    sample("node_bpf_map_entries", peers[0].replace('"test"', '"other"'), "40+0x8")
    sample("node_bpf_map_entries", peers[0].replace("DOMAIN_V3_MAP", "OTHER_MAP"), "70+0x8")
    for title, index, values in (("entries", 0, (100, 10)), ("entries", 1, (100, 100)),
                                 ("utilization", 0, (1, 0.1)), ("history evictions", 0, (2 / 15, 0)),
                                 ("update failures", 0, (1 / 15, 0))):
        target = bpf["BPF map " + title][index]
        assert target["interval"] == "30s" and target["range"]
        assert all("{{" + key + "}}" in target["legendFormat"] for key in ("cluster", "akernel_env", "host_name", "map_name"))
        # Four 30s samples cover the minimum Grafana rate window.
        expr = target["expr"].replace("$__rate_interval", "2m").replace("$akernel_env", "test")
        expected = []
        for peer, value in zip(peers, values):
            if title == "update failures":
                assert "{{reason}}" in target["legendFormat"]
                expected.append({"labels": "{" + peer + ',reason="other"}', "value": 0})
                peer += ',reason="capacity"'
            expected.append({"labels": "{" + peer + "}", "value": value})
        check(expr.replace("$host_name", ".*"), expected)
        check(expr.replace("$host_name", "busy"), [s for s in expected if '"busy"' in s["labels"]])

    # Keep busy workers visible across hosts and clusters, even with the same hostname.
    ct = {p["title"]: p for p in nodes["panels"] if p["title"].startswith("Conntrack ")}
    entries = ct["Conntrack entries"]["targets"]
    ratio = ct["Conntrack utilization"]
    defaults = ratio["fieldConfig"]["defaults"]
    assert defaults["unit"] == "percentunit" and defaults["custom"]["thresholdsStyle"]["mode"] == "dashed"
    assert [s["value"] for s in defaults["thresholds"]["steps"]] == [None, 0.7, 0.85, 0.95]
    workers = [
        ('cluster="a",akernel_env="test",host_name="busy"', 95, 100),
        ('cluster="a",akernel_env="test",host_name="quiet"', 5, 100),
        ('cluster="b",akernel_env="test",host_name="busy"', 0, 200),
        ('cluster="b",akernel_env="test",host_name="unlimited"', 10, 0),
        ('cluster="b",akernel_env="test",host_name="missing"', 10, None),
    ]
    for worker, count, limit in workers:
        sample("node_conntrack_entries", worker, f"{count}+0x8")
        if limit is not None:
            sample("node_conntrack_max_entries", worker, f"{limit}+0x8")
    sample("node_conntrack_entries", workers[0][0].replace('"test"', '"other"'), "17+0x8")
    for i, target in enumerate([*entries, ratio["targets"][0]]):
        assert target["interval"] == "30s" and target["range"]
        assert all("{{" + key + "}}" in target["legendFormat"] for key in ("cluster", "akernel_env", "host_name"))
        expr = target["expr"].replace("$akernel_env", "test")
        expected = []
        for worker, count, limit in workers:
            value = (count, limit, count / limit if limit else None)[i]
            if value is not None:
                expected.append({"labels": "{" + worker + "}", "value": value})
        check(expr.replace("$host_name", ".*"), expected)
        check(expr.replace("$host_name", "busy"), [s for s in expected if '"busy"' in s["labels"]])

    # A reachable node with admission disabled still has existing workloads.
    for cluster, node, reachable, admission, cpu, running in (
        ("a", "live-one", 1, 1, 1000, 2),
        ("a", "live-two", 1, 0, 1000, 2),
        ("a", "retired", 0, 0, 7000, 0),
        ("b", "live-one", 1, 0, 0, 0),
    ):
        labels = f'cluster="{cluster}",adx_env="shared",node_id="{node}"'
        for metric, value in (
            ("adx_coordinator_node_reachable", reachable),
            ("adx_coordinator_node_schedulable", admission),
            ("adx_coordinator_node_capacity_cpu_millis", cpu),
        ):
            sample(metric, labels, f"{value}+0x9")
        for state, value in (("Running", running), ("Paused", 0)):
            sample("adx_coordinator_environments", labels + f',state="{state}"', f"{value}+0x9")

    current = by_title["Total Running Cluster Instances"]["targets"][0]
    assert current["instant"] and not current["range"]
    running = current["expr"]
    sample("adx_coordinator_environments", 'cluster="gone",adx_env="shared",state="Running"',
           "7 7 7 7 stale _ _ _ _")
    check(scope(running, "gone"), [{"labels": "{}", "value": 7}], "30s")
    check(scope(running, "gone"), [])
    check(scope(running), [{"labels": "{}", "value": 4}])
    check(scope(running, "b"), [{"labels": "{}", "value": 0}])
    capacity = by_title["Cluster CPU Resources (Capacity vs Allocated)"]["targets"][0]["expr"]
    check(scope(capacity), [{"labels": "{}", "value": 1}])
    check(scope(capacity, "b"), [])

    labels = 'cluster="a",adx_env="shared",outcome="failure",stage="backend"'
    sample("adx_environment_create_errors_total", labels + ',reason="init"', "0 0 1+0x7")
    sample("adx_environment_create_errors_total", labels + ',reason="unused"', "0+0x9")
    errors = by_title["Sandbox Creation Errors by Stage and Reason"]["targets"][0]["expr"]
    check(scope(errors), [], "15s")
    check(scope(errors), [{"labels": '{outcome="failure",stage="backend",reason="init"}', "value": 1}])

    plane = json.loads((DASHBOARDS / "akernel-data-plane.json").read_text())
    by_title = {p["title"]: p for p in plane["panels"] if p["type"] != "row"}
    assert len(by_title) == 12
    assert all(p["collapsed"] for p in plane["panels"] if p["type"] == "row")
    for cluster, value in (("a", 2), ("b", 7)):
        for cls, count in (("1xx", value), ("2xx", value), ("4xx", value), ("5xx", 4)):
            sample("data_plane_ingress_http_responses_total", f'cluster="{cluster}",adx_env="shared",class="{cls}"',
                   f"0 0 {count}+0x6")
        for metric, direction, scale in (
            ("data_plane_ingress_frontend_bytes_total", "received", 1),
            ("data_plane_ingress_frontend_bytes_total", "sent", 2),
            ("data_plane_relay_transfer_bytes_total", "to_runtime", 3),
            ("data_plane_relay_transfer_bytes_total", "from_runtime", 4),
        ):
            sample(metric, f'cluster="{cluster}",adx_env="shared",direction="{direction}"',
                   f"0 0 {200 * scale} {200 * scale} 0 {100 * scale}+0x3")
    # Each counter resets once. The five-minute rate includes both increments.
    bandwidth = {t["legendFormat"]: t["expr"] for name in ("Ingress Bandwidth", "Relay Bandwidth")
                 for t in by_title[name]["targets"]}
    for scale, name in enumerate(("Ingress Received", "Ingress Sent", "Relay to Runtime", "Relay from Runtime"), 1):
        check(scope(bandwidth[name]), [{"labels": "{}", "value": scale}])
    ratios = {t["legendFormat"]: t["expr"] for t in by_title["HTTP Error Ratio"]["targets"]}
    for ratio, expected in ((ratios["4xx"], 0.2), (ratios["5xx"], 0.4),
                            (by_title["HTTP 5xx Ratio"]["targets"][0]["expr"], 0.4)):
        check(scope(ratio), [{"labels": "{}", "value": expected}])
        check(scope(ratio, "absent"), [])
    # Each pod scrapes the same loopback address. A failed scrape must not
    # inherit a healthy sibling's up value while its old ready sample is visible.
    for role, port in (("ingress", 18080), ("relay", 18443)):
        for pod in ("a", "b"):
            identity = (f'cluster="a",adx_env="shared",job="adx-{role}",instance="127.0.0.1:{port}",'
                        f'k8s_namespace_name="akernel",k8s_pod_name="pod-{pod}"')
            sample("up", identity, "1+0x8" if pod == "a" else "1+0x7 0")
            sample(f"data_plane_{role}_ready", identity, "1+0x8" if pod == "a" else "0 1+0x6 _")
        ready = scope(by_title[role.title() + " Ready"]["targets"][0]["expr"])
        check(ready, [{"labels": '{ready="1",total="2"}', "value": 0.5}], "0s")
        check(ready, [{"labels": '{ready="2",total="2"}', "value": 1}], "1m")
        check(ready, [{"labels": '{ready="1",total="2"}', "value": 0.5}])

    # An increment between 60s and 75s falls between non-overlapping rate windows.
    for dashboard, title, counter in (
        (plane, "Peak QPS (1m)", "data_plane_ingress_http_requests_total"),
        (lifecycle, "Peak Create QPS (1m)", "adx_environment_create_responses_total"),
    ):
        sample(counter, 'cluster="burst",adx_env="shared"', "0 0 0 0 0 60 60 60 60")
        peak = next(p for p in dashboard["panels"] if p["title"] == title)
        check("(" + scope(peak["targets"][0]["expr"], "burst") + ") > bool 0",
              [{"labels": "{}", "value": 1}])

    job = json.loads((DASHBOARDS / "akernel-sandbox-job-resources.json").read_text())
    cpu = next(p for p in job["panels"] if p["title"] == "Total Sandbox CPU")
    assert [t["legendFormat"] for t in cpu["targets"]] == ["Usage"]
    jobs = next(v for v in job["templating"]["list"] if v["name"] == "job_token")
    inventory = ('adx_env="shared",job="adx-coordinator-environments",state="Running",'
                 'environment_id="default-environment-9d695a3d-0b36-4cdd-9c88-65856b646a25"')
    sample("adx_environment_info", inventory + ',cluster="off"', "1+0x8")
    sample("adx_environment_info", inventory + ',cluster="on",label_job_id="demo"', "1+0x8")
    query = jobs["query"]["varQuery"].replace("${environment_namespace:regex}", "default")
    check(scope(query, "off"), [])
    check(scope(query, "on"), [{"labels": '{label_job_id="demo"}', "value": 1}])

    dragonfly = json.loads((DASHBOARDS / "dragonfly-cluster.json").read_text())
    ratio = next(p for p in dragonfly["panels"] if p["title"] == "Peer Traffic Ratio")
    for source, amount in (("LOCAL_PEER", 5), ("REMOTE_PEER", 3), ("BACK_TO_SOURCE", 2)):
        labels = f'job="dragonfly-metrics",namespace="df",component="seed-client",pod="seed",type="{source}"'
        sample("dragonfly_client_download_traffic", labels, f"0 0 {amount}+0x6")
    expr = scope(ratio["targets"][0]["expr"]).replace("$namespace", "df").replace("$seed_pod", "seed")
    check(expr, [{"labels": "{}", "value": 0.8}])

    fixture = {"rule_files": [], "evaluation_interval": "15s", "tests": [{"interval": "15s", "input_series": series, "promql_expr_test": checks}]}
    (output / "presentation.yaml").write_text(yaml.safe_dump(fixture, sort_keys=False))
    subprocess.run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "/bin/promtool", "-v", str(output) + ":/tests:ro", "-w", "/tests", "prom/prometheus:v3.2.1", "test", "rules", "presentation.yaml"], check=True)
    print(f"PASS: {len(checks)} real query regressions for capacity, response ratios, readiness and traffic")


if __name__ == "__main__":
    main()
