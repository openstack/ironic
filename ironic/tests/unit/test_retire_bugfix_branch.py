# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import mock

import testtools

from tools import retire_bugfix_branch as retire


class RetireBugfixBranchTestCase(testtools.TestCase):
    """Exercise Git safety checks against disposable local repositories."""

    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = root / 'checkout'
        self.remote = root / 'remote.git'
        self.run_git('init', '--bare', str(self.remote))
        self.run_git('init', '--initial-branch=master', str(self.repo))
        for key, value in [('user.name', 'Test Maintainer'),
                           ('user.email', 'test@example.org'),
                           ('commit.gpgsign', 'false'),
                           ('tag.gpgsign', 'false')]:
            self.local_git('config', key, value)
        self.local_git('commit', '--allow-empty', '-m', 'Initial commit')
        self.commit = self.local_git('rev-parse', 'HEAD')
        self.local_git('remote', 'add', 'gerrit', str(self.remote))
        self.local_git('branch', 'bugfix/40.0')
        self.local_git('push', 'gerrit', 'bugfix/40.0')
        self.tag = 'refs/tags/bugfix-40.0-eol'
        self.branch = 'refs/heads/bugfix/40.0'
        self.signatures = []
        # Only signing/verification are mocked: tests need no personal GPG key.
        self.patch(retire, 'git', self.fake_signing_git)
        self.patch(sys, 'stdout', io.StringIO())

    def run_git(self, *args):
        return subprocess.run(
            ['git', *args], check=True, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, 'GIT_CONFIG_NOSYSTEM': '1',
                 'GIT_CONFIG_GLOBAL': os.devnull}).stdout.strip()

    def local_git(self, *args):
        return self.run_git('-C', str(self.repo), *args)

    def fake_signing_git(self, *args):
        if args[0] == 'verify-tag':
            if args[1] not in self.signatures:
                raise subprocess.CalledProcessError(
                    1, ['git', *args], stderr='Invalid signature')
            return ''
        if args[:2] == ('tag', '-s'):
            self.local_git('tag', '-a', *args[2:])
            self.signatures.append(self.local_git('rev-parse', self.tag))
            return ''
        return self.local_git(*args)

    def refs(self):
        return retire.remote_refs(str(self.remote), 'refs/*')

    def test_dry_run_does_not_modify_refs_or_checkout(self):
        before = self.refs()
        retire.retire(str(self.remote), 'bugfix/40.0')
        self.assertEqual(before, self.refs())
        self.assertEqual('', self.local_git('tag', '--list'))
        self.assertEqual('master', self.local_git('branch', '--show-current'))

    def test_retire_preserves_dirty_checkout_and_local_branch(self):
        dirty = self.repo / 'untracked.txt'
        dirty.write_text('keep me')
        retire.retire(str(self.remote), 'bugfix/40.0', execute=True)
        refs = self.refs()
        self.assertNotIn(self.branch, refs)
        self.assertEqual(self.commit, refs[self.tag + '^{}'])
        self.assertEqual(self.commit, self.local_git(
            'rev-parse', 'refs/heads/bugfix/40.0'))
        self.assertEqual('master', self.local_git('branch', '--show-current'))
        self.assertEqual('keep me', dirty.read_text())
        # Retrying an already completed retirement is safe.
        retire.retire(str(self.remote), 'bugfix/40.0', execute=True)

    def test_existing_remote_tag(self):
        retire.git('tag', '-s', 'bugfix-40.0-eol', self.commit,
                   '-m', 'EOL bugfix/40.0')
        self.local_git('push', 'gerrit', self.tag)
        retire.retire(str(self.remote), 'bugfix/40.0', execute=True)
        self.assertNotIn(self.branch, self.refs())

    def test_existing_local_tag_after_failed_push(self):
        retire.git('tag', '-s', 'bugfix-40.0-eol', self.commit,
                   '-m', 'EOL bugfix/40.0')
        retire.retire(str(self.remote), 'bugfix/40.0', execute=True)
        self.assertNotIn(self.branch, self.refs())

    def test_unsigned_remote_tag_refused(self):
        self.local_git('tag', '-a', 'bugfix-40.0-eol', '-m', 'Unsigned')
        self.local_git('push', 'gerrit', self.tag)
        self.assertRaises(subprocess.CalledProcessError, retire.retire,
                          str(self.remote), 'bugfix/40.0', execute=True)
        self.assertIn(self.branch, self.refs())

    def test_lightweight_remote_tag_refused(self):
        self.local_git('tag', 'bugfix-40.0-eol')
        self.local_git('push', 'gerrit', self.tag)
        self.assertRaises(ValueError, retire.retire,
                          str(self.remote), 'bugfix/40.0', execute=True)
        self.assertIn(self.branch, self.refs())

    def test_mismatched_local_tag_refused(self):
        self.local_git('commit', '--allow-empty', '-m', 'Other commit')
        retire.git('tag', '-s', 'bugfix-40.0-eol', 'HEAD', '-m', 'Wrong tip')
        self.assertRaises(ValueError, retire.retire,
                          str(self.remote), 'bugfix/40.0', execute=True)
        self.assertIn(self.branch, self.refs())
        self.assertNotIn(self.tag, self.refs())

    def test_mismatched_remote_tag_refused(self):
        self.local_git('commit', '--allow-empty', '-m', 'Other commit')
        retire.git('tag', '-s', 'bugfix-40.0-eol', 'HEAD', '-m', 'Wrong tip')
        self.local_git('push', 'gerrit', self.tag)
        self.assertRaises(ValueError, retire.retire,
                          str(self.remote), 'bugfix/40.0', execute=True)
        self.assertIn(self.branch, self.refs())

    def test_concurrent_branch_update_prevents_deletion(self):
        def race(*args):
            if args[0] == 'push' and any(
                    arg.startswith('--force-with-lease') for arg in args):
                self.local_git('commit', '--allow-empty', '-m', 'New work')
                self.local_git('push', 'gerrit', f'HEAD:{self.branch}')
            return self.fake_signing_git(*args)

        with mock.patch.object(retire, 'git', autospec=True, side_effect=race):
            self.assertRaises(subprocess.CalledProcessError, retire.retire,
                              str(self.remote), 'bugfix/40.0', execute=True)
        refs = self.refs()
        self.assertNotEqual(self.commit, refs[self.branch])
        self.assertEqual(self.commit, refs[self.tag + '^{}'])

    def test_tag_push_failure_preserves_branch(self):
        def fail_push(*args):
            if args[0] == 'push':
                raise subprocess.CalledProcessError(
                    1, ['git', *args], stderr='Push failed')
            return self.fake_signing_git(*args)

        with mock.patch.object(retire, 'git', autospec=True,
                               side_effect=fail_push):
            self.assertRaises(subprocess.CalledProcessError, retire.retire,
                              str(self.remote), 'bugfix/40.0', execute=True)
        self.assertIn(self.branch, self.refs())

    def test_missing_branch_refused(self):
        self.assertRaises(ValueError, retire.retire,
                          str(self.remote), 'bugfix/99.0', execute=True)

    def test_remote_tag_verification_failure_preserves_branch(self):
        original = retire.remote_refs

        def hide_tag(url, *refs):
            if refs == (self.tag, self.tag + '^{}'):
                return {}
            return original(url, *refs)

        with mock.patch.object(retire, 'remote_refs', autospec=True,
                               side_effect=hide_tag):
            self.assertRaises(ValueError, retire.retire,
                              str(self.remote), 'bugfix/40.0', execute=True)
        self.assertIn(self.branch, self.refs())

    def test_signing_failure_preserves_branch(self):
        def fail_signing(*args):
            if args[:2] == ('tag', '-s'):
                raise subprocess.CalledProcessError(
                    1, ['git', *args], stderr='Signing failed')
            return self.fake_signing_git(*args)

        with mock.patch.object(retire, 'git', autospec=True,
                               side_effect=fail_signing):
            self.assertRaises(subprocess.CalledProcessError, retire.retire,
                              str(self.remote), 'bugfix/40.0', execute=True)
        self.assertIn(self.branch, self.refs())
        self.assertNotIn(self.tag, self.refs())

    def test_invalid_branch(self):
        for branch in ['master', 'stable/2026.2', 'bugfix/40.0/extra', '-x']:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertRaises(SystemExit, retire.main, [branch])

    def test_list_uses_push_destination(self):
        self.local_git('remote', 'set-url', 'gerrit', '/nonexistent-fetch-url')
        self.local_git('remote', 'set-url', '--push',
                       'gerrit', str(self.remote))
        self.assertEqual(0, retire.main(['--list']))
        self.assertIn('bugfix/40.0', sys.stdout.getvalue())

    def test_multiple_push_urls_refused(self):
        self.local_git('remote', 'set-url', '--add', '--push',
                       'gerrit', str(self.remote))
        self.local_git('remote', 'set-url', '--add', '--push',
                       'gerrit', '/another-destination')
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(1, retire.main(['bugfix/40.0', '--execute']))
        self.assertIn(self.branch, self.refs())
