#!/usr/bin/env python3
"""Render opt-in resource reservations through the core and umbrella charts."""
import subprocess
import unittest

from test_adx_chart import render
from test_adx_pressure import configs


class AdxOversubscriptionTest(unittest.TestCase):
    def test_disabled_policy_is_absent_even_with_configured_ratios(self):
        for umbrella in (False, True):
            for policy in (None, {"enabled": False, "cpu": 4, "memory": 2}):
                values = {"adx": {"oversubscription": policy}} if policy else {}
                if umbrella:
                    values = {"core": values}
                with self.subTest(umbrella=umbrella, policy=policy):
                    roles = configs(values, umbrella=umbrella)
                    for config in roles.values():
                        self.assertNotIn("oversubscription", config)

    def test_ratios_reach_only_api_servers_and_change_their_rollout_checksum(self):
        for umbrella in (False, True):
            baseline, _ = render(umbrella=umbrella)
            for ratios in ({"cpu": 1.4, "memory": 2, "disk": 8}, {"cpu": 1, "memory": 1, "disk": 1}):
                values = {"adx": {"oversubscription": {"enabled": True, **ratios}}}
                if umbrella:
                    values = {"core": values}
                roles = configs(values, umbrella=umbrella)
                self.assertEqual(roles["apiserver"]["oversubscription"], ratios)
                for role in ("adxlet", "coordinator", "ingress"):
                    self.assertNotIn("oversubscription", roles[role])
                updated, _ = render(values=values, umbrella=umbrella)
                def checksum(resources):
                    return next(r for r in resources if r["kind"] == "Deployment" and r["metadata"]["name"] == "akernel-adx-ingress-api")["spec"]["template"]["metadata"]["annotations"]
                self.assertNotEqual(checksum(baseline), checksum(updated))

    def test_partial_ratios_use_one_for_omitted_resources(self):
        roles = configs({"adx": {"oversubscription": {"enabled": True, "cpu": 4}}})
        self.assertEqual(roles["apiserver"]["oversubscription"], {"cpu": 4, "memory": 1, "disk": 1})

    def test_invalid_ratios_and_switch_fail_rendering(self):
        for field, value in (("cpu", 0.9), ("memory", True), ("disk", "2"), ("cpu", float("inf")), ("enabled", "false")):
            with self.subTest(field=field, value=value):
                with self.assertRaises(subprocess.CalledProcessError):
                    render(values={"adx": {"oversubscription": {"enabled": True, field: value}}})


if __name__ == "__main__":
    unittest.main()
