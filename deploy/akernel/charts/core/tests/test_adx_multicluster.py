"""Identity and display contracts for shared ADX observability backends."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[5]
MONITOR = ROOT / "deploy/akernel/charts/monitor"


class MultiClusterTest(unittest.TestCase):
    def test_cluster_and_environment_scope(self) -> None:
        for path in (MONITOR / "dashboards").glob("*.json"):
            if path.stem in ("dragonfly-cluster", "akernel-node-resources"):
                continue
            model = json.loads(path.read_text())
            variables = {v["name"]: v for v in model["templating"]["list"]}
            for key in ("cluster", "adx_env"):
                self.assertFalse(variables[key]["multi"])
                self.assertFalse(variables[key]["includeAll"])
            self.assertIn('cluster="$cluster"', variables["adx_env"]["query"])
            for section in model["panels"]:
                for panel in section.get("panels", [section]):
                    for target in panel.get("targets", []):
                        expr = target["expr"]
                        with self.subTest(path=path, panel=panel["title"]):
                            if "kubelet_volume_stats_" in expr:
                                self.assertIn("$pvc_namespace", expr)
                                continue
                            self.assertIn('cluster="$cluster"', expr)
                            self.assertIn('adx_env="$adx_env"', expr)
                            for join in re.findall(r"\bon\s*\(([^)]*)\)", expr):
                                labels = set(map(str.strip, join.split(",")))
                                if labels & {"node_id", "environment_id", "process_pid", "instance"}:
                                    self.assertTrue({"cluster", "adx_env"} <= labels, expr)

    def test_detail_requires_exact_id_and_fresh_samples(self) -> None:
        model = json.loads((MONITOR / "dashboards/akernel-sandbox-detail.json").read_text())
        selector = next(v for v in model["templating"]["list"] if v["name"] == "environment_id")
        self.assertEqual(selector["type"], "query")
        self.assertFalse(selector["multi"] or selector["includeAll"])
        self.assertEqual(selector["refresh"], 2)
        self.assertIn('adx_environment_info{cluster="$cluster",adx_env="$adx_env"', selector["query"])
        for panel in model["panels"]:
            for target in panel["targets"]:
                expr = target["expr"]
                self.assertIn('environment_id=${environment_id:doublequote}', expr)
                self.assertIn('environment_id!=""', expr)
                if panel["type"] != "table":
                    self.assertIn("adx_environment_stats_age_seconds", expr)
                    self.assertIn('state="Running"', expr)

    def test_loki_cluster_is_queryable(self) -> None:
        config = yaml.safe_load((MONITOR / "files/loki/local-config.yaml").read_text())
        attrs = config["limits_config"]["otlp_config"]["resource_attributes"]["attributes_config"]
        self.assertIn("cluster", next(a["attributes"] for a in attrs if a["action"] == "index_label"))

if __name__ == "__main__":
    unittest.main()
