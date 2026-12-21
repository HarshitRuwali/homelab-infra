"""Local regression tests. External commands are fakes; no host is contacted.

Run with: python3 -m unittest discover -s tests -v
Dependencies: Jinja2 and PyYAML (also supplied by the Ansible controller venv).
"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import shutil
import xml.etree.ElementTree as ET
import tempfile
import unittest

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("configure", ROOT / "security/install/_configure.py")
configure = importlib.util.module_from_spec(spec)
spec.loader.exec_module(configure)


class ConfigurationTests(unittest.TestCase):
    def test_wazuh_preserves_multiple_sections_and_enables_authentication(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ossec.conf"
            path.write_text('<ossec_config><auth><use_password>no</use_password></auth>'
                            '<localfile><location>journald</location></localfile></ossec_config>'
                            '<ossec_config><auth><use_password>no</use_password></auth>'
                            '<syscheck><frequency>120</frequency></syscheck></ossec_config>')
            path.chmod(0o640)
            configure.configure_wazuh(path)
            result = path.read_text()
            self.assertEqual(result.count('<use_password>yes</use_password>'), 2)
            self.assertIn('<location>journald</location>', result)
            self.assertIn('<frequency>120</frequency>', result)
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)
            configure.configure_wazuh(path)
            self.assertEqual(path.read_text(), result)

    def test_password_validation_accepts_only_one_nonempty_strong_line(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "password"
            for invalid in ('short', 'a' * 20 + '\n\n', 'a' * 20 + ' b'):
                path.write_text(invalid)
                with self.assertRaises(ValueError):
                    configure.check_password(path)
            path.write_text('a' * 32 + '\n')
            configure.check_password(path)

    def test_crowdsec_updates_server_and_local_client_without_losing_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.yaml"
            credentials = Path(directory) / "credentials.yaml"
            config.write_text('api:\n  server:\n    listen_uri: 127.0.0.1:8080\n'
                              '  client:\n    insecure_skip_verify: true\ndb_config:\n  type: sqlite\n')
            credentials.write_text('url: http://localhost:8080\nlogin: local\npassword: test-secret\n')
            configure.configure_crowdsec(config, credentials, 'https://lapi.example:8080')
            result = yaml.safe_load(config.read_text())
            client = yaml.safe_load(credentials.read_text())
            self.assertEqual(result['db_config']['type'], 'sqlite')
            self.assertEqual(result['api']['server']['listen_uri'], '0.0.0.0:8080')
            self.assertIn('cert_file', result['api']['server']['tls'])
            self.assertNotIn('insecure_skip_verify', result['api']['client'])
            self.assertEqual(client['password'], 'test-secret')
            self.assertEqual(client['url'], 'https://lapi.example:8080')
            self.assertIn('ca_cert_path', client)
            with self.assertRaises(ValueError):
                configure.configure_crowdsec(config, credentials, 'http://lapi.example:8080')


class ProvisioningTests(unittest.TestCase):
    def probe(self, kind, failure):
        source = (ROOT / 'security/provision-security-stack.sh').read_text().split('\nmain() {')[0]
        # Definitions and shell builtins only: qm and pct are always intercepted.
        fake = r'''
APPLY=1
qm() { printf '%s\n' "qm $*" >> "$REVIEW_LOG"; [[ "$1" != "$REVIEW_FAILURE" ]]; }
pct() { printf '%s\n' "pct $*" >> "$REVIEW_LOG"; [[ "$1" != "$REVIEW_FAILURE" ]]; }
'''
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / 'commands'
            env = dict(os.environ, REVIEW_LOG=str(log), REVIEW_FAILURE=failure)
            result = subprocess.run(['bash', '-c', source + fake +
                                     f'\ncreate_{kind} review 999 1 512 8 ssd trusted\n'],
                                    env=env, text=True, capture_output=True)
            return result, log.read_text()

    def test_vm_nested_failure_cleans_up_once(self):
        result, log = self.probe('vm', 'set')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(log.count('qm destroy 999 --purge'), 1)

    def test_lxc_nested_failure_cleans_up_once(self):
        result, log = self.probe('lxc', 'start')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(log.count('pct destroy 999 --purge'), 1)

    def test_create_collision_never_destroys_existing_guest(self):
        for kind in ('vm', 'lxc'):
            with self.subTest(kind=kind):
                result, log = self.probe(kind, 'create')
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('destroy', log)


class DockerUpdaterTests(unittest.TestCase):
    def probe(self, mode):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            bin_dir = directory / 'bin'
            bin_dir.mkdir()
            base = directory / 'compose.yaml'
            override = directory / 'override.yaml'
            base.write_text('services: {}')
            if mode != 'missing_override':
                override.write_text('services: {}')
            fake_docker = bin_dir / 'docker'
            fake_docker.write_text('''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ['REVIEW_LOG'], 'a') as stream:
    stream.write(json.dumps(args) + '\\n')
mode = os.environ['REVIEW_MODE']
if args[0] == 'ps':
    if mode == 'discovery_failure': sys.exit(1)
    if any('health=' in a or 'status=' in a for a in args):
        # The readiness queries: health_failure reports one unhealthy container
        # and nothing restarting, so only the unhealthy check can catch it.
        if mode == 'health_failure' and any('health=unhealthy' in a for a in args): print('test-id')
        sys.exit(0)
    print('test-id')
elif args[0] == 'inspect':
    if 'Config.Labels' in args[-1]:
        files = '' if mode == 'missing_labels' else os.environ['REVIEW_FILES']
        print('project|' + os.environ['REVIEW_DIR'] + '|' + files)
    else: print('sha256:old')
elif args[0] == 'compose':
    if 'config' in args:
        # One registry service and one locally built service, as project_services reads them.
        print(json.dumps({'services': {'web': {'image': 'nginx:1'},
                                       'app': {'image': 'app:local', 'build': {'context': '.'}}}}))
    if 'pull' in args and 'up' not in args and mode == 'pull_failure': sys.exit(1)
    if 'up' in args and mode == 'up_failure': sys.exit(1)
elif args[0] == 'image' and args[1] == 'inspect': print('1')
elif args[0] == 'image' and args[1] == 'prune': print('Total reclaimed space: 0B')
''')
            fake_docker.chmod(0o755)
            env = jinja2.Environment(undefined=jinja2.StrictUndefined)
            env.filters['ternary'] = lambda value, yes, no: yes if value else no
            # The role's own defaults, so a variable added to the role later renders here too,
            # with the test's settings on top.
            defaults = yaml.safe_load((ROOT / 'ansible/roles/docker_updates/defaults/main.yml').read_text())
            script = env.from_string((ROOT / 'ansible/roles/docker_updates/templates/fleet-docker-update.sh.j2').read_text()).render(
                **{**defaults, **dict(
                    inventory_hostname='review', update_metrics_dir=str(directory),
                    docker_update_metrics_file='result.prom', docker_update_skip_projects=[],
                    docker_update_prune=True, docker_update_health_wait_seconds=0,
                    docker_update_pull_retry_delay_seconds=0, docker_update_minor_step_images=[])})
            log = directory / 'commands'
            process_env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ['PATH'],
                               REVIEW_LOG=str(log), REVIEW_MODE=mode, REVIEW_DIR=str(directory),
                               REVIEW_FILES=f'{base},{override}')
            result = subprocess.run(['bash'], input=script, env=process_env, text=True, capture_output=True)
            commands = [json.loads(line) for line in log.read_text().splitlines()]
            metrics = (directory / 'result.prom').read_text()
            return result, commands, metrics

    def test_success_requires_all_files_and_does_not_ignore_registry_errors(self):
        result, commands, metrics = self.probe('success')
        self.assertEqual(result.returncode, 0, result.stderr)
        pull = next(c for c in commands if 'pull' in c and 'build' not in c and 'up' not in c)
        self.assertEqual(pull[-2:], ['pull', 'web'])
        self.assertNotIn('--ignore-pull-failures', pull)
        self.assertEqual(pull.count('-f'), 2)
        build = next(c for c in commands if 'build' in c)
        self.assertEqual(build[-2:], ['build', '--pull'])
        up = next(c for c in commands if 'up' in c)
        self.assertIn('--no-build', up)
        self.assertEqual(up[up.index('--pull') + 1], 'never')
        self.assertIn('fleet_docker_update_failed 0', metrics)

    def test_missing_override_or_labels_prevents_pull_and_redeployment(self):
        for mode in ('missing_override', 'missing_labels'):
            with self.subTest(mode=mode):
                result, commands, metrics = self.probe(mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(any(c[0] == 'compose' for c in commands))
                self.assertIn('fleet_docker_update_failed 1', metrics)

    def test_registry_failure_never_redeploys_or_prunes(self):
        result, commands, metrics = self.probe('pull_failure')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any('up' in c or 'build' in c or c[:2] == ['image', 'prune'] for c in commands))
        self.assertEqual(sum(1 for c in commands if 'pull' in c and c[-1] == 'web'), 2, 'one retry')
        self.assertIn('fleet_docker_update_failed 1', metrics)

    def test_discovery_and_readiness_failures_report_failure(self):
        for mode in ('discovery_failure', 'up_failure', 'health_failure'):
            with self.subTest(mode=mode):
                result, commands, metrics = self.probe(mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(any(c[:2] == ['image', 'prune'] for c in commands))
                self.assertIn('fleet_docker_update_failed 1', metrics)


@unittest.skipUnless(shutil.which('ansible-playbook'), 'Ansible controller tools not installed')
class AnsiblePolicyTests(unittest.TestCase):
    def run_ansible(self, directory, args):
        config = directory / 'ansible.cfg'
        config.write_text('[defaults]\nroles_path = ' + str(ROOT / 'ansible/roles') + '\n')
        environment = dict(os.environ, ANSIBLE_CONFIG=str(config))
        for key in ('ANSIBLE_VAULT_PASSWORD_FILE', 'ANSIBLE_VAULT_IDENTITY_LIST'):
            environment.pop(key, None)
        result = subprocess.run(['ansible-playbook'] + args, env=environment,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_opt_out_targets_removed_and_explicitly_excluded_hosts(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            inventory = directory / 'inventory.yml'
            inventory.write_text(yaml.safe_dump({'all': {'children': {
                'monitored': {'hosts': {'patched': {}, 'removed': {}, 'overlap': {}}},
                'autoupdate': {'hosts': {'patched': {}, 'overlap': {}}},
                'no_autoupdate': {'hosts': {'overlap': {}, 'explicit': {}}},
            }}}))
            output = self.run_ansible(directory, ['--list-hosts', '-i', str(inventory),
                                                   str(ROOT / 'ansible/playbooks/docker-updates.yml')])
            cleanup, install = output.split('  play #2 ')
            for name in ('removed', 'overlap', 'explicit'):
                self.assertIn('      ' + name, cleanup)
                self.assertNotIn('      ' + name, install)
            self.assertIn('      patched', install)
            self.assertNotIn('      patched', cleanup)

    def test_blacklist_regexes_resolve_to_installed_packages_and_preserve_holds(self):
        playbook = yaml.safe_load((ROOT / 'ansible/playbooks/force-updates.yml').read_text())
        resolve = next(task for task in playbook[0]['tasks']
                       if task.get('name') == 'Resolve temporary holds without changing existing pins')
        play = [{'hosts': 'localhost', 'gather_facts': False, 'vars': {
            'ansible_facts': {'packages': {'raspberrypi-kernel': [], 'raspberrypi-bootloader': [],
                                         'linux-image-rpi-v8': [], 'unrelated': []}},
            'uu_package_blacklist': ['raspberrypi-kernel', 'raspberrypi-bootloader', 'linux-image-rpi-.*'],
            'force_update_original_holds': {'stdout_lines': ['raspberrypi-kernel']},
            'force_update_respect_blacklist': True,
        }, 'tasks': [resolve, {'ansible.builtin.assert': {'that': [
            "force_update_temporary_holds == ['linux-image-rpi-v8', 'raspberrypi-bootloader']"
        ]}}]}]
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            path = directory / 'policy.yml'
            path.write_text(yaml.safe_dump(play))
            self.run_ansible(directory, ['-i', 'localhost,', str(path)])


class AgentTemplateTests(unittest.TestCase):
    def test_enrollment_verifies_manager_and_collects_journal_events(self):
        environment = jinja2.Environment(undefined=jinja2.StrictUndefined)
        template = environment.from_string((ROOT / 'ansible/roles/wazuh_agent/templates/ossec.conf.j2').read_text())
        rendered = template.render(wazuh_manager_address='manager.example',
            wazuh_manager_event_port=1514, wazuh_manager_enrollment_port=1515,
            inventory_hostname='agent', wazuh_agent_group='homelab',
            wazuh_manager_ca_path='/var/ossec/etc/manager-ca.pem',
            wazuh_enrollment_password_path='/var/ossec/etc/enrollment.pass',
            wazuh_rootcheck_enabled=True, wazuh_fim_directories=['/etc'],
            wazuh_fim_ignore=[{'type': 'path', 'value': '/etc/mtab'},
                              {'type': 'sregex', 'value': '^/etc/pve/priv/lock/|^/etc/pve/.|lrm_status$'}],
            wazuh_log_sources=[{'location': 'journald', 'log_format': 'journald'},
                               {'location': '/var/log/app&worker.log', 'log_format': 'syslog'}])
        root = ET.fromstring(rendered)
        enrollment = root.find('client/enrollment')
        self.assertEqual(enrollment.findtext('server_ca_path'), '/var/ossec/etc/manager-ca.pem')
        self.assertEqual(enrollment.findtext('authorization_pass_path'), '/var/ossec/etc/enrollment.pass')
        self.assertEqual(root.findtext('localfile/location'), 'journald')
        self.assertIn('/var/log/app&worker.log', [node.text for node in root.findall('localfile/location')])

    def test_fim_ignores_render_with_their_type(self):
        environment = jinja2.Environment(undefined=jinja2.StrictUndefined)
        template = environment.from_string((ROOT / 'ansible/roles/wazuh_agent/templates/ossec.conf.j2').read_text())
        defaults = yaml.safe_load((ROOT / 'ansible/roles/wazuh_agent/defaults/main.yml').read_text())
        rendered = template.render(wazuh_manager_address='manager.example',
            wazuh_manager_event_port=1514, wazuh_manager_enrollment_port=1515,
            inventory_hostname='agent', wazuh_agent_group='homelab',
            wazuh_manager_ca_path='/var/ossec/etc/manager-ca.pem',
            wazuh_enrollment_password_path='/var/ossec/etc/enrollment.pass',
            wazuh_rootcheck_enabled=True, wazuh_fim_directories=defaults['wazuh_fim_directories'],
            wazuh_fim_ignore=defaults['wazuh_fim_ignore'],
            wazuh_log_sources=defaults['wazuh_log_sources'])
        ignores = ET.fromstring(rendered).findall('syscheck/ignore')
        self.assertEqual(len(ignores), len(defaults['wazuh_fim_ignore']))
        by_text = {node.text: node.get('type') for node in ignores}
        # Plain paths carry no type attribute; sregex entries must say so,
        # or Wazuh compares them as exact paths and never matches.
        self.assertIsNone(by_text['/etc/mtab'])
        pve = [t for t in by_text if 'lrm_status' in t]
        self.assertEqual(len(pve), 1)
        self.assertEqual(by_text[pve[0]], 'sregex')
        # OSSEC sregex has no character classes or groups; one here would
        # silently never match.
        self.assertNotRegex(pve[0], r'[\[\]()+*?]')


class RootcheckTemplateTests(unittest.TestCase):
    def render(self, **extra):
        environment = jinja2.Environment(undefined=jinja2.StrictUndefined)
        template = environment.from_string((ROOT / 'ansible/roles/wazuh_agent/templates/ossec.conf.j2').read_text())
        values = dict(wazuh_manager_address='manager.example',
            wazuh_manager_event_port=1514, wazuh_manager_enrollment_port=1515,
            inventory_hostname='agent', wazuh_agent_group='homelab',
            wazuh_manager_ca_path='/var/ossec/etc/manager-ca.pem',
            wazuh_enrollment_password_path='/var/ossec/etc/enrollment.pass',
            wazuh_fim_directories=['/etc'], wazuh_fim_ignore=[],
            wazuh_log_sources=[{'location': 'journald', 'log_format': 'journald'}])
        values.update(extra)
        return ET.fromstring(template.render(**values)).findtext('rootcheck/disabled')

    def default_enabled(self, virtualization_type):
        defaults = yaml.safe_load((ROOT / 'ansible/roles/wazuh_agent/defaults/main.yml').read_text())
        environment = jinja2.Environment(undefined=jinja2.Undefined)
        facts = {} if virtualization_type is None else {'ansible_virtualization_type': virtualization_type}
        return environment.from_string(defaults['wazuh_rootcheck_enabled']).render(**facts)

    def test_rootcheck_follows_the_flag(self):
        self.assertEqual(self.render(wazuh_rootcheck_enabled=True), 'no')
        self.assertEqual(self.render(wazuh_rootcheck_enabled=False), 'yes')
        # -e wazuh_rootcheck_enabled=false arrives as a string.
        self.assertEqual(self.render(wazuh_rootcheck_enabled='false'), 'yes')
        self.assertEqual(self.render(wazuh_rootcheck_enabled='True'), 'no')

    def test_default_disables_rootcheck_on_lxc_only(self):
        self.assertEqual(self.default_enabled('lxc'), 'False')
        for kind in ('kvm', 'docker', 'NA', '', None):
            with self.subTest(kind=kind):
                self.assertEqual(self.default_enabled(kind), 'True')


class WazuhCleanupScriptTests(unittest.TestCase):
    def script(self, directory):
        text = (ROOT / 'security/install/configure-sec-wazuh-cleanup.sh').read_text()
        marker = "write_file /usr/local/sbin/wazuh-vd-tmp-cleanup <<'EOF'\n"
        body = text.split(marker)[1].split('\nEOF\n')[0]
        path = directory / 'cleanup.sh'
        path.write_text(body + '\n')
        return path

    def age(self, path, days):
        stamp = path.stat().st_mtime - days * 86400
        os.utime(path, (stamp, stamp))

    def run_script(self, directory, *args, **env):
        environment = dict(os.environ, TMP=str(directory / 'tmp'), ALERTS=str(directory / 'alerts'), **env)
        return subprocess.run(['bash', str(self.script(directory)), *args],
                              env=environment, text=True, capture_output=True)

    def layout(self, directory):
        alerts = directory / 'alerts' / '2026' / 'Jul'
        recent = directory / 'alerts' / '2026' / 'Nov'
        alerts.mkdir(parents=True); recent.mkdir(parents=True)
        (directory / 'tmp' / 'dl').mkdir(parents=True)
        files = {'old_json': alerts / 'ossec-alerts-01.json.gz', 'old_log': alerts / 'ossec-alerts-01.log.gz',
                 'new': recent / 'ossec-alerts-10.json.gz', 'live': directory / 'alerts' / 'alerts.json',
                 'other': alerts / 'keep.txt'}
        for path in files.values():
            path.write_text('x')
        for key in ('old_json', 'old_log', 'other'):
            self.age(files[key], 120)
        self.age(files['new'], 10)
        self.age(files['live'], 500)
        return files

    def test_prunes_only_old_alert_archives(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            files = self.layout(directory)
            result = self.run_script(directory)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(files['old_json'].exists())
            self.assertFalse(files['old_log'].exists())
            self.assertTrue(files['new'].exists())
            self.assertTrue(files['live'].exists())
            self.assertTrue(files['other'].exists())
            self.assertIn('removed 2 file(s) older than 90 days', result.stdout)

    def test_dry_run_deletes_nothing(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            files = self.layout(directory)
            result = self.run_script(directory, '--dry-run')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(all(path.exists() for path in files.values()))
            self.assertIn('would remove 2 file(s)', result.stdout)

    def test_retention_is_configurable_and_zero_keeps_everything(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            files = self.layout(directory)
            self.run_script(directory, ALERT_RETENTION_DAYS='5')
            self.assertFalse(files['new'].exists())
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            files = self.layout(directory)
            result = self.run_script(directory, ALERT_RETENTION_DAYS='0')
            self.assertTrue(files['old_json'].exists())
            self.assertIn('retention disabled', result.stdout)

    def test_rejects_bad_arguments_and_values(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.layout(directory)
            self.assertEqual(self.run_script(directory, '--bogus').returncode, 2)
            self.assertEqual(self.run_script(directory, ALERT_RETENTION_DAYS='x').returncode, 2)


class WazuhDiskSpecTests(unittest.TestCase):
    def test_wazuh_guest_disk_matches_docs(self):
        script = (ROOT / 'security/provision-security-stack.sh').read_text()
        self.assertIn('"sec-wazuh:vm:110:4:8192:40:ssd:trusted"', script)
        reference = (ROOT / 'security/docs/reference/index.md').read_text()
        self.assertIn('| `sec-wazuh` | VM | 110 | 4 | 8 GB | 40 GB |', reference)


class DownloadTests(unittest.TestCase):
    def test_failed_download_never_runs_the_next_command(self):
        source = (ROOT / 'security/install/_common.sh').read_text()
        script = source + '''
APPLY=1
curl() { return 22; }
mv() { echo SHOULD_NOT_RENAME; }
download_file https://example.invalid/script /unused
printf SHOULD_NOT_EXECUTE
'''
        result = subprocess.run(['bash'], input=script, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('SHOULD_NOT', result.stdout)


if __name__ == '__main__':
    unittest.main()
