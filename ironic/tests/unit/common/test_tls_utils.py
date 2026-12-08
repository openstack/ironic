#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

import os
import shutil
import ssl
import tempfile
from unittest import mock

from ironic.common import tls_utils
from ironic.tests import base


class TLSVersionMapTestCase(base.TestCase):

    def test_contains_tls_1_2(self):
        self.assertEqual(ssl.TLSVersion.TLSv1_2,
                         tls_utils.TLS_VERSION_MAP['1.2'])

    def test_contains_tls_1_3(self):
        self.assertEqual(ssl.TLSVersion.TLSv1_3,
                         tls_utils.TLS_VERSION_MAP['1.3'])

    def test_only_expected_entries(self):
        self.assertEqual({'1.2', '1.3'},
                         set(tls_utils.TLS_VERSION_MAP))


class TLSHTTPAdapterTestCase(base.TestCase):

    @mock.patch('requests.adapters.HTTPAdapter.init_poolmanager',
                autospec=True)
    def test_init_poolmanager_passes_ssl_context(self, mock_init):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        adapter = tls_utils.TLSHTTPAdapter(ssl_context=ctx)
        # Reset because __init__ calls init_poolmanager internally
        mock_init.reset_mock()
        adapter.init_poolmanager(1, 2, block=False)
        mock_init.assert_called_once_with(
            adapter, 1, 2, block=False, ssl_context=ctx)

    @mock.patch('requests.adapters.HTTPAdapter.init_poolmanager',
                autospec=True)
    def test_init_poolmanager_no_context(self, mock_init):
        adapter = tls_utils.TLSHTTPAdapter()
        # Reset because __init__ calls init_poolmanager internally
        mock_init.reset_mock()
        adapter.init_poolmanager(1, 2, block=False)
        mock_init.assert_called_once_with(
            adapter, 1, 2, block=False)


class BuildSSLContextTestCase(base.TestCase):

    def test_returns_none_when_no_options(self):
        self.assertIsNone(tls_utils.build_ssl_context())

    def test_returns_none_with_empty_strings(self):
        self.assertIsNone(
            tls_utils.build_ssl_context(
                tls_minimum_version='', tls_ciphers=''))

    def test_sets_minimum_version_1_2(self):
        ctx = tls_utils.build_ssl_context(tls_minimum_version='1.2')
        self.assertIsNotNone(ctx)
        self.assertEqual(ssl.TLSVersion.TLSv1_2,
                         ctx.minimum_version)

    def test_sets_minimum_version_1_3(self):
        ctx = tls_utils.build_ssl_context(tls_minimum_version='1.3')
        self.assertIsNotNone(ctx)
        self.assertEqual(ssl.TLSVersion.TLSv1_3,
                         ctx.minimum_version)

    @mock.patch.object(ssl.SSLContext, 'set_ciphers',
                       autospec=True)
    def test_sets_ciphers(self, mock_set):
        ctx = tls_utils.build_ssl_context(
            tls_ciphers='ECDHE+AESGCM')
        self.assertIsNotNone(ctx)
        mock_set.assert_called_once_with('ECDHE+AESGCM')

    @mock.patch.object(ssl.SSLContext, 'set_ciphers',
                       autospec=True)
    def test_sets_both(self, mock_set):
        ctx = tls_utils.build_ssl_context(
            tls_minimum_version='1.2',
            tls_ciphers='ECDHE+AESGCM')
        self.assertIsNotNone(ctx)
        self.assertEqual(ssl.TLSVersion.TLSv1_2,
                         ctx.minimum_version)
        mock_set.assert_called_once_with('ECDHE+AESGCM')

    def test_check_hostname_false(self):
        ctx = tls_utils.build_ssl_context(
            tls_minimum_version='1.2')
        self.assertFalse(ctx.check_hostname)

    def test_verify_mode_cert_none(self):
        ctx = tls_utils.build_ssl_context(
            tls_minimum_version='1.2')
        self.assertEqual(ssl.CERT_NONE, ctx.verify_mode)


class RedfishTLSVersionMapTestCase(base.TestCase):
    """Redfish additionally allows TLS 1.1, as sushy does."""

    def test_adds_tls_1_1(self):
        self.assertEqual(ssl.TLSVersion.TLSv1_1,
                         tls_utils.REDFISH_TLS_VERSION_MAP['1.1'])

    def test_keeps_the_shared_entries(self):
        self.assertEqual({'1.1', '1.2', '1.3'},
                         set(tls_utils.REDFISH_TLS_VERSION_MAP))

    def test_does_not_mutate_the_shared_map(self):
        self.assertEqual({'1.2', '1.3'}, set(tls_utils.TLS_VERSION_MAP))


class BuildHttpxVerifyTestCase(base.TestCase):

    def test_no_constraints_returns_verify_unchanged(self):
        """Without TLS options httpx keeps handling verify itself."""
        for verify in (True, False, '/path/to/ca.pem'):
            self.assertEqual(verify, tls_utils.build_httpx_verify(verify))

    def test_empty_strings_count_as_no_constraints(self):
        self.assertIs(True, tls_utils.build_httpx_verify(
            True, tls_min_version='', tls_ciphers=''))

    def test_sets_minimum_version(self):
        for version, expected in (('1.1', ssl.TLSVersion.TLSv1_1),
                                  ('1.2', ssl.TLSVersion.TLSv1_2),
                                  ('1.3', ssl.TLSVersion.TLSv1_3)):
            ctx = tls_utils.build_httpx_verify(tls_min_version=version)
            self.assertIsInstance(ctx, ssl.SSLContext)
            self.assertEqual(expected, ctx.minimum_version)

    @mock.patch.object(ssl.SSLContext, 'set_ciphers', autospec=True)
    def test_sets_ciphers(self, mock_set):
        ctx = tls_utils.build_httpx_verify(tls_ciphers='ECDHE+AESGCM')

        self.assertIsInstance(ctx, ssl.SSLContext)
        mock_set.assert_called_once_with('ECDHE+AESGCM')

    def test_rejects_unknown_version(self):
        self.assertRaises(ValueError, tls_utils.build_httpx_verify,
                          tls_min_version='1.4')

    def test_rejects_invalid_ciphers(self):
        self.assertRaises(ValueError, tls_utils.build_httpx_verify,
                          tls_ciphers='NOT-A-REAL-CIPHER')

    # The reason this helper exists rather than reusing
    # build_ssl_context: httpx treats the context as the whole
    # verification configuration, so a context that forgot to carry the
    # trust settings would silently stop verifying certificates.

    @mock.patch.object(ssl.SSLContext, 'load_default_certs', autospec=True)
    def test_verify_true_still_verifies(self, mock_load):
        ctx = tls_utils.build_httpx_verify(True, tls_min_version='1.2')

        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ssl.CERT_REQUIRED, ctx.verify_mode)
        self.assertEqual(1, mock_load.call_count)

    def test_verify_false_disables_verification(self):
        ctx = tls_utils.build_httpx_verify(False, tls_min_version='1.2')

        self.assertFalse(ctx.check_hostname)
        self.assertEqual(ssl.CERT_NONE, ctx.verify_mode)

    @mock.patch.object(ssl.SSLContext, 'load_verify_locations',
                       autospec=True)
    def test_verify_ca_file_still_verifies(self, mock_load):
        ctx = tls_utils.build_httpx_verify('/path/to/ca.pem',
                                           tls_min_version='1.2')

        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ssl.CERT_REQUIRED, ctx.verify_mode)
        mock_load.assert_called_once_with(cafile='/path/to/ca.pem')

    @mock.patch.object(ssl.SSLContext, 'load_verify_locations',
                       autospec=True)
    def test_verify_ca_directory_uses_capath(self, mock_load):
        ca_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, ca_dir)

        ctx = tls_utils.build_httpx_verify(ca_dir, tls_min_version='1.2')

        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertTrue(os.path.isdir(ca_dir))
        mock_load.assert_called_once_with(capath=ca_dir)
