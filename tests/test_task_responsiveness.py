#!/usr/bin/env python3
"""Smoke configuration tasks and busy record reads without host service changes."""
import json
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CORE = ROOT / 'files/usr/bin/xbox-accel'
SHARE = ROOT / 'files/usr/share/xbox-accel'


def function(path, name):
    return re.search(r'^' + name + r'\(\) ([{(])\n.*?^[})]', path.read_text(), re.M | re.S).group(0)


class TaskResponsivenessTests(unittest.TestCase):
    def run_shell(self, script):
        result = subprocess.run(['sh', '-c', script], capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_apply_uses_service_start_and_quick_check(self):
        helpers = '\n'.join(function(SHARE / 'application.sh', name) for name in
                            ('verify_router', 'apply_and_verify', 'cmd_application_task'))
        for kind, expected_mode in [('apply', 'quick'), ('restart', 'quick'), ('verify', 'full')]:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                output = self.run_shell(helpers + '''
lock() { :; }
task_begin() { TASK_MEMORY_READY=1; }
task_stage() { :; }
task_event() { :; }
close_service_fds() { :; }
is_enabled() { return 0; }
validate_config() { :; }
resolver_running() { return 0; }
listeners_53() { echo dnsmasq; }
diagnostic_environment() { printf '%s' "$1" > "$TMP_DIR/mode"; echo '{}'; }
record_application_report() { :; }
application_from_report() { TASK_APPLY_STATUS=verified; return 0; }
mock_init() { echo "service:$1"; }
''' + f'''
STATE_DIR={shlex.quote(directory)}
TMP_DIR={shlex.quote(directory)}
INIT=mock_init
cmd_application_task {kind}
cat "$TMP_DIR/mode"
''')
                self.assertTrue(output.endswith(expected_mode), output)
                if kind == 'apply':
                    self.assertIn('service:start', output)
                elif kind == 'restart':
                    self.assertIn('service:restart', output)
                else:
                    self.assertEqual(output, 'full')

    def test_busy_records_return_immediately(self):
        helper = function(SHARE / 'records.sh', 'json_records')
        helper = helper.replace('    . /usr/share/libubox/jshn.sh\n', '')
        with tempfile.TemporaryDirectory() as directory:
            output = self.run_shell(helper + f'''
RUN_DIR={shlex.quote(directory)}
TMP_DIR={shlex.quote(directory)}
flock() {{ return 1; }}
json_records
''')
            self.assertEqual(output.strip(), '{"busy":true}')
            self.assertEqual(list(pathlib.Path(directory).glob('records-read.*')), [])

    def test_record_lock_wait_has_a_bound(self):
        output = self.run_shell(function(SHARE / 'records.sh', 'records_lock') + '''
flock() { return 1; }
sleep() { echo retry; }
records_lock; echo result:$?
''')
        self.assertEqual(output, 'retry\nretry\nretry\nresult:1\n')

    def test_first_measurement_starts_after_application_terminal_cleanup(self):
        body = re.search(r'^_worker\)\n(.*?)^\t;;', CORE.read_text(), re.M | re.S).group(1)
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            followup = root / 'next-worker.sh'
            followup.write_text('''#!/bin/sh
[ -f "$TEST_WORK/terminal" ] && [ ! -f "$TEST_WORK/task.pid" ] || exit 19
printf '%s\n' "$*" > "$TEST_WORK/followup"
''')
            followup.chmod(0o755)
            body = body.replace('exec /usr/bin/xbox-accel', 'exec ' + shlex.quote(str(followup)))
            self.run_shell(f'''
export TEST_WORK={shlex.quote(directory)}
TMP_DIR="$TEST_WORK"
LOG_FILE="$TEST_WORK/log"
cmd_application_task() {{
    echo $$ > "$TEST_WORK/task.pid"
    trap 'echo complete > "$TEST_WORK/terminal"; rm -f "$TEST_WORK/task.pid"' EXIT
    return 0
}}
is_enabled() {{ return 0; }}
groups_active() {{ echo cn; }}
group_result_ready() {{ return 1; }}
set -- _worker apply manual_ui previous-task
''' + body)
            self.assertEqual((root / 'terminal').read_text().strip(), 'complete')
            self.assertRegex((root / 'followup').read_text(), r'^_worker all first_run [0-9]{8}T[0-9]{6}-[0-9]+\n$')

    def task_launcher(self, directory, control_result=0, args=None):
        helper = function(CORE, 'start_task')
        # The legacy loader is inert: entering its locking wrapper is a failure.
        helper = helper.replace('\t. /lib/functions/procd.sh', '\t:')
        helper = helper.replace('\t\t. /usr/share/libubox/jshn.sh', '\t\t:')
        # Rebuild JSON from the actual typed jshn calls, including array empties.
        (pathlib.Path(directory) / 'json-fixture.py').write_text('''
import json
import pathlib
import sys
fields = pathlib.Path(sys.argv[1]).read_bytes().decode().split('\\0')[:-1]
assert len(fields) % 3 == 0
root = {}
stack = [root]
for index in range(0, len(fields), 3):
    operation, key, value = fields[index:index + 3]
    if operation == 'close':
        assert len(stack) > 1
        stack.pop()
        continue
    item = {} if operation == 'object' else [] if operation == 'array' else value == '1' if operation == 'boolean' else value
    if isinstance(stack[-1], list):
        assert key == ''
        stack[-1].append(item)
    else:
        assert key and key not in stack[-1]
        stack[-1][key] = item
    if operation in ('object', 'array'):
        stack.append(item)
assert len(stack) == 1
print(json.dumps(root))
''')
        return helper + f'''
RUN_DIR={shlex.quote(directory)}
TMP_DIR="$RUN_DIR"
printf '%s' "$PATH" > "$RUN_DIR/path"
task_running() {{ return 1; }}
flock() {{ return 0; }}
die() {{ echo "$*" >&2; exit 1; }}
say() {{ echo "$*"; }}
measurement_groups() {{ return 0; }}
group_valid() {{ return 0; }}
task_prepare() {{ TASK_ID=20261124T080000-42; TASK_MEMORY_READY=1; }}
task_snapshot() {{ printf '%s %s\\n' "$TASK_STATUS" "$TASK_CODE" > "$RUN_DIR/terminal"; }}
task_service_call() {{
    case "$1" in
    list) echo '{{}}' ;;
    set) printf '%s' "$2" > "$RUN_DIR/registration"; return {control_result} ;;
    esac
}}
ubus() {{ task_service_call "$3" "$4"; }}
procd_open_service() {{ :; }}
procd_open_instance() {{ :; }}
procd_set_param() {{ :; }}
procd_close_instance() {{ :; }}
procd_close_service() {{ echo inherited-procd-lock >&2; return 31; }}
json_init() {{ : > "$RUN_DIR/json-calls"; }}
json_add_string() {{ printf '%s\\0' string "$1" "$2" >> "$RUN_DIR/json-calls"; }}
json_add_boolean() {{ printf '%s\\0' boolean "$1" "$2" >> "$RUN_DIR/json-calls"; }}
json_add_object() {{ printf '%s\\0' object "$1" '' >> "$RUN_DIR/json-calls"; }}
json_close_object() {{ printf '%s\\0' close '' '' >> "$RUN_DIR/json-calls"; }}
json_add_array() {{ printf '%s\\0' array "$1" '' >> "$RUN_DIR/json-calls"; }}
json_close_array() {{ json_close_object; }}
json_dump() {{ {shlex.quote(sys.executable)} "$RUN_DIR/json-fixture.py" "$RUN_DIR/json-calls"; }}
start_task {shlex.join(args or ['apply', 'manual_ui'])}
'''

    def test_launch_does_not_enter_inherited_procd_shell_lock(self):
        for args in [('apply', 'manual_ui', '', ''),
                     ('adopt', 'manual "UI"\nrequest', 'ps', '20261124T080000-7')]:
            with self.subTest(args=args), tempfile.TemporaryDirectory() as directory:
                output = self.run_shell(self.task_launcher(directory, args=args))
                self.assertIn('任务已受理：20261124T080000-42', output)
                root = pathlib.Path(directory)
                self.assertEqual(json.loads((root / 'registration').read_text()), {
                    'name': 'xbox-accel-task',
                    'script': '/usr/bin/xbox-accel',
                    'instances': {'worker': {
                        'command': ['/usr/bin/xbox-accel', '_worker', args[0], args[1],
                                    '20261124T080000-42', args[2], args[3]],
                        'env': {'PATH': (root / 'path').read_text()},
                        'stderr': True,
                    }},
                })

    def test_registration_timeout_finishes_queued_record(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(['sh', '-c', self.task_launcher(directory, 7)],
                                    capture_output=True, text=True, timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual((pathlib.Path(directory) / 'terminal').read_text(),
                             'failed START_FAILED\n')
            self.assertNotIn('任务已受理', result.stdout)

    def test_control_failure_does_not_prepare_or_register_a_task(self):
        with tempfile.TemporaryDirectory() as directory:
            script = self.task_launcher(directory).replace("list) echo '{}'", 'list) return 7')
            result = subprocess.run(['sh', '-c', script], capture_output=True, text=True, timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('TASK_CONTROL_FAILED', result.stderr)
            self.assertFalse((pathlib.Path(directory) / 'registration').exists())
            self.assertFalse((pathlib.Path(directory) / 'terminal').exists())

    def test_task_control_rpc_has_short_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = pathlib.Path(directory) / 'ubus'
            executable.write_text('''#!/bin/sh
printf '%s\n' "$*"
[ "$FDS_CLOSED" = 1 ]
''')
            executable.chmod(0o755)
            output = self.run_shell(function(CORE, 'task_service_call') + f'''
PATH={shlex.quote(directory)}:"$PATH"
close_service_fds() {{ export FDS_CLOSED=1; }}
task_service_call list '{{}}'; echo result:$?
''')
            self.assertEqual(output, '-t 3 call service list {}\nresult:0\n')

    def test_cancel_escalates_a_stuck_worker_before_deleting_service(self):
        with tempfile.TemporaryDirectory() as directory:
            (pathlib.Path(directory) / 'task.pid').write_text('42\n')
            output = self.run_shell(function(CORE, 'cancel_task') + f'''
RUN_DIR={shlex.quote(directory)}
is_ancestor() {{ return 1; }}
flock() {{ return 0; }}
process_matches() {{ return 0; }}
kill_tree() {{ echo "signal:${{2:-TERM}}"; }}
sleep() {{ :; }}
task_service_call() {{ echo deleted >> "$RUN_DIR/events"; }}
cancel_task
cat "$RUN_DIR/events"
''')
            self.assertEqual(output, 'signal:TERM\nsignal:KILL\ndeleted\n')
            self.assertFalse((pathlib.Path(directory) / 'task.pid').exists())

    def test_cancel_reports_control_timeout_instead_of_success(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.run_shell(function(CORE, 'cancel_task') + f'''
RUN_DIR={shlex.quote(directory)}
is_ancestor() {{ return 1; }}
flock() {{ return 0; }}
process_matches() {{ return 1; }}
task_service_call() {{ return 7; }}
finish_cancelled_record() {{ :; }}
say() {{ echo "$*"; }}
cancel_task; echo result:$?
''')
            self.assertIn('TASK_CONTROL_FAILED', output)
            self.assertTrue(output.endswith('result:1\n'), output)

    def test_cancel_accepts_absent_service_and_finishes_record(self):
        for result in (0, 4):
            with self.subTest(result=result), tempfile.TemporaryDirectory() as directory:
                pid_file = pathlib.Path(directory) / 'task.pid'
                pid_file.write_text('42\n')
                output = self.run_shell(function(CORE, 'cancel_task') + f'''
RUN_DIR={shlex.quote(directory)}
is_ancestor() {{ return 1; }}
flock() {{ return 0; }}
process_matches() {{ return 1; }}
task_service_call() {{ return {result}; }}
finish_cancelled_record() {{ echo terminal; }}
cancel_task; echo result:$?
''')
                self.assertEqual(output, 'terminal\nresult:0\n')
                self.assertFalse(pid_file.exists())


if __name__ == '__main__':
    unittest.main()
