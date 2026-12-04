"""Identity and display contracts for shared ADX observability backends."""
from __future__ import annotations

import json
import re
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yaml

ROOT = Path(__file__).resolve().parents[5]
MONITOR = ROOT / "deploy/akernel/charts/monitor"


class MultiClusterTest(unittest.TestCase):
    def test_dashboard_queries_and_navigation_preserve_cluster(self) -> None:
        paths = list((MONITOR / "dashboards").glob("adx-*.json"))
        paths.append(MONITOR / "dashboards/sandbox-lifecycle-dashboard.json")
        for path in paths:
            dashboard = json.loads(path.read_text())
            variables = {v["name"]: v for v in dashboard["templating"]["list"]}
            uses_fallback = path.name in ("adx-schedule.json", "adx-process-resources.json")
            cluster_selector = 'cluster=~"$cluster"'
            if uses_fallback:
                cluster_selector = (
                    r'cluster=~"(?:$cluster)|(?:^(?:$cluster)^\\Q${scaling_cluster_fallback:percentencode}\\E)",'
                    'cluster=~"(?:.+)|(?:^${scaling_cluster_fallback:percentencode}^)"'
                )
            with self.subTest(dashboard=path.name):
                self.assertIn("cluster", variables)
                environment_query = variables["adx_env"]["query"]
                if isinstance(environment_query, dict):
                    environment_query = environment_query["query"]
                self.assertIn(cluster_selector, environment_query)
            panels = [p for item in dashboard["panels"] for p in item.get("panels", [item])]
            for panel in panels:
                for target in panel.get("targets", []):
                    query = target.get("expr", target.get("query", ""))
                    if "$adx_env" not in query:
                        continue
                    with self.subTest(dashboard=path.name, panel=panel["title"], query=query):
                        if target.get("queryType") == "traceql":
                            self.assertIn('resource.cluster = "${cluster:raw}"', query)
                            self.assertIn('"${cluster:raw}" = "..*"', query)
                        else:
                            self.assertIn(cluster_selector, query)
                        for labels in re.findall(r'\bon\s*\(([^)]*)\)', query):
                            self.assertIn("cluster", {label.strip() for label in labels.split(",")})
                        for labels in re.findall(r'\bby\s*\(([^)]*)\)', query):
                            if any(k in labels for k in ("environment_id", "node_id", "adx_env")):
                                self.assertIn("cluster", labels)
                        if "node_key" in query:
                            self.assertIn('"node_key", "/", "cluster", "adx_env", "node_id"', query)
            for link in dashboard.get("links", []):
                if "/explore?" in link.get("url", ""):
                    panes = json.loads(parse_qs(urlparse(link["url"]).query)["panes"][0])
                    for pane in panes.values():
                        query = pane["queries"][0]["query"]
                        self.assertIn('resource.cluster = "${cluster:percentencode}"', query)
                        if path.name == "adx-schedule.json":
                            self.assertEqual(query.count("resource.cluster"), 2)
                            self.assertIn('"${cluster:queryparam}" != "var-cluster=$__all"', query)
                            self.assertIn('"${cluster:percentencode}" = ""'
                                          ' && "${scaling_cluster_fallback:percentencode}" != ""'
                                          ' && resource.cluster = "${scaling_cluster_fallback:percentencode}"', query)
                            self.assertIn('"${cluster:queryparam}" = "var-cluster=$__all"'
                                          ' && "${scaling_cluster_guard:percentencode}" = ""', query)
                        else:
                            self.assertEqual(query.count("resource.cluster"), 1)
                            self.assertIn('"${cluster:percentencode}" = "..*"', query)
                elif link.get("url", "").startswith("/d/") and not link.get("includeVars"):
                    self.assertIn("${cluster:queryparam}", link["url"])
                    self.assertIn("${adx_env:queryparam}", link["url"])

    def test_loki_cluster_is_queryable(self) -> None:
        config = yaml.safe_load((MONITOR / "files/loki/local-config.yaml").read_text())
        attrs = config["limits_config"]["otlp_config"]["resource_attributes"]["attributes_config"]
        self.assertIn("cluster", next(a["attributes"] for a in attrs if a["action"] == "index_label"))

    def test_statistics_started_at_converts_seconds_for_grafana(self) -> None:
        dashboard = json.loads((MONITOR / "dashboards/adx-sandbox-lifecycle.json").read_text())
        panel = next(p for p in dashboard["panels"] if p["title"] == "Statistics Started At")
        self.assertEqual(panel["fieldConfig"]["defaults"]["unit"], "dateTimeAsIso")
        self.assertRegex(panel["targets"][0]["expr"], r'adx_observability_started_timestamp_seconds\{[^}]+\}\s*\*\s*1000$')
        # Grafana interprets this unit as milliseconds since the Unix epoch.
        milliseconds = 1793059200 * 1000
        self.assertEqual(datetime.fromtimestamp(milliseconds / 1000, timezone.utc).isoformat(),
                         "2026-10-27T00:00:00+00:00")


if __name__ == "__main__":
    unittest.main()
