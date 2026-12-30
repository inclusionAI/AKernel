#!/usr/bin/env python3
"""Render opt-in resource reservations through the core and umbrella charts."""
import hashlib
import json
import subprocess
import unittest

import yaml

from test_adx_chart import render
from test_adx_pressure import configs


class AdxOversubscriptionTest(unittest.TestCase):
    def test_policy_changes_only_update_the_oversubscription_configmap(self):
        policy_key = ("ConfigMap", "akernel-adx-oversubscription")
        deployment_key = ("Deployment", "akernel-adx-ingress-api")
        config_path = "/etc/adx-oversubscription"
        policies = (
            (None, None),
            ({"enabled": False, "cpu": 8, "memory": 2}, None),
            ({"enabled": True, "cpu": 1}, {"cpu": 1, "memory": 1, "disk": 1}),
            ({"enabled": True, "cpu": 1.4, "memory": 2, "disk": 8},
             {"cpu": 1.4, "memory": 2, "disk": 8}),
            ({"enabled": True, "cpu": 4, "memory": 2, "disk": 8},
             {"cpu": 4, "memory": 2, "disk": 8}),
        )

        for umbrella in (False, True):
            baseline = None
            for policy, expected in policies:
                with self.subTest(umbrella=umbrella, policy=policy):
                    adx = {"redis": {"mode": "external", "external": {"existingSecret": "test-redis"}}}
                    if policy is not None:
                        adx["oversubscription"] = policy
                    values = {"adx": adx}
                    if umbrella:
                        values = {
                            "core": values,
                            "monitor": {"grafanaServer": {"env": {"adminPassword": "test-only"}}},
                        }
                    resources, _ = render(values=values, umbrella=umbrella)
                    objects = {(r["kind"], r["metadata"]["name"]): r for r in resources}
                    self.assertEqual(len(objects), len(resources))
                    policy_config = objects.pop(policy_key)
                    self.assertEqual(json.loads(policy_config["data"]["oversubscription.json"]),
                                     {"oversubscription": expected})

                    if baseline is None:
                        baseline = objects
                        template = baseline[deployment_key]["spec"]["template"]["spec"]
                        volume = next(v for v in template["volumes"] if v["name"] == "oversubscription")
                        self.assertEqual(volume["configMap"]["name"], policy_key[1])
                        api = next(c for c in template["containers"] if c["name"] == "ingress-api")
                        mount = next(m for m in api["volumeMounts"] if m["name"] == "oversubscription")
                        self.assertEqual(mount, {"name": "oversubscription", "mountPath": config_path,
                                                 "readOnly": True})
                        for config in configs(values, umbrella=umbrella).values():
                            self.assertNotIn("oversubscription", config)
                            self.assertNotIn("oversubscription_file", config)
                    else:
                        changed = {key for key in objects.keys() | baseline.keys()
                                   if objects.get(key) != baseline.get(key)}
                        self.assertEqual(changed, set())

    def test_replacement_pods_can_read_their_config_during_upgrade(self):
        # The old ReplicaSet mounts this key from the updated ConfigMap.
        legacy_key = "ingress-api.yaml"
        for umbrella in (False, True):
            for enabled in (False, True):
                with self.subTest(umbrella=umbrella, enabled=enabled):
                    values = {"adx": {"oversubscription": {"enabled": enabled, "cpu": 4}}}
                    if umbrella:
                        values = {"core": values}
                    resources, _ = render(values=values, umbrella=umbrella)
                    objects = {(r["kind"], r["metadata"]["name"]): r for r in resources}
                    data = objects[("ConfigMap", "akernel-adx-config")]["data"]
                    legacy = yaml.safe_load(data[legacy_key])["services"][0]["config"]
                    self.assertNotIn("oversubscription_file", legacy)

                    pod = objects[("Deployment", "akernel-adx-ingress-api")]["spec"]["template"]
                    api = pod["spec"]["containers"][0]
                    mount = next(m for m in api["volumeMounts"] if m["name"] == "config")
                    active_key = mount["subPath"]
                    self.assertNotEqual(active_key, legacy_key)
                    active = yaml.safe_load(data[active_key])["services"][0]["config"]
                    policy_mount = next(m for m in api["volumeMounts"] if m["name"] == "oversubscription")
                    policy_volume = next(v for v in pod["spec"]["volumes"] if v["name"] == "oversubscription")
                    policy_filename = active["oversubscription_file"].removeprefix(policy_mount["mountPath"] + "/")
                    self.assertNotIn("subPath", policy_mount)
                    self.assertIn(policy_filename, objects[("ConfigMap", policy_volume["configMap"]["name"])]["data"])
                    self.assertEqual(pod["metadata"]["annotations"]["checksum/adx-config"],
                                     hashlib.sha256(data[active_key].encode()).hexdigest())

    def test_invalid_ratios_and_switch_fail_rendering(self):
        for field, value in (("cpu", 0.9), ("memory", True), ("disk", "2"), ("cpu", float("inf")), ("enabled", "false")):
            with self.subTest(field=field, value=value):
                with self.assertRaises(subprocess.CalledProcessError):
                    render(values={"adx": {"oversubscription": {"enabled": True, field: value}}})


if __name__ == "__main__":
    unittest.main()
