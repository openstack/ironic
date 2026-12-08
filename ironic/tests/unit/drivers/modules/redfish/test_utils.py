# Copyright 2017 Red Hat, Inc.
# All Rights Reserved.
#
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

import asyncio
import collections
import copy
import os
import time
from unittest import mock

from oslo_config import cfg
from oslo_utils import uuidutils
import requests
import sushy

from ironic.common import exception
from ironic.common.redfish import exceptions as async_exceptions
from ironic.drivers.modules.redfish import utils as redfish_utils
from ironic.tests import base
from ironic.tests.unit.db import base as db_base
from ironic.tests.unit.db import utils as db_utils
from ironic.tests.unit.objects import utils as obj_utils

INFO_DICT = db_utils.get_test_redfish_info()


class RedfishUtilsTestCase(db_base.DbTestCase):

    def setUp(self):
        super(RedfishUtilsTestCase, self).setUp()
        # Default configurations
        self.config(enabled_hardware_types=['redfish'],
                    enabled_power_interfaces=['redfish'],
                    enabled_boot_interfaces=['redfish-virtual-media'],
                    enabled_management_interfaces=['redfish'])
        # Redfish specific configurations
        self.config(connection_attempts=1, group='redfish')
        self.node = obj_utils.create_test_node(
            self.context, driver='redfish', driver_info=INFO_DICT)
        self.parsed_driver_info = {
            'address': 'https://example.com',
            'system_id': '/redfish/v1/Systems/FAKESYSTEM',
            'username': 'username',
            'password': 'password',
            'verify_ca': True,
            'auth_type': 'auto',
            'node_uuid': self.node.uuid
        }

    def test_parse_driver_info(self):
        response = redfish_utils.parse_driver_info(self.node)
        self.assertEqual(self.parsed_driver_info, response)

    def test_parse_driver_info_node_as_dict(self):
        # async callers cannot touch the ORM object, so they pass its
        # dict representation and must get the same result
        response = redfish_utils.parse_driver_info(self.node.as_dict())
        self.assertEqual(self.parsed_driver_info, response)

    def test_parse_driver_info_node_as_dict_missing_info(self):
        node = self.node.as_dict()
        node['driver_info'] = {}
        self.assertRaises(exception.MissingParameterValue,
                          redfish_utils.parse_driver_info, node)

    def test_parse_driver_info_firmware_update_unresponsive_bmc_wait_set(
            self):
        self.node.driver_info['firmware_update_unresponsive_bmc_wait'] = 30
        self.parsed_driver_info = redfish_utils.parse_driver_info(self.node)
        self.assertEqual(
            self.parsed_driver_info['firmware_update_unresponsive_bmc_wait'],
            30)

    def test_parse_driver_info_default_scheme(self):
        self.node.driver_info['redfish_address'] = 'example.com'
        response = redfish_utils.parse_driver_info(self.node)
        self.assertEqual(self.parsed_driver_info, response)

    def test_parse_driver_info_default_scheme_with_port(self):
        self.node.driver_info['redfish_address'] = 'example.com:42'
        self.parsed_driver_info['address'] = 'https://example.com:42'
        response = redfish_utils.parse_driver_info(self.node)
        self.assertEqual(self.parsed_driver_info, response)

    def test_parse_driver_info_missing_info(self):
        for prop in redfish_utils.REQUIRED_PROPERTIES:
            self.node.driver_info = INFO_DICT.copy()
            self.node.driver_info.pop(prop)
            self.assertRaises(exception.MissingParameterValue,
                              redfish_utils.parse_driver_info, self.node)

    def test_parse_driver_info_invalid_address(self):
        for value in ['/banana!', 42]:
            self.node.driver_info['redfish_address'] = value
            self.assertRaisesRegex(exception.InvalidParameterValue,
                                   'Invalid Redfish address',
                                   redfish_utils.parse_driver_info, self.node)

    @mock.patch.object(os.path, 'isdir', autospec=True)
    def test_parse_driver_info_path_verify_ca(self,
                                              mock_isdir):
        mock_isdir.return_value = True
        fake_path = '/path/to/a/valid/CA'
        self.node.driver_info['redfish_verify_ca'] = fake_path
        self.parsed_driver_info['verify_ca'] = fake_path

        response = redfish_utils.parse_driver_info(self.node)
        self.assertEqual(self.parsed_driver_info, response)
        mock_isdir.assert_called_once_with(fake_path)

    @mock.patch.object(os.path, 'isfile', autospec=True)
    def test_parse_driver_info_valid_capath(self, mock_isfile):
        mock_isfile.return_value = True
        fake_path = '/path/to/a/valid/CA.pem'
        self.node.driver_info['redfish_verify_ca'] = fake_path
        self.parsed_driver_info['verify_ca'] = fake_path

        response = redfish_utils.parse_driver_info(self.node)
        self.assertEqual(self.parsed_driver_info, response)
        mock_isfile.assert_called_once_with(fake_path)

    def test_parse_driver_info_invalid_value_verify_ca(self):
        # Integers are not supported
        self.node.driver_info['redfish_verify_ca'] = 123456
        self.assertRaisesRegex(exception.InvalidParameterValue,
                               'Invalid value type',
                               redfish_utils.parse_driver_info, self.node)

    def test_parse_driver_info_invalid_system_id(self):
        # Integers are not supported
        self.node.driver_info['redfish_system_id'] = 123
        self.assertRaisesRegex(exception.InvalidParameterValue,
                               'The value should be a path',
                               redfish_utils.parse_driver_info, self.node)

    def test_parse_driver_info_missing_system_id(self):
        self.node.driver_info.pop('redfish_system_id')
        redfish_utils.parse_driver_info(self.node)

    def test_parse_driver_info_valid_string_value_verify_ca(self):
        for value in ('0', 'f', 'false', 'off', 'n', 'no'):
            self.node.driver_info['redfish_verify_ca'] = value
            response = redfish_utils.parse_driver_info(self.node)
            parsed_driver_info = copy.deepcopy(self.parsed_driver_info)
            parsed_driver_info['verify_ca'] = False
            self.assertEqual(parsed_driver_info, response)

        for value in ('1', 't', 'true', 'on', 'y', 'yes'):
            self.node.driver_info['redfish_verify_ca'] = value
            response = redfish_utils.parse_driver_info(self.node)
            self.assertEqual(self.parsed_driver_info, response)

    def test_parse_driver_info_invalid_string_value_verify_ca(self):
        for value in ('xyz', '*', '!123', '123'):
            self.node.driver_info['redfish_verify_ca'] = value
            self.assertRaisesRegex(exception.InvalidParameterValue,
                                   'The value should be a Boolean',
                                   redfish_utils.parse_driver_info, self.node)

    def test_parse_driver_info_valid_auth_type(self):
        for value in 'basic', 'session', 'auto':
            self.node.driver_info['redfish_auth_type'] = value
            response = redfish_utils.parse_driver_info(self.node)
            self.parsed_driver_info['auth_type'] = value
            self.assertEqual(self.parsed_driver_info, response)

    def test_parse_driver_info_invalid_auth_type(self):
        for value in 'BasiC', 'SESSION', 'Auto':
            self.node.driver_info['redfish_auth_type'] = value
            self.assertRaisesRegex(exception.InvalidParameterValue,
                                   'The value should be one of ',
                                   redfish_utils.parse_driver_info, self.node)

    def test_parse_driver_info_tls_minimum_version_driver_info(self):
        for value in '1.1', '1.2', '1.3':
            self.node.driver_info['redfish_tls_minimum_version'] = value
            response = redfish_utils.parse_driver_info(self.node)
            self.assertEqual(value, response['tls_min_version'])

    def test_parse_driver_info_tls_minimum_version_config(self):
        self.config(tls_minimum_version='1.2', group='redfish')
        response = redfish_utils.parse_driver_info(self.node)
        self.assertEqual('1.2', response['tls_min_version'])

    def test_parse_driver_info_tls_minimum_version_override(self):
        self.config(tls_minimum_version='1.2', group='redfish')
        self.node.driver_info['redfish_tls_minimum_version'] = '1.3'
        response = redfish_utils.parse_driver_info(self.node)
        self.assertEqual('1.3', response['tls_min_version'])

    def test_parse_driver_info_tls_minimum_version_invalid(self):
        self.node.driver_info['redfish_tls_minimum_version'] = '1.0'
        self.assertRaisesRegex(
            exception.InvalidParameterValue,
            'The value should be one of',
            redfish_utils.parse_driver_info, self.node)

    def test_parse_driver_info_tls_minimum_version_unset(self):
        response = redfish_utils.parse_driver_info(self.node)
        self.assertNotIn('tls_min_version', response)

    def test_parse_driver_info_tls_ciphers_driver_info(self):
        self.node.driver_info['redfish_tls_ciphers'] = 'ECDHE+AESGCM'
        response = redfish_utils.parse_driver_info(self.node)
        self.assertEqual('ECDHE+AESGCM', response['tls_ciphers'])

    def test_parse_driver_info_tls_ciphers_config(self):
        self.config(tls_ciphers='ECDHE+AESGCM', group='redfish')
        response = redfish_utils.parse_driver_info(self.node)
        self.assertEqual('ECDHE+AESGCM', response['tls_ciphers'])

    def test_parse_driver_info_tls_ciphers_unset(self):
        response = redfish_utils.parse_driver_info(self.node)
        self.assertNotIn('tls_ciphers', response)

    def test_parse_driver_info_with_root_prefix(self):
        test_redfish_address = 'https://example.com/test/redfish/v0/'
        self.node.driver_info['redfish_address'] = test_redfish_address
        self.parsed_driver_info['root_prefix'] = '/test/redfish/v0/'
        response = redfish_utils.parse_driver_info(self.node)
        self.assertEqual(self.parsed_driver_info, response)

    def test_parse_driver_info_default_scheme_ipv6_brackets_added(self):
        test_redfish_address = '2001:DB8::1'
        self.node.driver_info['redfish_address'] = test_redfish_address
        response = redfish_utils.parse_driver_info(self.node)
        self.parsed_driver_info['address'] = ("https://[%s]"
                                              % test_redfish_address)
        self.assertEqual(self.parsed_driver_info, response)

    def test_get_task_monitor(self):
        redfish_utils._get_connection = mock.Mock()
        fake_monitor = mock.Mock()
        redfish_utils._get_connection.return_value = fake_monitor
        uri = '/redfish/v1/TaskMonitor/FAKEMONITOR'

        response = redfish_utils.get_task_monitor(self.node, uri)

        self.assertEqual(fake_monitor, response)

    def test_get_task_monitor_error(self):
        redfish_utils._get_connection = mock.Mock()
        uri = '/redfish/v1/TaskMonitor/FAKEMONITOR'
        redfish_utils._get_connection.side_effect =\
            sushy.exceptions.ResourceNotFoundError('GET', uri, mock.Mock())

        self.assertRaises(exception.RedfishResourceNotFound,
                          redfish_utils.get_task_monitor, self.node, uri)

    def test_get_update_service(self):
        redfish_utils._get_connection = mock.Mock()
        mock_update_service = mock.Mock()
        redfish_utils._get_connection.return_value = mock_update_service

        result = redfish_utils.get_update_service(self.node)

        self.assertEqual(mock_update_service, result)

    def test_get_update_service_error(self):
        redfish_utils._get_connection = mock.Mock()
        redfish_utils._get_connection.side_effect =\
            sushy.exceptions.MissingAttributeError

        self.assertRaises(exception.RedfishError,
                          redfish_utils.get_update_service, self.node)

    def test_get_root_vendor(self):
        redfish_utils._get_connection = mock.Mock()
        redfish_utils._get_connection.return_value = "AMI"

        result = redfish_utils.get_root_vendor(self.node)

        self.assertEqual("AMI", result)

    def test_get_root_vendor_error(self):
        redfish_utils._get_connection = mock.Mock()
        redfish_utils._get_connection.side_effect = Exception('conn failed')

        result = redfish_utils.get_root_vendor(self.node)

        self.assertIsNone(result)

    def test_get_event_service(self):
        redfish_utils._get_connection = mock.Mock()
        mock_event_service = mock.Mock()
        redfish_utils._get_connection.return_value = mock_event_service

        result = redfish_utils.get_event_service(self.node)

        self.assertEqual(mock_event_service, result)

    def test_get_event_service_error(self):
        redfish_utils._get_connection = mock.Mock()
        redfish_utils._get_connection.side_effect =\
            sushy.exceptions.MissingAttributeError

        self.assertRaises(exception.RedfishError,
                          redfish_utils.get_event_service, self.node)

    def test_get_enabled_macs_normalizes_mac_addresses(self):
        system = mock.Mock()
        system.ethernet_interfaces.summary = {
            '00:11:22:33:44:55': sushy.STATE_ENABLED,
            '66:77:88:99:AA:BB': sushy.STATE_ENABLED,
            'aa:bb:cc:dd:ee:ff': sushy.STATE_DISABLED,
        }

        result = redfish_utils.get_enabled_macs(mock.Mock(node=self.node),
                                                system)

        self.assertEqual(
            {'00:11:22:33:44:55': sushy.STATE_ENABLED,
             '66:77:88:99:aa:bb': sushy.STATE_ENABLED},
            result)

    def test_get_system_collection(self):
        redfish_utils._get_connection = mock.Mock()
        mock_system_collection = mock.Mock()
        redfish_utils._get_connection.return_value = mock_system_collection

        result = redfish_utils.get_system_collection(self.node)

        self.assertEqual(mock_system_collection, result)

    def test_get_system_collection_error(self):
        redfish_utils._get_connection = mock.Mock()
        redfish_utils._get_connection.side_effect =\
            sushy.exceptions.ResourceNotFoundError('GET',
                                                   '/',
                                                   requests.Response())

        self.assertRaises(exception.RedfishResourceNotFound,
                          redfish_utils.get_system_collection, self.node)


class RedfishUtilsAuthTestCase(db_base.DbTestCase):

    def setUp(self):
        super(RedfishUtilsAuthTestCase, self).setUp()
        # Default configurations
        self.config(enabled_hardware_types=['redfish'],
                    enabled_power_interfaces=['redfish'],
                    enabled_boot_interfaces=['redfish-virtual-media'],
                    enabled_management_interfaces=['redfish'])
        # Redfish specific configurations
        self.config(connection_attempts=1, group='redfish')
        self.node = obj_utils.create_test_node(
            self.context, driver='redfish', driver_info=INFO_DICT)
        self.parsed_driver_info = {
            'address': 'https://example.com',
            'system_id': '/redfish/v1/Systems/FAKESYSTEM',
            'username': 'username',
            'password': 'password',
            'verify_ca': True,
            'auth_type': 'auto',
            'firmware_update_unresponsive_bmc_wait': 300,
            'node_uuid': self.node.uuid
        }

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_ensure_session_reuse(self, mock_sushy):
        redfish_utils.get_system(self.node)
        redfish_utils.get_system(self.node)
        self.assertEqual(1, mock_sushy.call_count)
        self.assertEqual(len(redfish_utils.SessionCache._sessions), 1)

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    def test_ensure_new_session_address(self, mock_sushy):
        self.node.driver_info['redfish_address'] = 'http://bmc.foo'
        redfish_utils.get_system(self.node)
        self.node.driver_info['redfish_address'] = 'http://bmc.bar'
        redfish_utils.get_system(self.node)
        self.assertEqual(2, mock_sushy.call_count)

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    def test_ensure_new_session_username(self, mock_sushy):
        self.node.driver_info['redfish_username'] = 'foo'
        redfish_utils.get_system(self.node)
        self.node.driver_info['redfish_username'] = 'bar'
        redfish_utils.get_system(self.node)
        self.assertEqual(2, mock_sushy.call_count)

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    def test_ensure_new_session_password(self, mock_sushy):
        d_info = self.node.driver_info
        d_info['redfish_username'] = 'foo'
        d_info['redfish_password'] = 'bar'
        self.node.driver_info = d_info
        self.node.save()
        redfish_utils.get_system(self.node)
        d_info['redfish_password'] = 'foo'
        self.node.driver_info = d_info
        self.node.save()
        redfish_utils.SessionCache._sessions = collections.OrderedDict()
        redfish_utils.get_system(self.node)
        self.assertEqual(2, mock_sushy.call_count)

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache.AUTH_CLASSES', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.SessionCache._sessions',
                collections.OrderedDict())
    def test_ensure_basic_session_caching(self, mock_auth, mock_sushy):
        self.node.driver_info['redfish_auth_type'] = 'basic'
        mock_session_or_basic_auth = mock_auth['auto']
        redfish_utils.get_system(self.node)
        mock_sushy.assert_called_with(
            mock.ANY, verify=mock.ANY,
            auth=mock_session_or_basic_auth.return_value,
            connect_timeout=30,
            read_timeout=60,
        )
        self.assertEqual(len(redfish_utils.SessionCache._sessions), 1)

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    def test_expire_old_sessions(self, mock_sushy):
        cfg.CONF.set_override('connection_cache_size', 10, 'redfish')
        for num in range(20):
            self.node.driver_info['redfish_username'] = 'foo-%d' % num
            redfish_utils.get_system(self.node)

        self.assertEqual(mock_sushy.call_count, 20)
        self.assertEqual(len(redfish_utils.SessionCache._sessions), 10)

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_disabled_sessions_cache(self, mock_sushy):
        cfg.CONF.set_override('connection_cache_size', 0, 'redfish')
        for num in range(2):
            self.node.driver_info['redfish_username'] = 'foo-%d' % num
            redfish_utils.get_system(self.node)

        self.assertEqual(mock_sushy.call_count, 2)
        self.assertEqual(len(redfish_utils.SessionCache._sessions), 0)

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache.AUTH_CLASSES', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_auth_auto(self, mock_auth, mock_sushy):
        redfish_utils.get_system(self.node)
        mock_session_or_basic_auth = mock_auth['auto']
        mock_session_or_basic_auth.assert_called_with(
            username=self.parsed_driver_info['username'],
            password=self.parsed_driver_info['password']
        )
        mock_sushy.assert_called_with(
            self.parsed_driver_info['address'],
            auth=mock_session_or_basic_auth.return_value,
            verify=True,
            connect_timeout=30,
            read_timeout=60)

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache.AUTH_CLASSES', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_auth_session(self, mock_auth, mock_sushy):
        self.node.driver_info['redfish_auth_type'] = 'session'
        mock_session_auth = mock_auth['session']
        redfish_utils.get_system(self.node)
        mock_session_auth.assert_called_with(
            username=self.parsed_driver_info['username'],
            password=self.parsed_driver_info['password']
        )
        mock_sushy.assert_called_with(
            mock.ANY, verify=mock.ANY,
            auth=mock_session_auth.return_value,
            connect_timeout=30,
            read_timeout=60,
        )

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache.AUTH_CLASSES', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_auth_basic(self, mock_auth, mock_sushy):
        self.node.driver_info['redfish_auth_type'] = 'basic'
        mock_basic_auth = mock_auth['basic']
        redfish_utils.get_system(self.node)
        mock_basic_auth.assert_called_with(
            username=self.parsed_driver_info['username'],
            password=self.parsed_driver_info['password']
        )
        sushy.Sushy.assert_called_with(
            mock.ANY, verify=mock.ANY,
            auth=mock_basic_auth.return_value,
            connect_timeout=30,
            read_timeout=60,
        )

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache.AUTH_CLASSES', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_connect_timeout_passed(self, mock_auth, mock_sushy):
        cfg.CONF.set_override('connect_timeout', 10, 'redfish')
        mock_session_or_basic_auth = mock_auth['auto']
        redfish_utils.get_system(self.node)
        mock_sushy.assert_called_with(
            self.parsed_driver_info['address'],
            auth=mock_session_or_basic_auth.return_value,
            verify=True,
            connect_timeout=10,
            read_timeout=60)

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache.AUTH_CLASSES', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_connect_timeout_default(self, mock_auth, mock_sushy):
        mock_session_or_basic_auth = mock_auth['auto']
        redfish_utils.get_system(self.node)
        mock_sushy.assert_called_with(
            self.parsed_driver_info['address'],
            auth=mock_session_or_basic_auth.return_value,
            verify=True,
            connect_timeout=30,
            read_timeout=60)

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache.AUTH_CLASSES', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_connect_timeout_with_root_prefix(self, mock_auth, mock_sushy):
        cfg.CONF.set_override('connect_timeout', 15, 'redfish')
        self.node.driver_info['redfish_address'] = (
            'https://example.com/custom/redfish/v1/')
        mock_session_or_basic_auth = mock_auth['auto']
        redfish_utils.get_system(self.node)
        mock_sushy.assert_called_with(
            'https://example.com',
            auth=mock_session_or_basic_auth.return_value,
            verify=True,
            root_prefix='/custom/redfish/v1/',
            connect_timeout=15,
            read_timeout=60)

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache.AUTH_CLASSES', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_read_timeout_passed(self, mock_auth, mock_sushy):
        cfg.CONF.set_override('read_timeout', 300, 'redfish')
        mock_session_or_basic_auth = mock_auth['auto']
        redfish_utils.get_system(self.node)
        mock_sushy.assert_called_with(
            self.parsed_driver_info['address'],
            auth=mock_session_or_basic_auth.return_value,
            verify=True,
            connect_timeout=30,
            read_timeout=300)

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache.AUTH_CLASSES', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_read_timeout_default(self, mock_auth, mock_sushy):
        mock_session_or_basic_auth = mock_auth['auto']
        redfish_utils.get_system(self.node)
        mock_sushy.assert_called_with(
            self.parsed_driver_info['address'],
            auth=mock_session_or_basic_auth.return_value,
            verify=True,
            connect_timeout=30,
            read_timeout=60)


class RedfishUtilsTLSTestCase(db_base.DbTestCase):

    def setUp(self):
        super(RedfishUtilsTLSTestCase, self).setUp()
        self.config(enabled_hardware_types=['redfish'],
                    enabled_power_interfaces=['redfish'],
                    enabled_boot_interfaces=['redfish-virtual-media'],
                    enabled_management_interfaces=['redfish'])
        self.config(connection_attempts=1, group='redfish')
        self.node = obj_utils.create_test_node(
            self.context, driver='redfish', driver_info=INFO_DICT)

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache.AUTH_CLASSES', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_tls_minimum_version_passed(
            self, mock_auth, mock_sushy):
        self.node.driver_info['redfish_tls_minimum_version'] = '1.2'
        redfish_utils.get_system(self.node)
        call_kwargs = mock_sushy.call_args[1]
        self.assertEqual('1.2', call_kwargs['tls_min_version'])

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache.AUTH_CLASSES', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_tls_ciphers_passed(
            self, mock_auth, mock_sushy):
        self.node.driver_info['redfish_tls_ciphers'] = (
            'ECDHE+AESGCM')
        redfish_utils.get_system(self.node)
        call_kwargs = mock_sushy.call_args[1]
        self.assertEqual('ECDHE+AESGCM',
                         call_kwargs['tls_ciphers'])

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache.AUTH_CLASSES', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_tls_params_from_config(
            self, mock_auth, mock_sushy):
        cfg.CONF.set_override(
            'tls_minimum_version', '1.3', 'redfish')
        cfg.CONF.set_override(
            'tls_ciphers', 'ECDHE+AESGCM', 'redfish')
        redfish_utils.get_system(self.node)
        call_kwargs = mock_sushy.call_args[1]
        self.assertEqual('1.3', call_kwargs['tls_min_version'])
        self.assertEqual('ECDHE+AESGCM',
                         call_kwargs['tls_ciphers'])

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache.AUTH_CLASSES', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_tls_not_passed_when_unset(
            self, mock_auth, mock_sushy):
        redfish_utils.get_system(self.node)
        call_kwargs = mock_sushy.call_args[1]
        self.assertNotIn('tls_min_version', call_kwargs)
        self.assertNotIn('tls_ciphers', call_kwargs)

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache.AUTH_CLASSES', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_tls_driver_info_overrides_config(
            self, mock_auth, mock_sushy):
        cfg.CONF.set_override(
            'tls_minimum_version', '1.2', 'redfish')
        self.node.driver_info['redfish_tls_minimum_version'] = '1.3'
        redfish_utils.get_system(self.node)
        call_kwargs = mock_sushy.call_args[1]
        self.assertEqual('1.3', call_kwargs['tls_min_version'])


class RedfishUtilsSystemTestCase(db_base.DbTestCase):

    def setUp(self):
        super(RedfishUtilsSystemTestCase, self).setUp()
        # Default configurations
        self.config(enabled_hardware_types=['redfish'],
                    enabled_power_interfaces=['redfish'],
                    enabled_boot_interfaces=['redfish-virtual-media'],
                    enabled_management_interfaces=['redfish'])
        # Redfish specific configurations
        self.config(connection_attempts=1, group='redfish')
        self.node = obj_utils.create_test_node(
            self.context, driver='redfish', driver_info=INFO_DICT)
        self.parsed_driver_info = {
            'address': 'https://example.com',
            'system_id': '/redfish/v1/Systems/FAKESYSTEM',
            'username': 'username',
            'password': 'password',
            'verify_ca': True,
            'auth_type': 'auto',
            'firmware_update_unresponsive_bmc_wait': 300,
            'node_uuid': self.node.uuid
        }

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_get_system(self, mock_sushy):
        fake_conn = mock_sushy.return_value
        fake_system = fake_conn.get_system.return_value
        response = redfish_utils.get_system(self.node)
        self.assertEqual(fake_system, response)
        fake_conn.get_system.assert_called_once_with(
            '/redfish/v1/Systems/FAKESYSTEM')

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_get_system_resource_not_found(self, mock_sushy):
        fake_conn = mock_sushy.return_value
        fake_conn.get_system.side_effect = (
            sushy.exceptions.ResourceNotFoundError('GET',
                                                   '/',
                                                   requests.Response()))

        self.assertRaises(exception.RedfishError,
                          redfish_utils.get_system, self.node)
        fake_conn.get_system.assert_called_once_with(
            '/redfish/v1/Systems/FAKESYSTEM')

    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_get_system_multiple_systems(self, mock_sushy):
        self.node.driver_info.pop('redfish_system_id')
        fake_conn = mock_sushy.return_value
        redfish_utils.get_system(self.node)
        fake_conn.get_system.assert_called_once_with(None)

    @mock.patch.object(time, 'sleep', lambda seconds: None)
    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_get_system_resource_connection_error_retry(self, mock_sushy):
        # Redfish specific configurations
        self.config(connection_attempts=3, group='redfish')

        fake_conn = mock.Mock()
        fake_conn.get_system.side_effect = sushy.exceptions.ConnectionError()
        mock_sushy.return_value = fake_conn

        self.assertRaises(exception.RedfishConnectionError,
                          redfish_utils.get_system, self.node)

        expected_get_system_calls = [
            mock.call(self.parsed_driver_info['system_id']),
            mock.call(self.parsed_driver_info['system_id']),
            mock.call(self.parsed_driver_info['system_id']),
        ]
        fake_conn.get_system.assert_has_calls(expected_get_system_calls)
        self.assertEqual(fake_conn.get_system.call_count,
                         redfish_utils.CONF.redfish.connection_attempts)

    @mock.patch.object(time, 'sleep', lambda seconds: None)
    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_wait_until_get_system_ready(self, mock_sushy):
        self.config(connection_attempts=2, group='redfish')
        uri = '/redfish/v1/Systems/FAKESYSTEM'
        fake_conn = mock_sushy.return_value
        fake_system = mock.Mock()
        fake_conn.get_system.side_effect = [
            sushy.exceptions.BadRequestError('GET', uri, fake_system),
            fake_system
        ]
        response = redfish_utils.wait_until_get_system_ready(self.node)
        self.assertEqual(fake_system, response)
        self.assertEqual(fake_conn.get_system.call_count, 2)
        fake_conn.get_system.assert_called_with(uri)

    @mock.patch.object(time, 'sleep', lambda seconds: None)
    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_wait_until_get_system_ready_with_connection_error(self,
                                                               mock_sushy):
        self.config(connection_attempts=2, group='redfish')
        uri = '/redfish/v1/Systems/FAKESYSTEM'
        fake_conn = mock_sushy.return_value
        fake_system = mock.Mock()
        fake_conn.get_system.side_effect = [
            sushy.exceptions.BadRequestError('GET', uri, fake_system),
            sushy.exceptions.BadRequestError('GET', uri, fake_system)
        ]
        self.assertRaises(exception.RedfishConnectionError,
                          redfish_utils.wait_until_get_system_ready, self.node)

        self.assertEqual(fake_conn.get_system.call_count, 2)

    @mock.patch.object(time, 'sleep', lambda seconds: None)
    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_get_system_resource_access_error_retry(self, mock_sushy):

        # Sushy access errors HTTP Errors
        class fake_response(object):
            status_code = 401
            body = None

            def json():
                return {}

        fake_conn = mock_sushy.return_value
        fake_system = mock.Mock()
        fake_conn.get_system.side_effect = iter(
            [
                sushy.exceptions.AccessError(
                    method='GET',
                    url='http://path/to/url',
                    response=fake_response),
                fake_system,
            ])

        self.assertRaises(exception.RedfishError,
                          redfish_utils.get_system, self.node)
        # Retry, as in next power sync perhaps
        client = redfish_utils.get_system(self.node)
        client('foo')

        expected_get_system_calls = [
            mock.call(self.parsed_driver_info['system_id']),
            mock.call(self.parsed_driver_info['system_id']),
        ]
        fake_conn.get_system.assert_has_calls(expected_get_system_calls)
        fake_system.assert_called_with('foo')
        self.assertEqual(fake_conn.get_system.call_count, 2)

    @mock.patch.object(time, 'sleep', lambda seconds: None)
    @mock.patch.object(sushy, 'Sushy', autospec=True)
    @mock.patch('ironic.drivers.modules.redfish.utils.'
                'SessionCache._sessions', {})
    def test_get_system_resource_attribute_error(self, mock_sushy):

        fake_conn = mock_sushy.return_value
        fake_system = mock.Mock()
        fake_conn.get_system.side_effect = iter(
            [
                AttributeError,
                fake_system,
            ])
        # We need to check for AttributeError explicitly as
        # otherwise we break existing tests if we try to catch
        # it explicitly.
        self.assertRaises(exception.RedfishError,
                          redfish_utils.get_system, self.node)
        # Retry, as in next power sync perhaps
        client = redfish_utils.get_system(self.node)
        client('bar')
        expected_get_system_calls = [
            mock.call(self.parsed_driver_info['system_id']),
            mock.call(self.parsed_driver_info['system_id']),
        ]

        fake_conn.get_system.assert_has_calls(expected_get_system_calls)
        fake_system.assert_called_once_with('bar')
        self.assertEqual(fake_conn.get_system.call_count, 2)


class GetBootProgressTargetsTestCase(db_base.DbTestCase):

    def test_service_step(self):
        node = mock.Mock(service_step={'step': 'x'}, clean_step=None,
                         deploy_step=None)
        self.assertEqual(
            redfish_utils.BOOT_PROGRESS_SERVICE_TARGETS,
            redfish_utils.get_boot_progress_targets(node))

    def test_clean_step(self):
        node = mock.Mock(service_step=None, clean_step={'step': 'x'},
                         deploy_step=None)
        self.assertEqual(
            redfish_utils.BOOT_PROGRESS_CLEAN_TARGETS,
            redfish_utils.get_boot_progress_targets(node))
        self.assertNotIn(sushy.BootProgressStates.SETUP,
                         redfish_utils.BOOT_PROGRESS_CLEAN_TARGETS)

    def test_deploy_step(self):
        node = mock.Mock(service_step=None, clean_step=None,
                         deploy_step={'step': 'x'})
        self.assertEqual(
            redfish_utils.BOOT_PROGRESS_CLEAN_TARGETS,
            redfish_utils.get_boot_progress_targets(node))

    def test_no_step(self):
        node = mock.Mock(service_step=None, clean_step=None,
                         deploy_step=None)
        self.assertRaises(exception.IronicException,
                          redfish_utils.get_boot_progress_targets, node)

    def test_service_targets_require_os_running(self):
        self.assertEqual(
            frozenset({sushy.BootProgressStates.OS_RUNNING}),
            redfish_utils.BOOT_PROGRESS_SERVICE_TARGETS)

    def test_post_complete_states(self):
        self.assertEqual(
            frozenset({sushy.BootProgressStates.HARDWARE_COMPLETE,
                       sushy.BootProgressStates.OS_BOOT_STARTED,
                       sushy.BootProgressStates.OS_RUNNING}),
            redfish_utils.BOOT_PROGRESS_POST_COMPLETE)

    def test_reset_states(self):
        self.assertEqual(
            frozenset({sushy.BootProgressStates.NONE,
                       sushy.BootProgressStates.PRIMARY_PROCESSOR,
                       sushy.BootProgressStates.BUS,
                       sushy.BootProgressStates.MEMORY,
                       sushy.BootProgressStates.SECONDARY_PROCESSOR,
                       sushy.BootProgressStates.PCI_RESOURCE_CONFIG,
                       sushy.BootProgressStates.SETUP}),
            redfish_utils.BOOT_PROGRESS_RESET_STATES)
        self.assertNotIn(sushy.BootProgressStates.OEM,
                         redfish_utils.BOOT_PROGRESS_RESET_STATES)


class CheckBootProgressTestCase(db_base.DbTestCase):

    def setUp(self):
        super(CheckBootProgressTestCase, self).setUp()
        self.node = mock.Mock(uuid='9f0f6795-f74e-4b5a-850e-72f586a92435')
        self.target_states = redfish_utils.BOOT_PROGRESS_SERVICE_TARGETS

    def test_boot_progress_none(self):
        system = mock.Mock(boot_progress=None)

        status, last_state = redfish_utils.check_boot_progress(
            self.node, system, self.target_states)

        self.assertEqual(redfish_utils.BootProgressStatus.UNAVAILABLE, status)
        self.assertIsNone(last_state)

    def test_last_state_none(self):
        system = mock.Mock()
        system.boot_progress.last_state = None

        status, last_state = redfish_utils.check_boot_progress(
            self.node, system, self.target_states)

        self.assertEqual(redfish_utils.BootProgressStatus.UNAVAILABLE, status)
        self.assertIsNone(last_state)

    def test_exception_reading_boot_progress(self):
        system = mock.Mock()
        type(system).boot_progress = mock.PropertyMock(
            side_effect=sushy.exceptions.ConnectionError(
                url='http://bmc', error='timeout'))

        self.assertRaises(
            sushy.exceptions.ConnectionError,
            redfish_utils.check_boot_progress,
            self.node, system, self.target_states)

    def test_non_target_state(self):
        system = mock.Mock()
        system.boot_progress.last_state = sushy.BootProgressStates.SETUP

        status, last_state = redfish_utils.check_boot_progress(
            self.node, system, self.target_states)

        self.assertEqual(redfish_utils.BootProgressStatus.WAITING, status)
        self.assertEqual(sushy.BootProgressStates.SETUP, last_state)

    def test_oem_state_during_post(self):
        system = mock.Mock()
        system.boot_progress.last_state = sushy.BootProgressStates.OEM

        status, last_state = redfish_utils.check_boot_progress(
            self.node, system, self.target_states)

        self.assertEqual(redfish_utils.BootProgressStatus.WAITING, status)
        self.assertEqual(sushy.BootProgressStates.OEM, last_state)

    def test_target_state(self):
        system = mock.Mock()
        system.boot_progress.last_state = (
            sushy.BootProgressStates.OS_RUNNING)

        status, last_state = redfish_utils.check_boot_progress(
            self.node, system, self.target_states)

        self.assertEqual(redfish_utils.BootProgressStatus.PASSED, status)
        self.assertEqual(sushy.BootProgressStates.OS_RUNNING, last_state)

    def test_os_boot_started_not_a_service_target(self):
        system = mock.Mock()
        system.boot_progress.last_state = (
            sushy.BootProgressStates.OS_BOOT_STARTED)

        status, last_state = redfish_utils.check_boot_progress(
            self.node, system, self.target_states)

        self.assertEqual(redfish_utils.BootProgressStatus.WAITING, status)
        self.assertEqual(
            sushy.BootProgressStates.OS_BOOT_STARTED, last_state)

    def test_os_boot_started_is_a_clean_target(self):
        system = mock.Mock()
        system.boot_progress.last_state = (
            sushy.BootProgressStates.OS_BOOT_STARTED)

        status, last_state = redfish_utils.check_boot_progress(
            self.node, system, redfish_utils.BOOT_PROGRESS_CLEAN_TARGETS)

        self.assertEqual(redfish_utils.BootProgressStatus.PASSED, status)
        self.assertEqual(
            sushy.BootProgressStates.OS_BOOT_STARTED, last_state)


class GetBootObservationTestCase(db_base.DbTestCase):

    def _system(self, boot_progress=True):
        system = mock.Mock(spec=['boot_progress', 'json'])
        if boot_progress:
            system.boot_progress.last_state = (
                sushy.BootProgressStates.OS_RUNNING)
        else:
            system.boot_progress = None
        system.json = {'LastResetTime': '2026-10-01T11:55:00+00:00'}
        return system

    def test_state(self):
        self.assertEqual(
            {'state': 'OSRunning'},
            redfish_utils.get_boot_observation(self._system()))

    def test_no_boot_progress(self):
        self.assertEqual(
            {'state': None},
            redfish_utils.get_boot_observation(
                self._system(boot_progress=False)))

    def test_boot_progress_without_state(self):
        system = self._system()
        system.boot_progress.last_state = None

        observation = redfish_utils.get_boot_observation(system)

        self.assertIsNone(observation['state'])


class BootChangedSinceTestCase(db_base.DbTestCase):

    BEFORE = {'state': 'OSRunning'}

    def test_unchanged(self):
        self.assertFalse(redfish_utils.boot_changed_since(
            self.BEFORE, {'state': 'OSRunning'}))

    def test_changed_to_reset_state(self):
        for state in redfish_utils.BOOT_PROGRESS_RESET_STATES:
            with self.subTest(state=state):
                self.assertTrue(redfish_utils.boot_changed_since(
                    self.BEFORE, {'state': state.value}))

    def test_changed_to_oem_after_os_running(self):
        # A boot that reached the OS cannot move on to OEM without a new
        # boot; Dell iDRAC may report OEM for most of the boot.
        self.assertTrue(redfish_utils.boot_changed_since(
            self.BEFORE, {'state': 'OEM'}))

    def test_changed_to_oem_after_unfinished_boot_is_not_reset_evidence(self):
        # Dell iDRAC reports OEM after POST when no boot device is found,
        # so a boot still in progress before the reboot may end in OEM.
        for state in ('PCIResourceConfigStarted',
                      'SystemHardwareInitializationComplete',
                      'OSBootStarted'):
            with self.subTest(state=state):
                self.assertFalse(redfish_utils.boot_changed_since(
                    {'state': state}, {'state': 'OEM'}))
        self.assertFalse(redfish_utils.boot_changed_since(
            {'state': 'OEM'}, {'state': 'OEM'}))

    def test_changed_to_post_complete_is_not_reset_evidence(self):
        before = {'state': 'OSBootStarted'}
        for state in ('SystemHardwareInitializationComplete', 'OSRunning'):
            with self.subTest(state=state):
                self.assertFalse(redfish_utils.boot_changed_since(
                    before, {'state': state}))

    def test_same_reset_state_as_before_proves_nothing(self):
        # A node powered off before the reboot already reported None.
        self.assertFalse(redfish_utils.boot_changed_since(
            {'state': 'None'}, {'state': 'None'}))
        self.assertTrue(redfish_utils.boot_changed_since(
            {'state': 'None'}, {'state': 'MemoryInitializationStarted'}))

    def test_last_reset_time_is_ignored(self):
        self.assertFalse(redfish_utils.boot_changed_since(
            {'state': 'OSRunning', 'reset_time': '2026-10-01T11:55:00'},
            {'state': 'OSRunning', 'reset_time': '2026-10-01T11:55:04'}))

    def test_state_missing_from_one_reading_proves_nothing(self):
        self.assertFalse(redfish_utils.boot_changed_since(
            {'state': None}, {'state': 'SetupEntered'}))
        self.assertFalse(redfish_utils.boot_changed_since(
            self.BEFORE, {'state': None}))

    def test_no_before(self):
        self.assertFalse(redfish_utils.boot_changed_since(
            None, {'state': 'SetupEntered'}))




class FakeAsyncRedfishClient(object):
    """Stand-in for AsyncRedfishClient that records its lifecycle."""

    fail_enter = False
    fail_close = False

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.entered = 0
        self.closed = 0

    async def __aenter__(self):
        if self.fail_enter:
            # The real client closes itself before letting the failure
            # out, so entry never leaves a session behind.
            self.closed += 1
            raise async_exceptions.ConnectionError(
                url='https://example.com', error='no route to BMC')
        self.entered += 1
        return self

    async def close(self):
        self.closed += 1
        if self.fail_close:
            raise Exception('BMC refused the session DELETE')


class AsyncSessionTestCase(base.TestCase):

    def setUp(self):
        super(AsyncSessionTestCase, self).setUp()
        self.driver_info = {
            'address': 'https://example.com',
            'username': 'admin',
            'password': 'password',
            'verify_ca': True,
            'auth_type': 'auto',
            'system_id': '/redfish/v1/Systems/1',
        }
        self.clients = []

        def make_client(**kwargs):
            client = FakeAsyncRedfishClient(**kwargs)
            self.clients.append(client)
            return client

        patcher = mock.patch.object(redfish_utils.async_redfish,
                                    'AsyncRedfishClient', make_client)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run_session(self, driver_info=None, body=None):
        """Enter and exit the session context, returning the client."""
        held = []

        async def run_test():
            async with redfish_utils.async_session(
                    driver_info or self.driver_info) as client:
                held.append(client)
                self.assertEqual(0, client.closed)
                if body is not None:
                    await body(client)

        asyncio.run(run_test())
        return held[0]

    def test_session_yields_an_entered_client(self):
        client = self._run_session()
        self.assertEqual(1, client.entered)

    def test_session_closes_the_client(self):
        """The session is released when the block ends.

        Nothing caches these, so a client that is not closed leaks a
        session on the BMC until it times out.
        """
        client = self._run_session()
        self.assertEqual(1, client.closed)

    def test_session_closes_the_client_on_error(self):
        """A failure inside the block must still release the session."""
        async def boom(client):
            raise ValueError('kaboom')

        self.assertRaises(ValueError, self._run_session, body=boom)

        self.assertEqual(1, self.clients[0].closed)

    def test_session_propagates_the_original_error(self):
        """A failing close must not mask the error from the block."""
        FakeAsyncRedfishClient.fail_close = True
        self.addCleanup(
            setattr, FakeAsyncRedfishClient, 'fail_close', False)

        async def boom(client):
            raise ValueError('the error worth seeing')

        # close() raising would otherwise surface instead of this
        self.assertRaisesRegex(ValueError, 'the error worth seeing',
                               self._run_session, body=boom)

    def test_session_survives_a_failing_close(self):
        """A BMC that refuses the DELETE must not fail the collection.

        The work inside the block already succeeded by this point, so
        letting the teardown error out would discard a good result.
        """
        FakeAsyncRedfishClient.fail_close = True
        self.addCleanup(
            setattr, FakeAsyncRedfishClient, 'fail_close', False)

        client = self._run_session()

        self.assertEqual(1, client.closed)

    def test_session_does_not_close_twice_when_entry_fails(self):
        """Entry cleans up after itself, so there is nothing left to close."""
        FakeAsyncRedfishClient.fail_enter = True
        self.addCleanup(
            setattr, FakeAsyncRedfishClient, 'fail_enter', False)

        async def run_test():
            async with redfish_utils.async_session(self.driver_info):
                self.fail('the session should not have been established')

        self.assertRaises(async_exceptions.ConnectionError,
                          asyncio.run, run_test())

        self.assertEqual(1, self.clients[0].closed)

    def test_session_is_not_shared_between_calls(self):
        """Each call gets its own client.

        A client must not outlive the call that opened it: the periodic
        task drives these from a fresh asyncio.run() every tick, and an
        httpx pool bound to a closed loop fails on reuse.
        """
        first = self._run_session()
        second = self._run_session()

        self.assertIsNot(first, second)
        self.assertEqual(1, first.closed)
        self.assertEqual(1, second.closed)

    def test_session_passes_driver_info_through(self):
        """Settings that change how the client is built are honoured."""
        client = self._run_session(
            dict(self.driver_info, auth_type='basic',
                 root_prefix='/redfish/v2', verify_ca=False))

        self.assertEqual('https://example.com', client.kwargs['base_url'])
        self.assertEqual('admin', client.kwargs['username'])
        self.assertEqual('password', client.kwargs['password'])
        self.assertEqual('basic', client.kwargs['auth_type'])
        self.assertEqual('/redfish/v2', client.kwargs['root_prefix'])
        self.assertFalse(client.kwargs['verify'])

    def test_session_defaults(self):
        """Absent optional settings fall back the way the client expects."""
        client = self._run_session({'address': 'https://example.com'})

        self.assertIsNone(client.kwargs['username'])
        self.assertIsNone(client.kwargs['password'])
        self.assertTrue(client.kwargs['verify'])
        self.assertEqual('auto', client.kwargs['auth_type'])
        self.assertIsNone(client.kwargs['root_prefix'])

    def test_session_keeps_the_two_timeouts_apart(self):
        """Connect and read timeouts are separate settings, as in sushy.

        They used to be collapsed with max(), which handed the longer
        read timeout to connection attempts and threw away whatever
        [redfish]connect_timeout was configured.
        """
        self.config(connect_timeout=7, read_timeout=42, group='redfish')

        client = self._run_session()

        self.assertEqual(7, client.kwargs['connect_timeout'])
        self.assertEqual(42, client.kwargs['default_request_timeout'])

    def test_session_connect_timeout_is_not_raised_to_the_read_timeout(self):
        """Regression: max() discarded the smaller connect timeout."""
        self.config(connect_timeout=3, read_timeout=60, group='redfish')

        client = self._run_session()

        self.assertNotEqual(60, client.kwargs['connect_timeout'])
        self.assertEqual(3, client.kwargs['connect_timeout'])

    def test_session_honours_the_configured_retries(self):
        """The retry settings reach the async path too.

        Left unmapped, the async path ran on the connector's own
        defaults and gave up on an unreachable BMC sooner than the
        sushy path, however high the operator had set this.
        """
        self.config(connection_attempts=9, connection_retry_interval=7,
                    group='redfish')

        client = self._run_session()

        # attempts, not retries: the connector makes one attempt and
        # then this many more
        self.assertEqual(8, client.kwargs['server_side_retries'])
        self.assertEqual(7, client.kwargs['server_side_retries_delay'])

    def test_session_retries_match_the_attempts_the_sync_path_makes(self):
        """Both paths have to try the same number of times.

        connection_attempts counts attempts, server_side_retries counts
        the retries after the first attempt, so passing one straight
        into the other would buy an extra attempt.
        """
        self.config(connection_attempts=5, group='redfish')

        client = self._run_session()

        attempts = client.kwargs['server_side_retries'] + 1
        self.assertEqual(5, attempts)

    def test_session_single_attempt_means_no_retries(self):
        """The lowest the option allows must not ask for -1 retries."""
        self.config(connection_attempts=1, group='redfish')

        client = self._run_session()

        self.assertEqual(0, client.kwargs['server_side_retries'])

    def test_session_passes_the_tls_parameters(self):
        """A node's TLS settings reach the async client.

        parse_driver_info puts these in driver_info from
        redfish_tls_minimum_version / redfish_tls_ciphers, or the
        [redfish] defaults. Left unpassed, a node pinning a minimum
        version negotiated whatever the system policy allowed as soon
        as the driver moved onto the async path.
        """
        client = self._run_session(
            dict(self.driver_info, tls_min_version='1.3',
                 tls_ciphers='ECDHE+AESGCM'))

        self.assertEqual('1.3', client.kwargs['tls_min_version'])
        self.assertEqual('ECDHE+AESGCM', client.kwargs['tls_ciphers'])

    def test_session_tls_parameters_default_to_none(self):
        """Unset, the system crypto policy keeps deciding."""
        client = self._run_session()

        self.assertIsNone(client.kwargs['tls_min_version'])
        self.assertIsNone(client.kwargs['tls_ciphers'])

    def test_session_tls_parameters_follow_the_config(self):
        """The [redfish] defaults reach the async path via driver_info.

        End to end through the real parse_driver_info rather than a
        hand-built dict, since that is what wires the config defaults
        and the per-node overrides together.
        """
        self.config(tls_minimum_version='1.2',
                    tls_ciphers='ECDHE+AESGCM', group='redfish')
        node = {
            'uuid': uuidutils.generate_uuid(),
            'driver': 'redfish',
            'driver_info': {
                'redfish_address': 'https://example.com',
                'redfish_system_id': '/redfish/v1/Systems/1',
                'redfish_username': 'admin',
                'redfish_password': 'password',
            },
        }

        client = self._run_session(redfish_utils.parse_driver_info(node))

        self.assertEqual('1.2', client.kwargs['tls_min_version'])
        self.assertEqual('ECDHE+AESGCM', client.kwargs['tls_ciphers'])

    def test_session_node_tls_overrides_the_config(self):
        """A per-node setting wins over the [redfish] default."""
        self.config(tls_minimum_version='1.2', group='redfish')
        node = {
            'uuid': uuidutils.generate_uuid(),
            'driver': 'redfish',
            'driver_info': {
                'redfish_address': 'https://example.com',
                'redfish_system_id': '/redfish/v1/Systems/1',
                'redfish_username': 'admin',
                'redfish_password': 'password',
                'redfish_tls_minimum_version': '1.3',
            },
        }

        client = self._run_session(redfish_utils.parse_driver_info(node))

        self.assertEqual('1.3', client.kwargs['tls_min_version'])
