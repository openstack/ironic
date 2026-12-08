# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

import os
import subprocess
import sys
import textwrap

from oslotest import base


class CommandInitTestCase(base.BaseTestCase):

    def _run_command_import(self, code, stack_size=None):
        # Use a fresh interpreter: the test runner may have already imported
        # drivers and their dependencies, hiding imports in service threads.
        env = os.environ.copy()
        env.pop('IRONIC_THREAD_STACK_SIZE', None)
        if stack_size is not None:
            env['IRONIC_THREAD_STACK_SIZE'] = str(stack_size)
        result = subprocess.run(
            [sys.executable, '-c', textwrap.dedent(code)],
            env=env, capture_output=True, text=True, timeout=30,
            check=False)
        self.assertEqual(0, result.returncode, result.stderr)
        return result.stdout.strip()

    def test_default_stack_size(self):
        output = self._run_command_import("""
            import threading
            import ironic.command
            print(threading.stack_size())
        """)
        self.assertEqual('262144', output)

    def test_override_stack_size(self):
        output = self._run_command_import("""
            import threading
            import ironic.command
            print(threading.stack_size())
        """, stack_size=2097152)
        self.assertEqual('2097152', output)

    def test_platform_default_stack_size(self):
        output = self._run_command_import("""
            import threading
            import ironic.command
            print(threading.stack_size())
        """, stack_size=0)
        self.assertEqual('0', output)

    def test_driver_import_in_native_thread(self):
        self._run_command_import("""
            import importlib
            import threading
            import ironic.command
            from ironic import objects

            # Match service startup before loading drivers in worker threads.
            objects.register_all()

            errors = []
            threading.excepthook = lambda args: errors.append(args.exc_value)
            thread = threading.Thread(
                target=importlib.import_module, args=('ironic.drivers.drac',))
            thread.start()
            thread.join()
            if errors:
                raise errors[0]
        """)
