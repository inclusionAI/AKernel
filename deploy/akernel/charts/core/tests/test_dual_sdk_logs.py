"""Deployment contracts for one shared native/E2B pool and durable application logs."""
import json
import copy
import hashlib
from pathlib import Path
import subprocess
import tomllib
import unittest

import yaml

CHART = Path(__file__).resolve().parents[1]
E2B = {
    'adx': {'tls': {'existingSecret': 'existing-tls'}, 'e2b': {
        'enabled': True, 'domain': 'sandbox.example.com', 'envdVersion': '0.9.0',
        'envdSha256': 'a' * 64, 'envdIngressSources': ['10.88.0.1']}},
    'node': {'applicationLogs': {'enabled': True}, 'hostDiskPath': '/home/akernel/runtime-v5'},
}


def render(values, chart=CHART):
    result = subprocess.run(['helm', 'template', 'akernel', str(chart), '-n', 'akernel',
                             '-f', '-'], input=yaml.safe_dump(values), text=True,
                            capture_output=True)
    if result.returncode:
        raise ValueError(result.stderr)
    return {(x['kind'], x['metadata']['name']): x for x in yaml.safe_load_all(result.stdout) if x}


class HostPathRootTests(unittest.TestCase):
    root = dict(path='/mnt/workload-logs', source='/dev/mapper/workload',
                fsType='xfs', fsRoot='/storage')

    def test_storage_is_mounted_once_and_only_sandboxd_prepares_children(self):
        values = {'node': {'hostPathRoots': [self.root]},
                  'adx': {'allowedHostPaths': [self.root['path'] + '/tenant']}}
        for chart, settings in ((CHART, values), (CHART.parents[1], {'core': values})):
            with self.subTest(chart=chart.name):
                result = render(settings, chart)
                pod = result['DaemonSet', 'akernel-node']['spec']['template']['spec']
                volumes = {v['name']: v for v in pod['volumes']}
                self.assertEqual(volumes['host-path-root-0']['hostPath'],
                                 {'path': self.root['path'], 'type': 'Directory'})
                worker = next(c for c in pod['containers'] if c['name'] == 'akernel-node')
                self.assertIn({'name': 'host-path-root-0', 'mountPath': self.root['path']},
                              worker['volumeMounts'])
                self.assertNotIn('host-path-root-0', json.dumps(pod['initContainers']))
                config = result['ConfigMap', 'akernel-node-config']['data']
                self.assertNotIn('prepare-application-logs.py', config)
                self.assertNotIn(self.root['path'], config['config.json'])
                self.assertNotIn('/app/logs', config['config.json'])
                plugin = tomllib.loads(config['sandboxd_config.toml'])['plugin']
                self.assertEqual(plugin['host_path_roots'], [
                    dict(path=self.root['path'], source=self.root['source'], fs_type='xfs', fs_root='/storage')])
                self.assertEqual(self.allowed_paths(result), values['adx']['allowedHostPaths'])

    @staticmethod
    def allowed_paths(result):
        configs = result['ConfigMap', 'akernel-adx-config']['data']
        services = yaml.safe_load(configs['ingress-api.yaml'])['services']
        return next(s for s in services if s['id'] == 'apiserver')['config'].get('allowed_host_paths')

    def test_no_automatic_authorization_or_change_to_unconfigured_nodes(self):
        default = render({})
        self.assertIsNone(self.allowed_paths(default))
        self.assertNotIn('host_path_roots', default['ConfigMap', 'akernel-node-config']['data']['sandboxd_config.toml'])
        self.assertEqual(self.allowed_paths(render({'adx': {'allowedHostPaths': []}})), [])
        self.assertEqual(self.allowed_paths(render({'node': {'hostPathRoots': [self.root]}})), [])
        legacy = render(E2B)['ConfigMap', 'akernel-node-config']['data']
        self.assertIn('prepare-node-directories.py', legacy)
        self.assertIn('prepare-application-logs.py', legacy)

    def test_legacy_logs_migrate_via_a_separate_worker_mount(self):
        root = dict(self.root, fsRoot='/shared/app-logs')
        node = {'hostPathRoots': [root], 'applicationLogs': {'enabled': True}}
        for path in ('/home/akernel/shared/app-logs', '/app/logs'):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'overlap'):
                render({'node': dict(node, hostPathRoots=[dict(root, path=path)])})

        for legacy in (True, False):
            with self.subTest(legacy=legacy):
                node['applicationLogs']['enabled'] = legacy
                paths = ['/mnt/workload-logs/payments']
                result = render({'node': node, 'adx': {'allowedHostPaths': paths}})
                config = result['ConfigMap', 'akernel-node-config']['data']
                plugin = tomllib.loads(config['sandboxd_config.toml'])['plugin']
                self.assertEqual(plugin['host_path_roots'][0]['fs_root'], '/shared/app-logs')
                self.assertEqual(self.allowed_paths(result), paths)
                self.assertEqual('prepare-application-logs.py' in config, legacy)
                self.assertEqual('/app/logs' in config['config.json'], legacy)

    def test_incomplete_invalid_and_overlapping_roots_are_rejected(self):
        for value in [dict(self.root, source=''), dict(self.root, fsType=''),
                      *(dict(self.root, path=p) for p in ('/', 'relative', '/mnt/../bad', '/home/akernel/state',
                                                           self.root['path'], self.root['path'] + '/sub'))]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                render({'node': {'hostPathRoots': [self.root, value]}})

    def assert_rejected(self, values, message):
        for chart, settings in ((CHART, values), (CHART.parents[1], {'core': values})):
            with self.subTest(chart=chart.name), self.assertRaisesRegex(ValueError, message):
                render(settings, chart)

    def test_roots_cannot_overlap_active_worker_mounts(self):
        node = {
            'applicationLogs': {'enabled': True, 'legacyMountPath': '/home/akernel/old-logs'},
            'runtimeRootfsPin': {'enabled': True, 'sourceImage': 'example.test/pin@sha256:' + 'a' * 64,
                                 'sha256': 'b' * 64, 'execdSha256': 'c' * 64},
        }
        values = {'node': node, 'monitoring': {'lokiEndpoint': 'http://loki:3100'},
                  'adx': {'checkpointStorage': {'kind': 'distributed_fs', 'hostPath': '/srv/shared'}}}
        pod = render(values)['DaemonSet', 'akernel-node']['spec']['template']['spec']
        worker = next(c for c in pod['containers'] if c['name'] == 'akernel-node')
        paths = {m['mountPath'] for m in worker['volumeMounts']}
        self.assertTrue({'/dev/shm', '/etc/otel-collector'} <= paths)
        for path in sorted(paths | {'/dev', '/dev/shm/child'}):
            with self.subTest(path=path):
                roots = [dict(self.root, path=path)]
                self.assert_rejected(dict(values, node=dict(node, hostPathRoots=roots)), 'overlap')

    def test_inactive_mounts_and_similar_prefixes_do_not_reserve_paths(self):
        paths = ['/dev/shm-extra', '/etc/otel-collector', '/app/logs', '/mnt/akernel-shared',
                 '/opt/akernel/runtime/akernel-runtime-rootfs.img']
        roots = [dict(self.root, path=path) for path in paths]
        render({'node': {'hostPathRoots': roots}})

    def test_fs_root_defaults_only_when_omitted(self):
        for fields in ({}, {'fsRoot': '/'}, {'fsRoot': '/shared/app-logs'}):
            with self.subTest(fields=fields):
                root = dict(path='/mnt/logs', source='/dev/mapper/logs', fsType='xfs', **fields)
                result = render({'node': {'hostPathRoots': [root]}})
                config = result['ConfigMap', 'akernel-node-config']['data']
                plugin = tomllib.loads(config['sandboxd_config.toml'])['plugin']
                self.assertEqual(plugin['host_path_roots'][0]['fs_root'], fields.get('fsRoot', '/'))

    def test_invalid_paths_fail_at_the_indexed_field(self):
        for path in ('', 'shared/app-logs', '/shared/app-logs/', '/a//b', '/a/./b', '/a/../b',
                     '/a\tb', '/a\x85b', False, 0, None):
            with self.subTest(path=path):
                root = dict(self.root, fsRoot=path)
                self.assert_rejected({'node': {'hostPathRoots': [root]}}, r'node\.hostPathRoots\[0\]\.fsRoot')
                self.assert_rejected({'adx': {'allowedHostPaths': ['/mnt/valid', path]}},
                                     r'adx\.allowedHostPaths\[1\]')

    def test_allowlist_preserves_special_values_and_requires_a_list(self):
        paths = ['*', '/', '/mnt/workload-logs/team']
        self.assertEqual(self.allowed_paths(render({'adx': {'allowedHostPaths': paths}})), paths)
        for invalid in (False, 0, '', {}, None, '/mnt/logs'):
            with self.subTest(invalid=invalid):
                self.assert_rejected({'adx': {'allowedHostPaths': invalid}}, 'allowedHostPaths must be a list')


class DualSDKLogsTests(unittest.TestCase):
    def test_shared_control_and_worker_pool_and_matching_profiles(self):
        objects = render(E2B)
        self.assertEqual(sum(k[0] == 'Deployment' for k in objects), 2)
        self.assertEqual(sum(k[0] == 'DaemonSet' for k in objects), 1)
        configs = objects['ConfigMap', 'akernel-adx-config']['data']
        ingress, node = (yaml.safe_load(configs[n]) for n in ['ingress-api.yaml', 'node.yaml'])
        self.assertEqual(ingress['runtime_profile'], node['runtime_profile'])
        self.assertEqual(ingress['runtime_profile']['env']['ADX_ENVD_SHA256'], 'a' * 64)
        profile = node['runtime_profile']
        self.assertEqual(profile['bootstrap']['type'], 'bind')
        self.assertEqual(profile['bootstrap']['root'], '/opt/adx/runtime/execd')
        self.assertEqual(profile['bootstrap']['entrypoint'], ['/__adx_init/adx-init'])
        self.assertEqual(profile['env']['ADX_ENVD_PATH'], '/__adx/usr/local/bin/envd')
        services = {x['id']: x for x in ingress['services']}
        self.assertEqual(services['apiserver']['config']['e2b']['envdIngressSources'], ['10.88.0.1'])
        routes = services['ingress']['env']['ADX_DATA_PLANE_INGRESS_CONTROL_PLANE_ROUTES']
        for route in ['prefix:/api/environment', 'prefix:/v2/sandboxes', 'prefix:/sandboxes',
                      'prefix:/templates', 'prefix:/v3/templates', 'prefix:/api-keys']:
            self.assertIn(route, routes)

    def test_e2b_erofs_keeps_separate_bootstrap_for_older_archives(self):
        values = copy.deepcopy(E2B)
        values['adx']['bootstrapMode'] = 'erofs'
        configs = render(values)['ConfigMap', 'akernel-adx-config']['data']
        for role in ('ingress-api.yaml', 'node.yaml'):
            profile = yaml.safe_load(configs[role])['runtime_profile']
            self.assertEqual(profile['bootstrap']['type'], 'erofs')
            self.assertEqual(profile['bootstrap']['root'], '/opt/adx/current/runtime/adx-bootstrap.img')
            self.assertNotEqual(profile['rootfs']['path'], profile['bootstrap']['root'])
            self.assertEqual(profile['env']['ADX_ENVD_PATH'], '/__adx/usr/local/bin/envd')

    def test_http_is_opt_in_and_only_changes_ingress_role(self):
        baseline = render(E2B)
        values = copy.deepcopy(E2B)
        values['adx']['e2b']['allowHttp'] = True
        enabled = render(values)
        key = 'ADX_DATA_PLANE_INGRESS_E2B_ALLOW_HTTP'
        before = baseline['ConfigMap', 'akernel-adx-config']['data']
        after = enabled['ConfigMap', 'akernel-adx-config']['data']
        self.assertNotIn(key, before['ingress-api.yaml'])
        env = yaml.safe_load(after['ingress-api.yaml'])['services'][1]['env']
        self.assertEqual(env[key], 'true')
        for role, kind, name in [('node.yaml', 'DaemonSet', 'akernel-node'),
                                  ('coordinator.yaml', 'Deployment', 'akernel-adx-coordinator')]:
            self.assertEqual(before[role], after[role])
            self.assertEqual(baseline[kind, name]['spec']['template'],
                             enabled[kind, name]['spec']['template'])
        self.assertEqual(yaml.safe_load(before['ingress-api.yaml'])['runtime_profile'],
                         yaml.safe_load(after['ingress-api.yaml'])['runtime_profile'])
        self.assertNotEqual(baseline['Deployment', 'akernel-adx-ingress-api']['spec']['template'],
                            enabled['Deployment', 'akernel-adx-ingress-api']['spec']['template'])

    def test_explicit_legacy_pin_fails_closed_when_role_configuration_changes(self):
        values = copy.deepcopy(E2B)
        config = render(values)['ConfigMap', 'akernel-adx-config']['data']['node.yaml']
        values['adx']['configChecksumMigration'] = {'node': {
            'configSha256': hashlib.sha256(config.encode()).hexdigest(),
            'legacyChecksum': 'b' * 64}}
        node = render(values)['DaemonSet', 'akernel-node']
        self.assertEqual(node['spec']['template']['metadata']['annotations']['checksum/adx-config'], 'b' * 64)
        values['adx']['node'] = {'reportIntervalSeconds': 10}
        with self.assertRaises(ValueError):render(values)
        del values['adx']['configChecksumMigration']
        self.assertNotEqual(render(values)['DaemonSet', 'akernel-node']['spec']['template']['metadata']['annotations']['checksum/adx-config'], 'b' * 64)

    def test_http_requires_e2b_and_boolean_configuration(self):
        for value in [True, 'false', 'true']:
            with self.subTest(value=value), self.assertRaises(ValueError):
                render({'adx': {'e2b': {'allowHttp': value}}})

    def test_ingress_canary_readiness_hold_does_not_change_other_roles(self):
        values = copy.deepcopy(E2B)
        values['adx']['ingressApi'] = {'minReadySeconds': 3600, 'progressDeadlineSeconds': 3660, 'replicas': 3}
        objects = render(values)
        ingress = objects['Deployment', 'akernel-adx-ingress-api']['spec']
        self.assertEqual(ingress['minReadySeconds'], 3600)
        self.assertEqual(ingress['progressDeadlineSeconds'], 3660)
        self.assertEqual(ingress['strategy']['rollingUpdate'], {'maxSurge': 0, 'maxUnavailable': 1})
        self.assertNotIn('minReadySeconds', objects['Deployment', 'akernel-adx-coordinator']['spec'])

    def test_canary_requires_a_longer_progress_deadline(self):
        with self.assertRaises(ValueError):
            render({'adx': {'ingressApi': {'minReadySeconds': 3600}}})

    def test_separate_ingress_image_keeps_worker_and_coordinator_pins(self):
        values = copy.deepcopy(E2B)
        values['image'] = {'repository': 'base.example/runtime', 'digest': 'sha256:' + '1' * 64}
        values['coordinator'] = {'image': {'repository': 'base.example/control', 'digest': 'sha256:' + '2' * 64}}
        values['adx']['ingressApi'] = {'image': {'repository': 'base.example/ingress', 'digest': 'sha256:' + '3' * 64}}
        objects = render(values)
        for kind, name, repository, digest in [
                ('DaemonSet', 'akernel-node', 'runtime', '1'),
                ('Deployment', 'akernel-adx-coordinator', 'control', '2'),
                ('Deployment', 'akernel-adx-ingress-api', 'ingress', '3')]:
            pod = objects[kind, name]['spec']['template']['spec']
            for container in pod['containers']:
                self.assertEqual(container['image'], 'base.example/' + repository + '@sha256:' + digest * 64)

    def test_log_mount_is_independent_and_all_initializers_have_guarded_inputs(self):
        objects = render(E2B)
        pod = objects['DaemonSet', 'akernel-node']['spec']['template']['spec']
        logs = next(x for x in pod['volumes'] if x['name'] == 'application-logs-disk')
        self.assertEqual(logs['hostPath'], {'path': '/home/akernel', 'type': 'Directory'})
        prepare = next(x for x in pod['initContainers'] if x['name'] == 'prepare-application-logs')
        self.assertIn('application-logs-host-root', {x['name'] for x in prepare['volumeMounts']})
        main = next(x for x in pod['containers'] if x['name'] == 'akernel-node')
        mount = next(x for x in main['volumeMounts'] if x['mountPath'] == '/app/logs')
        self.assertEqual(mount['name'], 'application-logs-disk')
        self.assertEqual(mount['subPath'], 'shared/app-logs')
        oci = json.loads(objects['ConfigMap', 'akernel-node-config']['data']['config.json'])
        self.assertEqual([x for x in oci['mounts'] if x['destination'] == '/app/logs'][0]['source'], '/app/logs')
        self.assertNotIn('registry_auths.json', str(prepare))

    def test_untrusted_relay_or_missing_artifacts_are_rejected(self):
        for source in ['0.0.0.0', '10.88.0.0/16', '*', '224.0.0.1', 'hostname']:
            values = json.loads(json.dumps(E2B));values['adx']['e2b']['envdIngressSources'] = [source]
            with self.subTest(source=source), self.assertRaises(ValueError):render(values)
        values = json.loads(json.dumps(E2B));values['adx']['e2b']['envdSha256'] = ''
        with self.assertRaises(ValueError):render(values)

    def test_rollback_can_preserve_log_data_without_changing_old_guest_mount_layout(self):
        values = {'adx': {'tls': {'existingSecret': 'tls'}}, 'node': {
            'applicationLogs': {'enabled': True, 'mountInSandbox': False}}}
        objects = render(values)
        oci = json.loads(objects['ConfigMap', 'akernel-node-config']['data']['config.json'])
        self.assertFalse(any(x['destination'] == '/app/logs' for x in oci.get('mounts', [])))
        main = objects['DaemonSet', 'akernel-node']['spec']['template']['spec']['containers'][0]
        self.assertIn('/app/logs', {x['mountPath'] for x in main['volumeMounts']})

    def test_live_registry_credentials_are_preserved_by_default(self):
        values = yaml.safe_load((CHART/'values.yaml').read_text())
        self.assertTrue(values['node']['secret']['preserveExisting'])
        template = (CHART/'templates/node/secrets.yaml').read_text()
        self.assertIn('lookup "v1" "Secret" .Release.Namespace "akernel-secrets"', template)
        self.assertIn('$existing.data', template)

    def test_default_native_does_not_mount_logs_or_activate_envd(self):
        objects = render({'adx': {'tls': {'existingSecret': 'existing-tls'}}})
        self.assertNotIn('ADX_ENVD_PATH', objects['ConfigMap', 'akernel-adx-config']['data']['node.yaml'])
        pod = objects['DaemonSet', 'akernel-node']['spec']['template']['spec']
        self.assertNotIn('application-logs-disk', {x['name'] for x in pod['volumes']})


if __name__ == '__main__':
    unittest.main()
