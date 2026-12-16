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

import datetime
import json
import time
from unittest import mock

from oslo_config import cfg
from oslo_utils import timeutils
import sushy

from ironic.common import exception
from ironic.common import states
from ironic.conductor import task_manager
from ironic.conductor import utils as manager_utils
from ironic.conf import CONF
from ironic.drivers.modules import deploy_utils
from ironic.drivers.modules.drac import firmware as drac_fw
from ironic.drivers.modules.redfish import firmware as redfish_fw
from ironic.drivers.modules.redfish import firmware_utils
from ironic.drivers.modules.redfish import utils as redfish_utils
from ironic import objects
from ironic.tests.unit.db import base as db_base
from ironic.tests.unit.db import utils as db_utils
from ironic.tests.unit.objects import utils as obj_utils

INFO_DICT = db_utils.get_test_redfish_info()


class RedfishFirmwareTestCase(db_base.DbTestCase):

    def setUp(self):
        super(RedfishFirmwareTestCase, self).setUp()
        self.config(enabled_bios_interfaces=['redfish'],
                    enabled_hardware_types=['redfish'],
                    enabled_power_interfaces=['redfish'],
                    enabled_boot_interfaces=['redfish-virtual-media'],
                    enabled_management_interfaces=['redfish'],
                    enabled_firmware_interfaces=['redfish'])
        self.node = obj_utils.create_test_node(
            self.context, driver='redfish', driver_info=INFO_DICT)
        # Reading the boot state before a reboot applying firmware is
        # covered by RedfishFirmwareVerifyTestCase.
        observe = mock.patch.object(redfish_fw.RedfishFirmware,
                                    '_observe_boot', autospec=True,
                                    return_value=None)
        observe.start()
        self.addCleanup(observe.stop)
        # Likewise, reading the firmware version before an update.
        read_version = mock.patch.object(redfish_fw.RedfishFirmware,
                                         '_read_firmware_version',
                                         autospec=True, return_value=None)
        self.read_version_mock = read_version.start()
        self.addCleanup(read_version.stop)

    def _mock_exc_fwup_side_effect(self, firmware_interface, node,
                                   update_service, settings_list):
        """Helper to simulate _execute_firmware_update behavior.

        The real _execute_firmware_update:
        1. Adds a task_monitor field to the settings
        2. Calls component-specific setup methods

        This helper replicates that behavior for tests that mock
        this method to avoid JSON serialization issues.

        :param firmware_interface: The firmware interface instance (unused,
                                   but passed by mock framework)
        :param node: The node being updated
        :param update_service: The update service
        :param settings_list: The settings list
        """
        settings_list[0]['task_monitor'] = '/redfish/v1/TaskService/Tasks/1'

        # Simulate component-specific setup that now happens inside
        # _execute_firmware_update
        fw_upd = settings_list[0]
        component = fw_upd.get('component', '')

        # Call the actual setup method based on component type
        # This ensures the driver_internal_info is set correctly
        if component == redfish_utils.BMC:
            firmware_interface._setup_bmc_update_monitoring(node, fw_upd)
        elif component.startswith(redfish_utils.NIC_COMPONENT_PREFIX):
            firmware_interface._setup_nic_update_monitoring(node)
        elif component == redfish_utils.BIOS:
            firmware_interface._setup_bios_update_monitoring(node)
        else:
            firmware_interface._setup_default_update_monitoring(node, fw_upd)

    def test_get_properties(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            properties = task.driver.get_properties()
            for prop in redfish_utils.COMMON_PROPERTIES:
                self.assertIn(prop, properties)

    @mock.patch.object(redfish_utils, 'parse_driver_info', autospec=True)
    def test_validate(self, mock_parse_driver_info):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.driver.firmware.validate(task)
            mock_parse_driver_info.assert_called_once_with(task.node)

    def test_update_clean_step_does_not_require_ramdisk(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            steps = task.driver.firmware.get_clean_steps(task)
        update = [step for step in steps if step['step'] == 'update']
        self.assertEqual(1, len(update))
        self.assertFalse(update[0]['requires_ramdisk'])

    def test_cache_firmware_clean_step_does_not_require_ramdisk(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            steps = task.driver.firmware.get_clean_steps(task)
        cache = [step for step in steps
                 if step['step'] == 'cache_firmware_components']
        self.assertEqual(1, len(cache))
        self.assertEqual(0, cache[0]['priority'])
        self.assertFalse(cache[0]['requires_ramdisk'])

    @mock.patch.object(redfish_utils, 'get_chassis', autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_cache_firmware_service_step(self, system_mock, manager_mock,
                                         chassis_mock):
        self.node.provision_state = states.SERVICING
        self.node.target_provision_state = states.ACTIVE
        self.node.save()
        system_mock.return_value.bios_version = '1.8.5'
        manager_mock.return_value.firmware_version = None
        chassis_mock.return_value.network_adapters.get_members.return_value = (
            [])
        with task_manager.acquire(self.context, self.node.uuid) as task:
            step = next(step for step in
                        task.driver.firmware.get_service_steps(task)
                        if step['step'] == 'cache_firmware_components')
            self.assertFalse(step['requires_ramdisk'])
            self.assertIsNone(
                task.driver.firmware.execute_service_step(task, step))
            bios = objects.FirmwareComponent.get(
                task.context, task.node.id, 'bios')
            self.assertEqual('1.8.5', bios.current_version)
            system_mock.return_value.bios_version = '1.8.6'
            task.driver.firmware.execute_service_step(task, step)
            bios = objects.FirmwareComponent.get(
                task.context, task.node.id, 'bios')
            self.assertEqual('1.8.6', bios.current_version)
            self.assertEqual(states.SERVICING, task.node.provision_state)
            self.assertEqual(states.ACTIVE, task.node.target_provision_state)

    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_cache_firmware_service_step_failure(self, system_mock):
        system_mock.side_effect = exception.RedfishError(error='Unavailable')
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.assertRaises(
                exception.RedfishError,
                task.driver.firmware.execute_service_step, task,
                {'interface': 'firmware', 'step': 'cache_firmware_components'})

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(redfish_utils, 'get_chassis', autospec=True)
    @mock.patch.object(objects.FirmwareComponentList,
                       'sync_firmware_components', autospec=True)
    def test_missing_all_components(self, sync_fw_cmp_mock, chassis_mock,
                                    manager_mock, system_mock, log_mock):

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            system_mock.return_value.identity = "System1"
            manager_mock.return_value.identity = "Manager1"
            system_mock.return_value.bios_version = None
            manager_mock.return_value.firmware_version = None

            netadp = mock.MagicMock()
            netadp.get_members.return_value = []
            chassis_mock.return_value.network_adapters = netadp

            self.assertRaises(exception.UnsupportedDriverExtension,
                              task.driver.firmware.cache_firmware_components,
                              task)

            sync_fw_cmp_mock.assert_not_called()
            error_msg = (
                'Cannot retrieve firmware for node %s: '
                'no supported components'
                % self.node.uuid)
            log_mock.error.assert_called_once_with(error_msg)

            debug_calls = [
                mock.call('Could not retrieve BiosVersion in node '
                          '%(node_uuid)s system %(system)s',
                          {'node_uuid': self.node.uuid,
                           'system': "System1"}),
                mock.call('Could not retrieve FirmwareVersion in node '
                          '%(node_uuid)s manager %(manager)s',
                          {'node_uuid': self.node.uuid,
                           'manager': "Manager1"}),
                mock.call('Could not retrieve Firmware Package Version '
                          'from NetworkAdapters on node %(node_uuid)s',
                          {'node_uuid': self.node.uuid})]
            log_mock.debug.assert_has_calls(debug_calls)

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(objects.FirmwareComponentList,
                       'sync_firmware_components', autospec=True)
    @mock.patch.object(objects, 'FirmwareComponent', spec_set=True,
                       autospec=True)
    def test_missing_bios_component(self, fw_cmp_mock, sync_fw_cmp_mock,
                                    manager_mock, system_mock, log_mock):
        create_list = [{'component': 'bmc', 'current_version': 'v1.0.0',
                        'vendor': None, 'model': 'BMC Model',
                        'serial_number': None}]
        sync_fw_cmp_mock.return_value = (
            create_list, [], []
        )

        bmc_component = {'component': 'bmc', 'current_version': 'v1.0.0',
                         'vendor': None, 'model': 'BMC Model',
                         'serial_number': None, 'node_id': self.node.id}

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            system_mock.return_value.identity = "System1"
            system_mock.return_value.bios_version = None
            manager_mock.return_value.firmware_version = "v1.0.0"
            manager_mock.return_value.model = "BMC Model"

            task.driver.firmware.cache_firmware_components(task)
            system_mock.assert_called_once_with(task.node)

            log_mock.debug.assert_any_call(
                'Could not retrieve BiosVersion in node '
                '%(node_uuid)s system %(system)s',
                {'node_uuid': self.node.uuid, 'system': 'System1'})
            sync_fw_cmp_mock.assert_called_once_with(
                task.context, task.node.id,
                [{'component': 'bmc', 'current_version': 'v1.0.0',
                  'vendor': None, 'model': 'BMC Model',
                  'serial_number': None}])
            self.assertTrue(fw_cmp_mock.called)
            fw_cmp_mock.assert_called_once_with(task.context, **bmc_component)

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(objects.FirmwareComponentList,
                       'sync_firmware_components', autospec=True)
    @mock.patch.object(objects, 'FirmwareComponent', spec_set=True,
                       autospec=True)
    def test_missing_bmc_component(self, fw_cmp_mock, sync_fw_cmp_mock,
                                   manager_mock, system_mock, log_mock):
        create_list = [{'component': 'bios', 'current_version': 'v1.0.0',
                        'vendor': None, 'model': None, 'serial_number': None}]
        sync_fw_cmp_mock.return_value = (
            create_list, [], []
        )

        bios_component = {'component': 'bios', 'current_version': 'v1.0.0',
                          'vendor': None, 'model': None,
                          'serial_number': None, 'node_id': self.node.id}

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            manager_mock.return_value.identity = "Manager1"
            manager_mock.return_value.firmware_version = None
            system_mock.return_value.bios_version = "v1.0.0"
            task.driver.firmware.cache_firmware_components(task)

            log_mock.debug.assert_any_call(
                'Could not retrieve FirmwareVersion in node '
                '%(node_uuid)s manager %(manager)s',
                {'node_uuid': self.node.uuid, 'manager': "Manager1"})
            system_mock.assert_called_once_with(task.node)
            sync_fw_cmp_mock.assert_called_once_with(
                task.context, task.node.id,
                [{'component': 'bios', 'current_version': 'v1.0.0',
                  'vendor': None, 'model': None, 'serial_number': None}])
            self.assertTrue(fw_cmp_mock.called)
            fw_cmp_mock.assert_called_once_with(task.context, **bios_component)

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(redfish_utils, 'get_chassis', autospec=True)
    @mock.patch.object(objects, 'FirmwareComponentList', autospec=True)
    @mock.patch.object(objects, 'FirmwareComponent', spec_set=True,
                       autospec=True)
    def test_create_all_components(self, fw_cmp_mock, fw_cmp_list_mock,
                                   chassis_mock, manager_mock, system_mock,
                                   log_mock):
        create_list = [
            {'component': 'bios', 'current_version': 'v1.0.0',
             'vendor': None, 'model': None, 'serial_number': None},
            {'component': 'bmc', 'current_version': 'v1.0.0',
             'vendor': None, 'model': 'BMC Model', 'serial_number': None},
            {'component': 'nic:NIC1', 'current_version': '1',
             'vendor': 'Acme', 'model': 'NIC-X', 'serial_number': None},
        ]
        fw_cmp_list_mock.sync_firmware_components.return_value = (
            create_list, [], []
        )

        bios_component = {'component': 'bios', 'current_version': 'v1.0.0',
                          'vendor': None, 'model': None,
                          'serial_number': None, 'node_id': self.node.id}

        bmc_component = {'component': 'bmc', 'current_version': 'v1.0.0',
                         'vendor': None, 'model': 'BMC Model',
                         'serial_number': None, 'node_id': self.node.id}

        nic_component = {'component': 'nic:NIC1', 'current_version': '1',
                         'vendor': 'Acme', 'model': 'NIC-X',
                         'serial_number': None, 'node_id': self.node.id}

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            manager_mock.return_value.firmware_version = "v1.0.0"
            manager_mock.return_value.model = "BMC Model"
            system_mock.return_value.bios_version = "v1.0.0"
            chassis_mock
            netadp_ctrl = mock.MagicMock()
            netadp_ctrl.firmware_package_version = "1"
            netadp = mock.MagicMock()
            netadp.identity = 'NIC1'
            netadp.serial_number = None
            netadp.manufacturer = 'Acme'
            netadp.model = 'NIC-X'
            netadp.controllers = [netadp_ctrl]
            net_adapters = mock.MagicMock()
            net_adapters.get_members.return_value = [netadp]
            chassis_mock.return_value.network_adapters = net_adapters
            task.driver.firmware.cache_firmware_components(task)

            log_mock.warning.assert_not_called()
            log_mock.debug.assert_called_once_with(
                'Using Identity %(identity)s for '
                'NetworkAdapter %(net_adp_id)s',
                {'identity': 'NIC1', 'net_adp_id': 'NIC1'})
            system_mock.assert_called_once_with(task.node)
            fw_cmp_list_mock.sync_firmware_components.assert_called_once_with(
                task.context, task.node.id,
                [{'component': 'bios', 'current_version': 'v1.0.0',
                  'vendor': None, 'model': None, 'serial_number': None},
                 {'component': 'bmc', 'current_version': 'v1.0.0',
                  'vendor': None, 'model': 'BMC Model', 'serial_number': None},
                 {'component': 'nic:NIC1', 'current_version': '1',
                  'vendor': 'Acme', 'model': 'NIC-X', 'serial_number': None}])
            fw_cmp_calls = [
                mock.call(task.context, **bios_component),
                mock.call().create(),
                mock.call(task.context, **bmc_component),
                mock.call().create(),
                mock.call(task.context, **nic_component),
                mock.call().create()
            ]
            fw_cmp_mock.assert_has_calls(fw_cmp_calls)

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_chassis', autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(objects, 'FirmwareComponentList', autospec=True)
    def test_get_chassis_redfish_error(self, sync_fw_cmp_mock, system_mock,
                                       manager_mock, chassis_mock, log_mock):
        system_mock.return_value.identity = "System1"
        system_mock.return_value.bios_version = '1.0.0'
        manager_mock.return_value.identity = "Manager1"
        manager_mock.return_value.firmware_version = '1.0.0'

        chassis_mock.side_effect = exception.RedfishError('not found')

        sync_fw_cmp_mock.sync_firmware_components.return_value = (
            [{'component': 'bios', 'current_version': '1.0.0'},
             {'component': 'bmc', 'current_version': '1.0.0'},],
            [], [])

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.driver.firmware.cache_firmware_components(task)

        log_mock.debug.assert_any_call(
            'No chassis available to retrieve NetworkAdapters firmware '
            'information on node %(node_uuid)s',
            {'node_uuid': self.node.uuid}
        )

    @mock.patch.object(redfish_fw.RedfishFirmware, 'retrieve_nic_components',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__read_firmware_components_types(self, system_mock, manager_mock,
                                             nics_mock):
        system_mock.return_value.bios_version = '1.0'
        manager_mock.return_value.firmware_version = '2.0'
        nics_mock.return_value = [
            {'component': 'nic:NIC.1', 'current_version': '3.0'}]
        firmware = redfish_fw.RedfishFirmware()
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            components = firmware._read_firmware_components(task)
            self.assertEqual(['bios', 'bmc', 'nic:NIC.1'],
                             [c['component'] for c in components])

            # Only what is asked for is read
            manager_mock.reset_mock()
            nics_mock.reset_mock()
            components = firmware._read_firmware_components(
                task, types=(redfish_utils.BIOS,))
            self.assertEqual([{'component': 'bios', 'current_version': '1.0',
                               'vendor': None, 'model': None,
                               'serial_number': None}], components)
            manager_mock.assert_not_called()
            nics_mock.assert_not_called()

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(objects, 'FirmwareComponentList', autospec=True)
    def test_retrieve_nic_components_redfish_connection_error(
            self, sync_fw_cmp_mock, manager_mock, system_mock, log_mock):
        """Test that RedfishConnectionError during NIC retrieval is handled."""
        system_mock.return_value.identity = "System1"
        system_mock.return_value.bios_version = '1.0.0'
        manager_mock.return_value.identity = "Manager1"
        manager_mock.return_value.firmware_version = '1.0.0'

        sync_fw_cmp_mock.sync_firmware_components.return_value = (
            [{'component': 'bios', 'current_version': '1.0.0'},
             {'component': 'bmc', 'current_version': '1.0.0'}],
            [], [])

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            with mock.patch.object(task.driver.firmware,
                                   'retrieve_nic_components',
                                   autospec=True) as mock_retrieve:
                connection_error = exception.RedfishError(
                    'Connection failed')
                mock_retrieve.side_effect = connection_error

                task.driver.firmware.cache_firmware_components(task)

        # Verify warning log for exception is called
        log_mock.warning.assert_any_call(
            'Unable to access NetworkAdapters on node %(node_uuid)s, '
            'Error: %(error)s',
            {'node_uuid': self.node.uuid, 'error': connection_error}
        )

        # Verify debug log for empty NIC list is NOT called
        # (since we caught an exception, not an empty list)
        debug_calls = [call for call in log_mock.debug.call_args_list
                       if 'Could not retrieve Firmware Package Version from '
                          'NetworkAdapters' in str(call)]
        self.assertEqual(len(debug_calls), 0)

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(objects, 'FirmwareComponentList', autospec=True)
    def test_retrieve_nic_components_sushy_bad_request_error(
            self, sync_fw_cmp_mock, manager_mock, system_mock, log_mock):
        """Test that sushy BadRequestError during NIC retrieval is handled."""
        system_mock.return_value.identity = "System1"
        system_mock.return_value.bios_version = '1.0.0'
        manager_mock.return_value.identity = "Manager1"
        manager_mock.return_value.firmware_version = '1.0.0'

        sync_fw_cmp_mock.sync_firmware_components.return_value = (
            [{'component': 'bios', 'current_version': '1.0.0'},
             {'component': 'bmc', 'current_version': '1.0.0'}],
            [], [])

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            with mock.patch.object(task.driver.firmware,
                                   'retrieve_nic_components',
                                   autospec=True) as mock_retrieve:
                bad_request_error = sushy.exceptions.BadRequestError(
                    method='GET', url='/redfish/v1/Chassis/1/NetworkAdapters',
                    response=mock.Mock(status_code=400))
                mock_retrieve.side_effect = bad_request_error

                task.driver.firmware.cache_firmware_components(task)

        # Verify warning log for exception is called
        log_mock.warning.assert_any_call(
            'Unable to access NetworkAdapters on node %(node_uuid)s, '
            'Error: %(error)s',
            {'node_uuid': self.node.uuid, 'error': bad_request_error}
        )

        # Verify debug log for empty NIC list is NOT called
        # (since we caught an exception, not an empty list)
        debug_calls = [call for call in log_mock.debug.call_args_list
                       if 'Could not retrieve Firmware Package Version from '
                          'NetworkAdapters' in str(call)]
        self.assertEqual(len(debug_calls), 0)

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(objects, 'FirmwareComponentList', autospec=True)
    def test_retrieve_nic_components_sushy_missing_attribute_error(
            self, sync_fw_cmp_mock, manager_mock, system_mock, log_mock):
        """Test that MissingAttributeError during NIC retrieval is handled."""
        system_mock.return_value.identity = "System1"
        system_mock.return_value.bios_version = '1.0.0'
        manager_mock.return_value.identity = "Manager1"
        manager_mock.return_value.firmware_version = '1.0.0'

        sync_fw_cmp_mock.sync_firmware_components.return_value = (
            [{'component': 'bios', 'current_version': '1.0.0'},
             {'component': 'bmc', 'current_version': '1.0.0'}],
            [], [])

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            with mock.patch.object(task.driver.firmware,
                                   'retrieve_nic_components',
                                   autospec=True) as mock_retrieve:
                missing_attr_error = sushy.exceptions.MissingAttributeError(
                    attribute='NetworkAdapters',
                    resource='/redfish/v1/Chassis/1')
                mock_retrieve.side_effect = missing_attr_error

                task.driver.firmware.cache_firmware_components(task)

        # Verify warning log for exception is called
        log_mock.warning.assert_any_call(
            'Unable to access NetworkAdapters on node %(node_uuid)s, '
            'Error: %(error)s',
            {'node_uuid': self.node.uuid, 'error': missing_attr_error}
        )

        # Verify debug log for empty NIC list is NOT called
        # (since we caught an exception, not an empty list)
        debug_calls = [call for call in log_mock.debug.call_args_list
                       if 'Could not retrieve Firmware Package Version from '
                          'NetworkAdapters' in str(call)]
        self.assertEqual(len(debug_calls), 0)

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(redfish_utils, 'get_chassis', autospec=True)
    @mock.patch.object(objects, 'FirmwareComponentList', autospec=True)
    @mock.patch.object(objects, 'FirmwareComponent', spec_set=True,
                       autospec=True)
    def test_retrieve_nic_components_invalid_firmware_version(
            self, fw_cmp_mock, fw_cmp_list, chassis_mock, manager_mock,
            system_mock, log_mock):
        """Test that NIC components with missing versions are skipped."""
        for invalid_version in [None, ""]:
            fw_cmp_list.reset_mock()
            fw_cmp_mock.reset_mock()
            log_mock.reset_mock()

            create_list = [
                {'component': 'bios', 'current_version': 'v1.0.0',
                 'vendor': None, 'model': None, 'serial_number': None},
                {'component': 'bmc', 'current_version': 'v1.0.0',
                 'vendor': None, 'model': 'BMC Model', 'serial_number': None},
            ]
            fw_cmp_list.sync_firmware_components.return_value = (
                create_list, [], []
            )

            bios_component = {'component': 'bios',
                              'current_version': 'v1.0.0',
                              'vendor': None, 'model': None,
                              'serial_number': None, 'node_id': self.node.id}

            bmc_component = {'component': 'bmc', 'current_version': 'v1.0.0',
                             'vendor': None, 'model': 'BMC Model',
                             'serial_number': None, 'node_id': self.node.id}

            with task_manager.acquire(self.context, self.node.uuid,
                                      shared=True) as task:
                manager_mock.return_value.firmware_version = "v1.0.0"
                manager_mock.return_value.model = "BMC Model"
                system_mock.return_value.bios_version = "v1.0.0"

                netadp_ctrl = mock.MagicMock()
                netadp_ctrl.firmware_package_version = invalid_version
                netadp = mock.MagicMock()
                netadp.identity = 'NIC1'
                netadp.controllers = [netadp_ctrl]
                net_adapters = mock.MagicMock()
                net_adapters.get_members.return_value = [netadp]
                chassis_mock.return_value.network_adapters = net_adapters
                task.driver.firmware.cache_firmware_components(task)

                fw_cmp_list.sync_firmware_components.assert_called_once_with(
                    task.context, task.node.id,
                    [{'component': 'bios', 'current_version': 'v1.0.0',
                      'vendor': None, 'model': None, 'serial_number': None},
                     {'component': 'bmc', 'current_version': 'v1.0.0',
                      'vendor': None, 'model': 'BMC Model',
                      'serial_number': None}])

                fw_cmp_calls = [
                    mock.call(task.context, **bios_component),
                    mock.call().create(),
                    mock.call(task.context, **bmc_component),
                    mock.call().create()
                ]
                fw_cmp_mock.assert_has_calls(fw_cmp_calls)
                log_mock.warning.assert_not_called()

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(redfish_utils, 'get_chassis', autospec=True)
    @mock.patch.object(objects, 'FirmwareComponentList', autospec=True)
    def test_retrieve_nic_components_network_adapters_none(
            self, fw_cmp_list, chassis_mock, manager_mock,
            system_mock, log_mock):
        """Test that None network_adapters is handled gracefully."""
        fw_cmp_list.sync_firmware_components.return_value = (
            [{'component': 'bios', 'current_version': '1.0.0'},
             {'component': 'bmc', 'current_version': '1.0.0'}],
            [], [])

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            system_mock.return_value.bios_version = '1.0.0'
            manager_mock.return_value.firmware_version = '1.0.0'
            # network_adapters is None
            chassis_mock.return_value.network_adapters = None

            task.driver.firmware.cache_firmware_components(task)

        # Should log at debug level, not warning
        log_mock.debug.assert_any_call(
            'NetworkAdapters not available on chassis for '
            'node %(node_uuid)s',
            {'node_uuid': self.node.uuid}
        )
        log_mock.warning.assert_not_called()

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(redfish_utils, 'get_chassis', autospec=True)
    @mock.patch.object(objects, 'FirmwareComponentList', autospec=True)
    def test_retrieve_nic_components_missing_attribute_error(
            self, fw_cmp_list, chassis_mock, manager_mock,
            system_mock, log_mock):
        """Test that MissingAttributeError is handled gracefully."""
        fw_cmp_list.sync_firmware_components.return_value = (
            [{'component': 'bios', 'current_version': '1.0.0'},
             {'component': 'bmc', 'current_version': '1.0.0'}],
            [], [])

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            system_mock.return_value.bios_version = '1.0.0'
            manager_mock.return_value.firmware_version = '1.0.0'
            # network_adapters raises MissingAttributeError
            type(chassis_mock.return_value).network_adapters = (
                mock.PropertyMock(
                    side_effect=sushy.exceptions.MissingAttributeError))

            task.driver.firmware.cache_firmware_components(task)

        # Should log at debug level, not warning
        log_mock.debug.assert_any_call(
            'NetworkAdapters not available on chassis for '
            'node %(node_uuid)s',
            {'node_uuid': self.node.uuid}
        )
        log_mock.warning.assert_not_called()

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(redfish_utils, 'get_chassis', autospec=True)
    @mock.patch.object(objects, 'FirmwareComponentList', autospec=True)
    @mock.patch.object(objects, 'FirmwareComponent', spec_set=True,
                       autospec=True)
    def test_retrieve_nic_components_serial_number(
            self, fw_cmp_mock, fw_cmp_list, chassis_mock, manager_mock,
            system_mock, log_mock):
        """Test NIC component retrieval uses serial number for HPE systems.

        HPE systems can have NetworkAdapter IDs that change after reboot,
        so we use the SerialNumber when available for stable identification.
        """
        create_list = [
            {'component': 'bios', 'current_version': 'v1.0.0',
             'vendor': None, 'model': None, 'serial_number': None},
            {'component': 'bmc', 'current_version': 'v1.0.0',
             'vendor': None, 'model': 'BMC Model', 'serial_number': None},
            {'component': 'nic:SN12345', 'current_version': '1.2.3',
             'vendor': 'Acme', 'model': 'NIC-A', 'serial_number': 'SN12345'},
            {'component': 'nic:NIC2', 'current_version': '1.2.4',
             'vendor': 'Acme', 'model': 'NIC-B', 'serial_number': None},
        ]
        fw_cmp_list.sync_firmware_components.return_value = (
            create_list, [], []
        )

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            manager_mock.return_value.firmware_version = "v1.0.0"
            manager_mock.return_value.model = "BMC Model"
            system_mock.return_value.bios_version = "v1.0.0"

            # First NIC: has serial number - should use serial number
            netadp_ctrl1 = mock.MagicMock()
            netadp_ctrl1.firmware_package_version = "1.2.3"
            netadp1 = mock.MagicMock()
            netadp1.identity = 'NIC1'
            netadp1.serial_number = 'SN12345'
            netadp1.manufacturer = 'Acme'
            netadp1.model = 'NIC-A'
            netadp1.controllers = [netadp_ctrl1]

            # Second NIC: no serial number - should fall back to identity
            netadp_ctrl2 = mock.MagicMock()
            netadp_ctrl2.firmware_package_version = "1.2.4"
            netadp2 = mock.MagicMock()
            netadp2.identity = 'NIC2'
            netadp2.serial_number = None
            netadp2.manufacturer = 'Acme'
            netadp2.model = 'NIC-B'
            netadp2.controllers = [netadp_ctrl2]

            net_adapters = mock.MagicMock()
            net_adapters.get_members.return_value = [netadp1, netadp2]
            chassis_mock.return_value.network_adapters = net_adapters

            task.driver.firmware.cache_firmware_components(task)

            # Verify components include serial number for first NIC
            fw_cmp_list.sync_firmware_components.assert_called_once_with(
                task.context, task.node.id,
                [{'component': 'bios', 'current_version': 'v1.0.0',
                  'vendor': None, 'model': None, 'serial_number': None},
                 {'component': 'bmc', 'current_version': 'v1.0.0',
                  'vendor': None, 'model': 'BMC Model', 'serial_number': None},
                 {'component': 'nic:SN12345', 'current_version': '1.2.3',
                  'vendor': 'Acme', 'model': 'NIC-A',
                  'serial_number': 'SN12345'},
                 {'component': 'nic:NIC2', 'current_version': '1.2.4',
                  'vendor': 'Acme', 'model': 'NIC-B', 'serial_number': None}])

            # Verify debug log was called for serial number usage
            log_mock.debug.assert_any_call(
                'Using SerialNumber %(serial_number)s for '
                'NetworkAdapter %(net_adp_id)s',
                {'serial_number': 'SN12345', 'net_adp_id': 'NIC1'})


    @mock.patch.object(redfish_utils, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, '_get_connection', autospec=True)
    def test_missing_updateservice(self, conn_mock, log_mock):
        settings = [{'component': 'bmc', 'url': 'http://upfwbmc/v2.0.0'}]
        conn_mock.side_effect = sushy.exceptions.MissingAttributeError(
            attribute='UpdateService', resource='redfish/v1')
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            error_msg = ('The attribute UpdateService is missing from the '
                         'resource redfish/v1')
            self.assertRaisesRegex(
                exception.RedfishError, error_msg,
                task.driver.firmware.update,
                task, settings)

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system_collection', autospec=True)
    def test_missing_simple_update_action(self, get_systems_collection_mock,
                                          update_service_mock, log_mock):
        settings = [{'component': 'bmc', 'url': 'http://upfwbmc/v2.0.0'}]
        update_service = update_service_mock.return_value
        update_service.simple_update.side_effect = \
            sushy.exceptions.MissingAttributeError(
                attribute='#UpdateService.SimpleUpdate',
                resource='redfish/v1/UpdateService')
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:

            self.assertRaises(
                exception.RedfishError,
                task.driver.firmware.update,
                task, settings)
            expected_err_msg = (
                'The attribute #UpdateService.SimpleUpdate is missing '
                'from the resource redfish/v1/UpdateService')
            log_mock.error.assert_called_once_with(
                'The attribute #UpdateService.SimpleUpdate is missing '
                'on node %(node)s. Error: %(error)s',
                {'node': self.node.uuid, 'error': expected_err_msg})

            component = settings[0].get('component')
            url = settings[0].get('url')

            log_call = [
                mock.call('Updating Firmware on node %(node_uuid)s '
                          'with settings %(settings)s',
                          {'node_uuid': self.node.uuid,
                           'settings': settings}),
                mock.call('For node %(node)s serving firmware for '
                          '%(component)s from original location %(url)s',
                          {'node': self.node.uuid,
                           'component': component, 'url': url}),
                mock.call('Applying new firmware %(url)s for '
                          '%(component)s on node %(node_uuid)s',
                          {'url': url, 'component': component,
                           'node_uuid': self.node.uuid})
            ]
            log_mock.debug.assert_has_calls(log_call)

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    def _test_invalid_settings(self, log_mock):
        step = self.node.clean_step
        settings = step['argsinfo'].get('settings', None)
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            self.assertRaises(
                exception.InvalidParameterValue,
                task.driver.firmware.update,
                task, settings)
            log_mock.debug.assert_not_called()

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    def _test_invalid_settings_service(self, log_mock):
        step = self.node.service_step
        settings = step['argsinfo'].get('settings', None)
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            self.assertRaises(
                exception.InvalidParameterValue,
                task.driver.firmware.update,
                task, settings)
            log_mock.debug.assert_not_called()

    def test_invalid_component_in_settings(self):
        argsinfo = {'settings': [
            {'component': 'something', 'url': 'https://nic-update/v1.1.0'}
        ]}
        self.node.clean_step = {'priority': 100, 'interface': 'firmware',
                                'step': 'update',
                                'argsinfo': argsinfo}
        self.node.save()
        self._test_invalid_settings()

    def test_invalid_component_in_settings_service(self):
        argsinfo = {'settings': [
            {'component': 'something', 'url': 'https://nic-update/v1.1.0'}
        ]}
        self.node.service_step = {'priority': 100, 'interface': 'firmware',
                                  'step': 'update',
                                  'argsinfo': argsinfo}
        self.node.save()
        self._test_invalid_settings_service()

    def test_missing_required_field_in_settings(self):
        argsinfo = {'settings': [
            {'url': 'https://nic-update/v1.1.0'},
            {'component': "bmc"}
        ]}
        self.node.clean_step = {'priority': 100, 'interface': 'firmware',
                                'step': 'update',
                                'argsinfo': argsinfo}
        self.node.save()
        self._test_invalid_settings()

    def test_missing_required_field_in_settings_service(self):
        argsinfo = {'settings': [
            {'url': 'https://nic-update/v1.1.0'},
            {'component': "bmc"}
        ]}
        self.node.service_step = {'priority': 100, 'interface': 'firmware',
                                  'step': 'update',
                                  'argsinfo': argsinfo}
        self.node.save()
        self._test_invalid_settings_service()

    def test_empty_settings(self):
        argsinfo = {'settings': []}
        self.node.clean_step = {'priority': 100, 'interface': 'firmware',
                                'step': 'update',
                                'argsinfo': argsinfo}
        self.node.save()
        self._test_invalid_settings()

    def test_empty_settings_service(self):
        argsinfo = {'settings': []}
        self.node.service_step = {'priority': 100, 'interface': 'firmware',
                                  'step': 'update',
                                  'argsinfo': argsinfo}
        self.node.save()
        self._test_invalid_settings_service()

    @mock.patch.object(time, 'sleep', lambda seconds: None)
    def _generate_new_driver_internal_info(self, components=[], invalid=False,
                                           add_wait=False, wait=1):
        bmc_component = {'component': 'bmc', 'url': 'https://bmc/v1.0.1'}
        bios_component = {'component': 'bios', 'url': 'https://bios/v1.0.1'}
        if add_wait:
            wait_start_time = timeutils.utcnow() -\
                datetime.timedelta(minutes=1)
            bmc_component['wait_start_time'] = wait_start_time.isoformat()
            bios_component['wait_start_time'] = wait_start_time.isoformat()
            bmc_component['wait'] = wait
            bios_component['wait'] = wait

        self.node.clean_step = {'priority': 100, 'interface': 'firmware',
                                'step': 'update',
                                'argsinfo': {'settings': []}}

        updates = []
        if 'bmc' in components:
            self.node.clean_step['argsinfo']['settings'].append(
                bmc_component)
            bmc_component['task_monitor'] = '/task/1'
            updates.append(bmc_component)
        if 'bios' in components:
            self.node.clean_step['argsinfo']['settings'].append(
                bios_component)
            bios_component['task_monitor'] = '/task/2'
            updates.append(bios_component)

        if invalid:
            self.node.provision_state = states.CLEANING
            self.node.driver_internal_info = {'something': 'else'}
        else:
            self.node.provision_state = states.CLEANING
            self.node.driver_internal_info = {
                'redfish_fw_updates': updates,
            }
        self.node.save()

    def _generate_new_driver_internal_info_service(self, components=[],
                                                   invalid=False,
                                                   add_wait=False, wait=1):
        bmc_component = {'component': 'bmc', 'url': 'https://bmc/v1.0.1'}
        bios_component = {'component': 'bios', 'url': 'https://bios/v1.0.1'}
        if add_wait:
            wait_start_time = timeutils.utcnow() -\
                datetime.timedelta(minutes=1)
            bmc_component['wait_start_time'] = wait_start_time.isoformat()
            bios_component['wait_start_time'] = wait_start_time.isoformat()
            bmc_component['wait'] = wait
            bios_component['wait'] = wait

        self.node.service_step = {'priority': 100, 'interface': 'firmware',
                                  'step': 'update',
                                  'argsinfo': {'settings': []}}

        updates = []
        if 'bmc' in components:
            self.node.service_step['argsinfo']['settings'].append(
                bmc_component)
            bmc_component['task_monitor'] = '/task/1'
            updates.append(bmc_component)
        if 'bios' in components:
            self.node.service_step['argsinfo']['settings'].append(
                bios_component)
            bios_component['task_monitor'] = '/task/2'
            updates.append(bios_component)

        if invalid:
            self.node.provision_state = states.SERVICING
            self.node.driver_internal_info = {'something': 'else'}
        else:
            self.node.provision_state = states.SERVICING
            self.node.driver_internal_info = {
                'redfish_fw_updates': updates,
            }
        self.node.save()

    @mock.patch.object(task_manager, 'acquire', autospec=True)
    def _test__query_methods(self, acquire_mock):
        firmware = redfish_fw.RedfishFirmware()
        mock_manager = mock.Mock()
        node_list = [(self.node.uuid, 'redfish', '',
                      self.node.driver_internal_info)]
        mock_manager.iter_nodes.return_value = node_list
        task = mock.Mock(node=self.node,
                         driver=mock.Mock(firmware=firmware))
        acquire_mock.return_value = mock.MagicMock(
            __enter__=mock.MagicMock(return_value=task))

        firmware._check_node_redfish_firmware_update = mock.Mock()
        firmware._clear_updates = mock.Mock()

        # _query_update_status
        firmware._query_update_status(mock_manager, self.context)
        if not self.node.driver_internal_info.get('redfish_fw_updates'):
            firmware._check_node_redfish_firmware_update.assert_not_called()
        else:
            firmware._check_node_redfish_firmware_update.\
                assert_called_once_with(task)

        # _query_update_failed
        firmware._query_update_failed(mock_manager, self.context)
        if not self.node.driver_internal_info.get('redfish_fw_updates'):
            firmware._clear_updates.assert_not_called()
        else:
            firmware._clear_updates.assert_called_once_with(self.node)

    def test_redfish_fw_updates(self):
        self._generate_new_driver_internal_info(['bmc'])
        self._test__query_methods()

    def test__query_update_failed_without_maintenance(self):
        # A failed deployment does not set maintenance, and the updates it
        # leaves must be discarded too.
        firmware = redfish_fw.RedfishFirmware()
        mock_manager = mock.Mock()
        mock_manager.iter_nodes.return_value = []

        firmware._query_update_failed(mock_manager, self.context)

        filters = mock_manager.iter_nodes.call_args.kwargs['filters']
        self.assertNotIn('maintenance', filters)
        self.assertEqual([states.CLEANFAIL, states.DEPLOYFAIL,
                          states.SERVICEFAIL], filters['provision_state_in'])

    @mock.patch.object(manager_utils, 'deploying_error_handler',
                       autospec=True)
    @mock.patch.object(manager_utils, 'servicing_error_handler',
                       autospec=True)
    @mock.patch.object(manager_utils, 'cleaning_error_handler', autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test__check_node_redfish_firmware_update_other_step(
            self, update_service_mock, power_mock, clean_error_mock,
            service_error_mock, deploy_error_mock):
        # Updates left by an operation that ended without clearing them,
        # while the node waits in another step, are discarded.
        firmware = redfish_fw.RedfishFirmware()
        other = {'interface': 'deploy', 'step': 'erase_devices'}
        cases = [
            (states.CLEANWAIT, {'clean_step': other}),
            (states.DEPLOYWAIT, {'deploy_step': other}),
            (states.SERVICEWAIT, {'service_step': other}),
            (states.DEPLOYWAIT, {}),
        ]
        for provision_state, steps in cases:
            with self.subTest(provision_state=provision_state, steps=steps):
                self.node.provision_state = provision_state
                self.node.clean_step = steps.get('clean_step', {})
                self.node.deploy_step = steps.get('deploy_step', {})
                self.node.service_step = steps.get('service_step', {})
                self.node.driver_internal_info = {
                    'redfish_fw_updates': [
                        {'component': 'bios', 'url': 'http://fw/bios.bin',
                         'task_monitor': '/tasks/1'}],
                    'redfish_fw_update_start_time':
                        timeutils.utcnow().isoformat(),
                }
                self.node.save()

                with task_manager.acquire(self.context, self.node.uuid,
                                          shared=False) as task:
                    firmware._check_node_redfish_firmware_update(task)

                self.node.refresh()
                self.assertNotIn('redfish_fw_updates',
                                 self.node.driver_internal_info)
                self.assertNotIn('redfish_fw_update_start_time',
                                 self.node.driver_internal_info)
        update_service_mock.assert_not_called()
        power_mock.assert_not_called()
        clean_error_mock.assert_not_called()
        service_error_mock.assert_not_called()
        deploy_error_mock.assert_not_called()

    def test_redfish_fw_updates_empty(self):
        self._generate_new_driver_internal_info(invalid=True)
        self._test__query_methods()

    def _test__check_node_redfish_firmware_update(self):
        firmware = redfish_fw.RedfishFirmware()
        firmware._continue_updates = mock.Mock()
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.upgrade_lock = mock.Mock()
            task.process_event = mock.Mock()
            firmware._check_node_redfish_firmware_update(task)
            return task, firmware

    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_check_calls_touch_provisioning(self, mock_task_monitor,
                                            mock_get_update_service):
        """Test _check_node_redfish_firmware_update calls touch_provisioning.

        This prevents heartbeat timeouts for firmware updates that don't
        require the ramdisk agent (requires_ramdisk=False). By calling
        touch_provisioning on each poll, we keep provision_updated_at fresh.
        """
        self._generate_new_driver_internal_info(['bmc'])

        # Mock task still in progress
        mock_task_monitor.return_value.is_processing = True
        mock_task_monitor.return_value.get_task.return_value.task_state = \
            sushy.TASK_STATE_RUNNING

        firmware = redfish_fw.RedfishFirmware()
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            with mock.patch.object(task.node, 'touch_provisioning',
                                   autospec=True) as mock_touch:
                firmware._check_node_redfish_firmware_update(task)

                # Verify touch_provisioning was called
                mock_touch.assert_called_once_with()

    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_check_skips_touch_provisioning_on_conn_error(
            self, mock_get_update_service):
        """Test touch_provisioning is NOT called when BMC connection fails.

        When the BMC is unresponsive, we should NOT update
        provision_updated_at. This ensures the process eventually times
        out if the BMC never recovers, rather than being kept alive.
        """
        self._generate_new_driver_internal_info(['bmc'])

        # Mock connection error
        mock_get_update_service.side_effect = exception.RedfishConnectionError(
            'Connection failed')

        firmware = redfish_fw.RedfishFirmware()
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            with mock.patch.object(task.node, 'touch_provisioning',
                                   autospec=True) as mock_touch:
                firmware._check_node_redfish_firmware_update(task)

                # Verify touch_provisioning was NOT called on connection error
                mock_touch.assert_not_called()

    @mock.patch.object(redfish_fw.manager_utils, 'cleaning_error_handler',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_check_overall_timeout_exceeded(self, mock_get_update_service,
                                            mock_error_handler):
        """Test firmware update fails when overall timeout is exceeded.

        This ensures firmware updates don't run indefinitely - if the
        overall timeout is exceeded, the update should fail with an error.
        Uses clean_step so the error is routed to cleaning_error_handler,
        verifying the fix where _check_overall_timeout unconditionally
        called servicing_error_handler.
        """
        self._generate_new_driver_internal_info(['bmc'])
        self.node.provision_state = states.CLEANING

        # Set start time to 3 hours ago (exceeds 2 hour default timeout)
        past_time = (timeutils.utcnow()
                     - datetime.timedelta(hours=3)).isoformat()
        self.node.set_driver_internal_info('redfish_fw_update_start_time',
                                           past_time)
        self.node.save()

        firmware = redfish_fw.RedfishFirmware()
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            firmware._check_node_redfish_firmware_update(task)

            # Verify error handler was called with timeout message
            mock_error_handler.assert_called_once()
            call_args = mock_error_handler.call_args
            self.assertIn('exceeded', call_args[0][1].lower())
            self.assertIn('timeout', call_args[0][1].lower())

            # Verify the firmware update info was cleaned up
            task.node.refresh()
            self.assertIsNone(
                task.node.driver_internal_info.get('redfish_fw_updates'))
            self.assertIsNone(
                task.node.driver_internal_info.get(
                    'redfish_fw_update_start_time'))

    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_check_overall_timeout_not_exceeded(self, mock_task_monitor,
                                                mock_get_update_service):
        """Test firmware update continues when timeout not exceeded."""
        self._generate_new_driver_internal_info(['bmc'])

        # Set start time to 1 hour ago (within 2 hour default timeout)
        past_time = (timeutils.utcnow()
                     - datetime.timedelta(hours=1)).isoformat()
        self.node.set_driver_internal_info('redfish_fw_update_start_time',
                                           past_time)
        self.node.save()

        # Mock task still in progress
        mock_task_monitor.return_value.is_processing = True
        mock_task_monitor.return_value.get_task.return_value.task_state = \
            sushy.TASK_STATE_RUNNING

        firmware = redfish_fw.RedfishFirmware()
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            with mock.patch.object(task.node, 'touch_provisioning',
                                   autospec=True) as mock_touch:
                firmware._check_node_redfish_firmware_update(task)

                # Verify touch_provisioning was called (update continues)
                mock_touch.assert_called_once_with()

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_check_conn_error(self, get_us_mock, log_mock):
        self._generate_new_driver_internal_info(['bmc'])
        get_us_mock.side_effect = exception.RedfishConnectionError('Error')
        try:
            self._test__check_node_redfish_firmware_update()
        except exception.RedfishError as e:
            exception_error = e.kwargs.get('error')

            warning_calls = [
                mock.call('Unable to communicate with firmware update '
                          'service on node %(node)s. Will try again on '
                          'the next poll. Error: %(error)s',
                          {'node': self.node.uuid,
                           'error': exception_error})
            ]
            log_mock.warning.assert_has_calls(warning_calls)

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_check_update_wait_elapsed(self, get_us_mock, log_mock):
        mock_update_service = mock.Mock()
        get_us_mock.return_value = mock_update_service
        self._generate_new_driver_internal_info(['bmc'], add_wait=True)

        task, interface = self._test__check_node_redfish_firmware_update()
        debug_calls = [
            mock.call('Finished waiting after firmware update '
                      '%(firmware_image)s on node %(node)s. '
                      'Elapsed time: %(seconds)s seconds',
                      {'firmware_image': 'https://bmc/v1.0.1',
                       'node': self.node.uuid, 'seconds': 60})]
        log_mock.debug.assert_has_calls(debug_calls)
        interface._continue_updates.assert_called_once_with(
            task,
            mock_update_service,
            [{'component': 'bmc', 'url': 'https://bmc/v1.0.1',
              'task_monitor': '/task/1'}])

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_check_update_still_waiting(self, get_us_mock, log_mock):
        mock_update_service = mock.Mock()
        get_us_mock.return_value = mock_update_service
        self._generate_new_driver_internal_info(
            ['bios'], add_wait=True, wait=600)

        _, interface = self._test__check_node_redfish_firmware_update()
        debug_calls = [
            mock.call('Continuing to wait after firmware update '
                      '%(firmware_image)s on node %(node)s. '
                      'Elapsed time: %(seconds)s seconds',
                      {'firmware_image': 'https://bios/v1.0.1',
                       'node': self.node.uuid, 'seconds': 60})]
        log_mock.debug.assert_has_calls(debug_calls)
        interface._continue_updates.assert_not_called()

    @mock.patch('ironic.drivers.modules.drac.firmware'
                '.check_scheduled_idrac_job', autospec=True)
    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_check_update_task_monitor_not_found_bios_job_found(
            self, tm_mock, get_us_mock, power_mock, log_mock,
            has_job_mock):
        """TaskMonitor gone + BIOS + scheduled job exists = reboot."""
        tm_mock.side_effect = exception.RedfishError()
        has_job_mock.return_value = True
        props = self.node.properties.copy()
        props['vendor'] = 'Dell Inc.'
        self.node.properties = props
        self.node.save()
        self._generate_new_driver_internal_info(['bios'])

        task, interface = self._test__check_node_redfish_firmware_update()

        log_mock.warning.assert_any_call(
            'Firmware update completed for node %(node)s, '
            'firmware %(firmware_image)s, but success of the '
            'update is unknown.  Assuming update was successful.',
            {'node': self.node.uuid,
             'firmware_image': 'https://bios/v1.0.1'})
        power_mock.assert_called_once_with(task, states.REBOOT, mock.ANY)
        interface._continue_updates.assert_not_called()

    @mock.patch('ironic.drivers.modules.drac.firmware'
                '.check_scheduled_idrac_job', autospec=True)
    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(manager_utils, 'cleaning_error_handler', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_check_update_task_monitor_not_found_bios_no_job(
            self, tm_mock, get_us_mock, clean_err_mock, power_mock,
            log_mock, has_job_mock):
        """TaskMonitor gone + BIOS + no scheduled job = failure."""
        tm_mock.side_effect = exception.RedfishError()
        has_job_mock.return_value = False
        props = self.node.properties.copy()
        props['vendor'] = 'Dell Inc.'
        self.node.properties = props
        self.node.save()
        self._generate_new_driver_internal_info(['bios'])

        task, interface = self._test__check_node_redfish_firmware_update()

        power_mock.assert_not_called()
        interface._continue_updates.assert_not_called()
        clean_err_mock.assert_called_once()
        self.assertIn('outcome is unknown',
                      clean_err_mock.call_args[0][1])

    @mock.patch('ironic.drivers.modules.drac.firmware'
                '.check_scheduled_idrac_job', autospec=True)
    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_check_update_task_monitor_not_found_bios_oem_unavailable(
            self, tm_mock, get_us_mock, power_mock, log_mock,
            has_job_mock):
        """TaskMonitor gone + BIOS + OEM unavailable = fallback reboot."""
        tm_mock.side_effect = exception.RedfishError()
        has_job_mock.return_value = None
        props = self.node.properties.copy()
        props['vendor'] = 'Dell EMC'
        self.node.properties = props
        self.node.save()
        self._generate_new_driver_internal_info(['bios'])

        task, interface = self._test__check_node_redfish_firmware_update()

        power_mock.assert_called_once_with(task, states.REBOOT, mock.ANY)
        interface._continue_updates.assert_not_called()

    @mock.patch('ironic.drivers.modules.drac.firmware'
                '.check_scheduled_idrac_job', autospec=True)
    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(manager_utils, 'cleaning_error_handler', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_check_update_task_monitor_not_found_bios_job_unreadable(
            self, tm_mock, get_us_mock, clean_err_mock, power_mock,
            log_mock, has_job_mock):
        """TaskMonitor gone + BIOS + job read fails = check again later."""
        tm_mock.side_effect = exception.RedfishError()
        has_job_mock.side_effect = sushy.exceptions.ConnectionError(
            url='http://bmc', error='connection error')
        props = self.node.properties.copy()
        props['vendor'] = 'Dell Inc.'
        self.node.properties = props
        self.node.save()
        self._generate_new_driver_internal_info(['bios'])

        task, interface = self._test__check_node_redfish_firmware_update()

        power_mock.assert_not_called()
        clean_err_mock.assert_not_called()
        interface._continue_updates.assert_not_called()
        self.node.refresh()
        self.assertIn('redfish_fw_updates', self.node.driver_internal_info)

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_check_update_task_monitor_not_found_bios_non_dell(
            self, tm_mock, get_us_mock, power_mock, log_mock):
        """TaskMonitor gone + BIOS + non-Dell node = fallback reboot."""
        tm_mock.side_effect = exception.RedfishError()
        self._generate_new_driver_internal_info(['bios'])

        task, interface = self._test__check_node_redfish_firmware_update()

        power_mock.assert_called_once_with(task, states.REBOOT, mock.ANY)
        interface._continue_updates.assert_not_called()

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_check_update_task_monitor_not_found_bmc(self, tm_mock,
                                                     get_us_mock, log_mock):
        tm_mock.side_effect = exception.RedfishError()
        self._generate_new_driver_internal_info(['bmc'])

        task, interface = self._test__check_node_redfish_firmware_update()

        # Non-BIOS: should call _continue_updates directly
        interface._continue_updates.assert_called_once_with(
            task, get_us_mock.return_value,
            [{'component': 'bmc', 'url': 'https://bmc/v1.0.1',
              'task_monitor': '/task/1'}]
        )

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_check_update_task_monitor_not_found_bios_already_rebooted(
            self, tm_mock, get_us_mock, power_mock, log_mock):
        tm_mock.side_effect = exception.RedfishError()
        self._generate_new_driver_internal_info(['bios'])
        # Simulate reboot already triggered on previous poll
        settings = self.node.driver_internal_info['redfish_fw_updates']
        settings[0]['bios_reboot_triggered'] = True
        self.node.set_driver_internal_info('redfish_fw_updates', settings)
        self.node.save()

        task, interface = self._test__check_node_redfish_firmware_update()

        # Reboot already done: should fall through to _continue_updates
        power_mock.assert_not_called()
        interface._continue_updates.assert_called_once()

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test__check_update_in_progress(self, tm_mock, get_us_mock, log_mock):
        tm_mock.return_value.is_processing = True
        task_mock = mock.Mock()
        task_mock.task_state = sushy.TASK_STATE_RUNNING
        tm_mock.return_value.get_task.return_value = task_mock

        self._generate_new_driver_internal_info(['bmc'])

        _, interface = self._test__check_node_redfish_firmware_update()
        debug_calls = [
            mock.call('Firmware update in progress for node %(node)s, '
                      'firmware %(firmware_image)s.',
                      {'node': self.node.uuid,
                       'firmware_image': 'https://bmc/v1.0.1'})]

        log_mock.debug.assert_has_calls(debug_calls)

        interface._continue_updates.assert_not_called()

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test__check_update_task_state(self, tm_mock, get_us_mock, log_mock):
        """Test task with is_processing=False but still in active state.

        Some BMCs (particularly HPE iLO) may return is_processing=False
        while the task is still in RUNNING, STARTING, or PENDING state.
        The update should continue polling and not be treated as complete.
        """
        self._generate_new_driver_internal_info(['bmc'])

        # Test each of the three active states
        for task_state in [sushy.TASK_STATE_RUNNING,
                           sushy.TASK_STATE_STARTING,
                           sushy.TASK_STATE_PENDING]:
            log_mock.reset_mock()

            tm_mock.return_value.is_processing = False
            mock_task = tm_mock.return_value.get_task.return_value
            mock_task.task_state = task_state
            mock_task.task_status = sushy.HEALTH_OK

            _, interface = self._test__check_node_redfish_firmware_update()

            # Verify the new debug log message
            debug_calls = [
                mock.call('Firmware update in progress for node %(node)s, '
                          'firmware %(firmware_image)s.',
                          {'node': self.node.uuid,
                           'firmware_image': 'https://bmc/v1.0.1'})]

            log_mock.debug.assert_has_calls(debug_calls)
            interface._continue_updates.assert_not_called()

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test__check_update_task_state_new(self, tm_mock, get_us_mock,
                                          log_mock):
        """Test task in NEW state is treated as in-progress, not terminal.

        Dell iDRAC returns TaskState.NEW immediately after a SimpleUpdate
        request before the task transitions to STARTING. This must not be
        treated as a terminal state, otherwise the firmware update is
        incorrectly declared as failed.
        """
        self._generate_new_driver_internal_info(['bmc'])

        tm_mock.return_value.is_processing = False
        mock_task = tm_mock.return_value.get_task.return_value
        mock_task.task_state = sushy.TASK_STATE_NEW
        mock_task.task_status = sushy.HEALTH_OK

        _, interface = self._test__check_node_redfish_firmware_update()

        debug_calls = [
            mock.call('Firmware update in progress for node %(node)s, '
                      'firmware %(firmware_image)s.',
                      {'node': self.node.uuid,
                       'firmware_image': 'https://bmc/v1.0.1'})]

        log_mock.debug.assert_has_calls(debug_calls)
        interface._continue_updates.assert_not_called()

    @mock.patch.object(manager_utils, 'cleaning_error_handler', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test__check_node_firmware_update_fail(self, tm_mock, get_us_mock,
                                              cleaning_error_handler_mock):
        mock_sushy_task = mock.Mock()
        mock_sushy_task.task_state = 'exception'
        mock_message_unparsed = mock.Mock()
        mock_message_unparsed.message = None
        message_mock = mock.Mock()
        message_mock.message = 'Firmware upgrade failed'
        messages = mock.MagicMock(return_value=[[mock_message_unparsed],
                                                [message_mock],
                                                [message_mock]])
        mock_sushy_task.messages = messages
        mock_task_monitor = mock.Mock()
        mock_task_monitor.is_processing = False
        mock_task_monitor.get_task.return_value = mock_sushy_task
        tm_mock.return_value = mock_task_monitor
        self._generate_new_driver_internal_info(['bmc'])

        task, interface = self._test__check_node_redfish_firmware_update()

        task.upgrade_lock.assert_called_once_with()
        cleaning_error_handler_mock.assert_called_once()
        interface._continue_updates.assert_not_called()

    @mock.patch.object(manager_utils, 'servicing_error_handler',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test__check_node_firmware_update_fail_servicing(
            self, tm_mock,
            get_us_mock,
            servicing_error_handler_mock):

        mock_sushy_task = mock.Mock()
        mock_sushy_task.task_state = 'exception'
        mock_message_unparsed = mock.Mock()
        mock_message_unparsed.message = None
        message_mock = mock.Mock()
        message_mock.message = 'Firmware upgrade failed'
        messages = mock.MagicMock(return_value=[[mock_message_unparsed],
                                                [message_mock],
                                                [message_mock]])
        mock_sushy_task.messages = messages
        mock_task_monitor = mock.Mock()
        mock_task_monitor.is_processing = False
        mock_task_monitor.get_task.return_value = mock_sushy_task
        tm_mock.return_value = mock_task_monitor
        self._generate_new_driver_internal_info_service(['bmc'])

        task, interface = self._test__check_node_redfish_firmware_update()

        task.upgrade_lock.assert_called_once_with()
        servicing_error_handler_mock.assert_called_once()
        interface._continue_updates.assert_not_called()

    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_handle_bmc_update_completion', autospec=True)
    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test__check_node_firmware_update_done(self, tm_mock, get_us_mock,
                                              log_mock,
                                              bmc_completion_mock):
        task_mock = mock.Mock()
        task_mock.task_state = sushy.TASK_STATE_COMPLETED
        task_mock.task_status = sushy.HEALTH_OK
        message_mock = mock.Mock()
        message_mock.message = 'Firmware update done'
        task_mock.messages = [message_mock]
        mock_task_monitor = mock.Mock()
        mock_task_monitor.is_processing = False
        mock_task_monitor.get_task.return_value = task_mock
        tm_mock.return_value = mock_task_monitor
        self._generate_new_driver_internal_info(['bmc'])

        task, interface = self._test__check_node_redfish_firmware_update()
        task.upgrade_lock.assert_called_once_with()
        debug_calls = [
            mock.call('Redfish task completed for node %(node)s, '
                      'firmware %(firmware_image)s: %(messages)s.',
                      {'node': self.node.uuid,
                       'firmware_image': 'https://bmc/v1.0.1',
                       'messages': 'Firmware update done'})]

        log_mock.debug.assert_has_calls(debug_calls)
        # NOTE(iurygregory): _validate_resources_stability is now called
        # in _continue_updates before power operations, not in
        # _handle_task_completion

        # BMC updates now go through _handle_bmc_update_completion
        bmc_completion_mock.assert_called_once_with(
            interface, task, get_us_mock.return_value,
            [{'component': 'bmc', 'url': 'https://bmc/v1.0.1',
              'task_monitor': '/task/1'}],
            {'component': 'bmc', 'url': 'https://bmc/v1.0.1',
             'task_monitor': '/task/1'}
        )

    @mock.patch.object(firmware_utils, 'download_to_temp', autospec=True)
    @mock.patch.object(firmware_utils, 'stage', autospec=True)
    def test__stage_firmware_file_https(self, stage_mock, dwl_tmp_mock):
        CONF.set_override('firmware_source', 'local', 'redfish')
        firmware_update = {'url': 'https://test1', 'component': 'bmc'}
        node = mock.Mock()
        dwl_tmp_mock.return_value = '/tmp/test1'
        stage_mock.return_value = ('http://staged/test1', 'http')

        firmware = redfish_fw.RedfishFirmware()

        staged_url, needs_cleanup = firmware._stage_firmware_file(
            node, firmware_update)

        self.assertEqual(staged_url, 'http://staged/test1')
        self.assertEqual(needs_cleanup, 'http')
        dwl_tmp_mock.assert_called_with(node, 'https://test1')
        stage_mock.assert_called_with(node, 'local', '/tmp/test1')

    @mock.patch.object(firmware_utils, 'download_to_temp', autospec=True)
    @mock.patch.object(firmware_utils, 'stage', autospec=True)
    @mock.patch.object(firmware_utils, 'get_swift_temp_url', autospec=True)
    def test__stage_firmware_file_swift(
            self, get_swift_tmp_url_mock, stage_mock, dwl_tmp_mock):
        CONF.set_override('firmware_source', 'swift', 'redfish')
        firmware_update = {'url': 'swift://container/bios.exe',
                           'component': 'bios'}
        node = mock.Mock()
        get_swift_tmp_url_mock.return_value = 'http://temp'

        firmware = redfish_fw.RedfishFirmware()

        staged_url, needs_cleanup = firmware._stage_firmware_file(
            node, firmware_update)

        self.assertEqual(staged_url, 'http://temp')
        self.assertIsNone(needs_cleanup)
        dwl_tmp_mock.assert_not_called()
        stage_mock.assert_not_called()

    @mock.patch.object(firmware_utils, 'cleanup', autospec=True)
    @mock.patch.object(firmware_utils, 'download_to_temp', autospec=True)
    @mock.patch.object(firmware_utils, 'stage', autospec=True)
    def test__stage_firmware_file_error(self, stage_mock, dwl_tmp_mock,
                                        cleanup_mock):
        CONF.set_override('firmware_source', 'local', 'redfish')
        node = mock.Mock()
        firmware_update = {'url': 'https://test1', 'component': 'bmc'}
        dwl_tmp_mock.return_value = '/tmp/test1'
        stage_mock.side_effect = exception.IronicException

        firmware = redfish_fw.RedfishFirmware()
        self.assertRaises(exception.IronicException,
                          firmware._stage_firmware_file, node,
                          firmware_update)
        dwl_tmp_mock.assert_called_with(node, 'https://test1')
        stage_mock.assert_called_with(node, 'local', '/tmp/test1')
        cleanup_mock.assert_called_with(node)

    def _test_continue_updates(self):

        update_service_mock = mock.Mock()
        firmware = redfish_fw.RedfishFirmware()

        updates = self.node.driver_internal_info.get('redfish_fw_updates')

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            firmware._continue_updates(
                task,
                update_service_mock,
                updates
            )
            return task

    @mock.patch.object(redfish_fw.RedfishFirmware,
                       'cache_firmware_components', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_validate_resources_stability', autospec=True)
    @mock.patch.object(manager_utils, 'notify_conductor_resume_clean',
                       autospec=True)
    def test_continue_updates_last_non_bmc_skips_validation(
            self, resume_mock, validate_mock, cache_mock):
        self._generate_new_driver_internal_info(['bios'])
        task = self._test_continue_updates()

        # Only a BMC firmware update can leave the BMC flapping.
        validate_mock.assert_not_called()
        resume_mock.assert_called_once_with(task)

    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_validate_resources_stability', autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(manager_utils, 'notify_conductor_resume_clean',
                       autospec=True)
    @mock.patch.object(manager_utils, 'cleaning_error_handler', autospec=True)
    def test_continue_updates_bmc_unstable_fails(
            self, error_mock, resume_mock, power_mock, validate_mock):
        validate_mock.side_effect = exception.RedfishError(
            error='BMC resources failed to stabilize')
        self._generate_new_driver_internal_info(['bmc', 'bios'])
        updates = self.node.driver_internal_info['redfish_fw_updates']
        firmware = redfish_fw.RedfishFirmware()

        with task_manager.acquire(self.context, self.node.uuid) as task:
            firmware._continue_updates(task, mock.Mock(), updates)

            error_mock.assert_called_once_with(task, mock.ANY,
                                               traceback=False)
            self.assertIn('failed to stabilize', error_mock.call_args[0][1])
            power_mock.assert_not_called()
            resume_mock.assert_not_called()
            self.assertNotIn('redfish_fw_updates',
                             task.node.driver_internal_info)

    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_validate_resources_stability', autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_get_current_bmc_version', autospec=True)
    @mock.patch.object(manager_utils, 'cleaning_error_handler', autospec=True)
    def test_bmc_version_changed_unstable_does_not_reboot(
            self, error_mock, version_mock, power_mock, validate_mock):
        validate_mock.side_effect = exception.RedfishError(error='flapping')
        version_mock.return_value = '2.0.0'
        self._generate_new_driver_internal_info(['bmc', 'bios'])
        updates = self.node.driver_internal_info['redfish_fw_updates']
        self.node.set_driver_internal_info('bmc_fw_version_before_update',
                                           '1.0.0')
        self.node.save()
        firmware = redfish_fw.RedfishFirmware()

        with task_manager.acquire(self.context, self.node.uuid) as task:
            firmware._handle_bmc_update_completion(task, mock.Mock(),
                                                   updates, updates[0])

            error_mock.assert_called_once_with(task, mock.ANY,
                                               traceback=False)
            power_mock.assert_not_called()

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    def test_continue_update_waitting(self, log_mock):
        self._generate_new_driver_internal_info(['bmc', 'bios'],
                                                add_wait=True, wait=120)
        self._test_continue_updates()
        debug_call = [
            mock.call('Waiting at %(time)s for %(seconds)s seconds '
                      'after %(component)s firmware update %(url)s '
                      'on node %(node)s',
                      {'time': mock.ANY, 'seconds': 120,
                       'component': 'bmc', 'url': 'https://bmc/v1.0.1',
                       'node': self.node.uuid})
        ]
        log_mock.debug.assert_has_calls(debug_call)

    # NOTE(zigo): cache_firmware_components makes real HTTP calls to the
    # node's fake BMC address, which may hang for longer than the per-test
    # 60s SIGALRM timeout in restricted-network build environments
    # (see Debian bug #1149372).
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       'cache_firmware_components', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_validate_resources_stability', autospec=True)
    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(manager_utils, 'notify_conductor_resume_clean',
                       autospec=True)
    def test_continue_updates_last(self, cond_resume_clean_mock, log_mock,
                                   validate_mock,
                                   cache_firmware_components_mock):
        self._generate_new_driver_internal_info(['bmc'])
        task = self._test_continue_updates()

        cond_resume_clean_mock.assert_called_once_with(task)
        # Verify BMC validation was called before resuming conductor
        validate_mock.assert_called_once()
        # Verify firmware components were refreshed before resuming conductor
        cache_firmware_components_mock.assert_called_once()

        info_call = [
            mock.call('Firmware updates completed for node %(node)s',
                      {'node': self.node.uuid})
        ]
        log_mock.info.assert_has_calls(info_call)

    # NOTE(zigo): cache_firmware_components makes real HTTP calls to the
    # node's fake BMC address, which may hang for longer than the per-test
    # 60s SIGALRM timeout in restricted-network build environments
    # (see Debian bug #1149372).
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       'cache_firmware_components', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_validate_resources_stability', autospec=True)
    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(manager_utils, 'notify_conductor_resume_service',
                       autospec=True)
    def test_continue_updates_last_service(self, cond_resume_service_mock,
                                           log_mock, validate_mock,
                                           cache_firmware_components_mock):
        self._generate_new_driver_internal_info_service(['bmc'])
        task = self._test_continue_updates()

        cond_resume_service_mock.assert_called_once_with(task)
        # Verify BMC validation was called before resuming conductor
        validate_mock.assert_called_once()
        # Verify firmware components were refreshed before resuming conductor
        cache_firmware_components_mock.assert_called_once()

        info_call = [
            mock.call('Firmware updates completed for node %(node)s',
                      {'node': self.node.uuid})
        ]
        log_mock.info.assert_has_calls(info_call)

    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_validate_resources_stability', autospec=True)
    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system_collection', autospec=True)
    def test_continue_updates_more_updates(self, get_system_collection_mock,
                                           node_power_action_mock,
                                           log_mock,
                                           validate_mock):
        cfg.CONF.set_override('firmware_update_wait_unresponsive_bmc', 0,
                              'redfish')
        self._generate_new_driver_internal_info(['bmc', 'bios'])

        task_monitor_mock = mock.Mock()
        task_monitor_mock.task_monitor_uri = '/task/2'
        update_service_mock = mock.Mock()
        update_service_mock.simple_update.return_value = task_monitor_mock

        firmware = redfish_fw.RedfishFirmware()
        updates = self.node.driver_internal_info.get('redfish_fw_updates')
        # The node was rebooted to apply the BMC update, which is verified.
        updates[0]['verify'] = {'new_boot': True}

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.save = mock.Mock()

            firmware._continue_updates(task, update_service_mock, updates)

            debug_calls = [
                mock.call('Applying new firmware %(url)s for '
                          '%(component)s on node %(node_uuid)s',
                          {'url': 'https://bios/v1.0.1', 'component': 'bios',
                           'node_uuid': self.node.uuid})
            ]
            log_mock.debug.assert_has_calls(debug_calls)
            self.assertEqual(
                [{'component': 'bios', 'url': 'https://bios/v1.0.1',
                  'task_monitor': '/task/2', 'power_timeout': 300,
                  'version_before_update': None}],
                task.node.driver_internal_info['redfish_fw_updates'])
            update_service_mock.simple_update.assert_called_once_with(
                'https://bios/v1.0.1')
            # NOTE(iurygregory): node.save() is called twice:
            # 1. Inside _execute_firmware_update via setup methods
            # 2. In _continue_updates after _execute_firmware_update returns
            self.assertEqual(task.node.save.call_count, 2)
            # The BMC was validated before the reboot applying its update,
            # and that reboot has already happened.
            validate_mock.assert_not_called()
            node_power_action_mock.assert_not_called()

    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_validate_resources_stability', autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    def test_continue_updates_more_updates_reboots_first(
            self, node_power_action_mock, validate_mock):
        self._generate_new_driver_internal_info(['bmc', 'bios'])
        update_service_mock = mock.Mock()
        firmware = redfish_fw.RedfishFirmware()
        updates = self.node.driver_internal_info.get('redfish_fw_updates')

        with task_manager.acquire(self.context, self.node.uuid) as task:
            firmware._continue_updates(task, update_service_mock, updates)

            # The update is applied, and verified, before the next starts.
            node_power_action_mock.assert_called_once_with(task, states.REBOOT,
                                                           None)
            update_service_mock.simple_update.assert_not_called()
            # The BMC is validated after its update, before the reboot.
            validate_mock.assert_called_once_with(firmware, task.node)
            fw_updates = task.node.driver_internal_info['redfish_fw_updates']
            self.assertEqual(2, len(fw_updates))
            self.assertIn('verify', fw_updates[0])

    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system_collection', autospec=True)
    @mock.patch.object(time, 'sleep', lambda seconds: None)
    def test__execute_firmware_update_no_targets(self,
                                                 get_system_collection_mock,
                                                 system_mock):
        self._generate_new_driver_internal_info(['bios'])
        with open('ironic/tests/json_samples/'
                  'systems_collection_single.json') as f:
            response_obj = json.load(f)
        system_collection_mock = mock.MagicMock()
        system_collection_mock.get_members.return_value = response_obj[
            'Members']
        get_system_collection_mock.return_value = system_collection_mock

        task_monitor_mock = mock.Mock()
        task_monitor_mock.task_monitor_uri = '/task/2'
        update_service_mock = mock.Mock()
        update_service_mock.simple_update.return_value = task_monitor_mock
        firmware = redfish_fw.RedfishFirmware()

        settings = [{'component': 'bios', 'url': 'https://bios/v1.0.1'}]
        firmware._execute_firmware_update(self.node, update_service_mock,
                                          settings)
        update_service_mock.simple_update.assert_called_once_with(
            'https://bios/v1.0.1')

    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system_collection', autospec=True)
    @mock.patch.object(time, 'sleep', lambda seconds: None)
    def test__execute_firmware_update_targets(self,
                                              get_system_collection_mock,
                                              system_mock):
        self._generate_new_driver_internal_info(['bios'])
        with open('ironic/tests/json_samples/'
                  'systems_collection_dual.json') as f:
            response_obj = json.load(f)
        system_collection_mock = mock.MagicMock()
        system_collection_mock.members_identities = response_obj[
            'Members']
        get_system_collection_mock.return_value = system_collection_mock

        task_monitor_mock = mock.Mock()
        task_monitor_mock.task_monitor_uri = '/task/2'
        update_service_mock = mock.Mock()
        update_service_mock.simple_update.return_value = task_monitor_mock
        firmware = redfish_fw.RedfishFirmware()

        settings = [{'component': 'bios', 'url': 'https://bios/v1.0.1'}]
        firmware._execute_firmware_update(self.node, update_service_mock,
                                          settings)
        update_service_mock.simple_update.assert_called_once_with(
            'https://bios/v1.0.1', targets=[mock.ANY])

    @mock.patch.object(deploy_utils, 'set_async_step_flags', autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system_collection', autospec=True)
    def test__execute_firmware_update_unresponsive_bmc(self,
                                                       get_sys_collec_mock,
                                                       system_mock,
                                                       manager_mock,
                                                       set_async_mock):
        cfg.CONF.set_override('firmware_update_wait_unresponsive_bmc', 1,
                              'redfish')
        self._generate_new_driver_internal_info(['bmc'])
        with open(
            'ironic/tests/json_samples/systems_collection_single.json'
        ) as f:
            resp_obj = json.load(f)
        system_collection_mock = mock.MagicMock()
        system_collection_mock.get_members.return_value = resp_obj['Members']
        get_sys_collec_mock.return_value = system_collection_mock

        # Mock BMC version reading for setup
        mock_manager = mock.Mock()
        mock_manager.firmware_version = '1.0.0'
        manager_mock.return_value = mock_manager

        task_monitor_mock = mock.Mock()
        task_monitor_mock.task_monitor_uri = '/task/2'
        update_service_mock = mock.Mock()
        update_service_mock.simple_update.return_value = task_monitor_mock
        firmware = redfish_fw.RedfishFirmware()
        settings = [{'component': 'bmc', 'url': 'https://bmc/v1.2.3'}]
        firmware._execute_firmware_update(self.node, update_service_mock,
                                          settings)
        update_service_mock.simple_update.assert_called_once_with(
            'https://bmc/v1.2.3')
        # Verify BMC monitoring setup was called (internally by _execute)
        set_async_mock.assert_called_once_with(
            self.node, reboot=False, polling=True)
    @mock.patch.object(deploy_utils, 'set_async_step_flags', autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system_collection', autospec=True)
    def test__execute_firmware_update_unresponsive_bmc_node_override(
            self, get_sys_collec_mock, system_mock, manager_mock,
            set_async_mock):
        self._generate_new_driver_internal_info(['bmc'])
        # Set a specific value for firmware_update_unresponsive_bmc_wait for
        # the node
        with mock.patch('time.sleep', lambda x: None):
            d_info = self.node.driver_info.copy()
            d_info['firmware_update_unresponsive_bmc_wait'] = 1
            self.node.driver_info = d_info
            self.node.save()
        self.assertNotEqual(
            CONF.redfish.firmware_update_wait_unresponsive_bmc,
            self.node.driver_info.get('firmware_update_unresponsive_bmc_wait')
        )
        with open(
            'ironic/tests/json_samples/systems_collection_single.json'
        ) as f:
            resp_obj = json.load(f)
        system_collection_mock = mock.MagicMock()
        system_collection_mock.get_members.return_value = resp_obj['Members']
        get_sys_collec_mock.return_value = system_collection_mock

        # Mock BMC version reading for setup
        mock_manager = mock.Mock()
        mock_manager.firmware_version = '1.0.0'
        manager_mock.return_value = mock_manager

        task_monitor_mock = mock.Mock()
        task_monitor_mock.task_monitor_uri = '/task/2'
        update_service_mock = mock.Mock()
        update_service_mock.simple_update.return_value = task_monitor_mock
        firmware = redfish_fw.RedfishFirmware()
        settings = [{'component': 'bmc', 'url': 'https://bmc/v1.2.3'}]
        firmware._execute_firmware_update(self.node, update_service_mock,
                                          settings)
        update_service_mock.simple_update.assert_called_once_with(
            'https://bmc/v1.2.3')
        # Verify BMC monitoring setup was called (internally by _execute)
        set_async_mock.assert_called_once_with(
            self.node, reboot=False, polling=True)

    def test__validate_resources_stability_success(self):
        """Test successful BMC resource validation with consecutive success."""
        firmware = redfish_fw.RedfishFirmware()

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            with mock.patch.object(redfish_utils, 'get_system',
                                   autospec=True) as system_mock, \
                 mock.patch.object(redfish_utils, 'get_manager',
                                   autospec=True) as manager_mock, \
                 mock.patch.object(redfish_utils, 'get_chassis',
                                   autospec=True) as chassis_mock, \
                 mock.patch.object(time, 'time', autospec=True) as time_mock, \
                 mock.patch.object(time, 'sleep',
                                   autospec=True) as sleep_mock:

                # Mock successful resource responses
                system_mock.return_value = mock.Mock()
                manager_mock.return_value = mock.Mock()
                net_adapters = chassis_mock.return_value.network_adapters
                net_adapters.get_members.return_value = []

                # Mock time progression to simulate consecutive successes
                time_mock.side_effect = [0, 1, 2, 3]  # 3 successful attempts

                # Should complete successfully after 3 consecutive successes
                firmware._validate_resources_stability(task.node)

                # Verify all resources were checked 3 times (required success)
                self.assertEqual(system_mock.call_count, 3)
                self.assertEqual(manager_mock.call_count, 3)
                self.assertEqual(chassis_mock.call_count, 3)

                # Verify sleep was called between validation attempts
                expected_calls = [mock.call(
                    CONF.redfish.firmware_update_validation_interval)] * 2
                sleep_mock.assert_has_calls(expected_calls)

    def test__validate_resources_stability_timeout(self):
        """Test BMC resource validation timeout when not achieved."""
        firmware = redfish_fw.RedfishFirmware()

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            with mock.patch.object(redfish_utils, 'get_system',
                                   autospec=True) as system_mock, \
                 mock.patch.object(redfish_utils, 'get_manager',
                                   autospec=True), \
                 mock.patch.object(time, 'time', autospec=True) as time_mock, \
                 mock.patch.object(time, 'sleep', autospec=True):

                # Mock system always failing
                system_mock.side_effect = exception.RedfishConnectionError(
                    'timeout')

                # Mock time progression to exceed timeout
                time_mock.side_effect = [0, 500]

                # Should raise RedfishError due to timeout
                self.assertRaises(exception.RedfishError,
                                  firmware._validate_resources_stability,
                                  task.node)

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    def test__validate_resources_stability_intermittent_failures(
            self, mock_log):
        """Test BMC resource validation with intermittent failures."""
        cfg.CONF.set_override('firmware_update_required_successes', 3,
                              'redfish')
        cfg.CONF.set_override('firmware_update_validation_interval', 10,
                              'redfish')

        firmware = redfish_fw.RedfishFirmware()

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            with mock.patch.object(redfish_utils, 'get_system',
                                   autospec=True) as system_mock, \
                 mock.patch.object(redfish_utils, 'get_manager',
                                   autospec=True) as manager_mock, \
                 mock.patch.object(redfish_utils, 'get_chassis',
                                   autospec=True) as chassis_mock, \
                 mock.patch.object(time, 'time', autospec=True) as time_mock, \
                 mock.patch.object(time, 'sleep', autospec=True):

                # Mock intermittent failures: success, success, fail,
                # success, success, success
                # When system_mock raises exception, other calls are not made
                call_count = 0

                def system_side_effect(*args):
                    nonlocal call_count
                    call_count += 1
                    if call_count == 3:  # Third call fails
                        raise exception.RedfishConnectionError('error')
                    return mock.Mock()

                system_mock.side_effect = system_side_effect
                manager_mock.return_value = mock.Mock()
                net_adapters = chassis_mock.return_value.network_adapters
                net_adapters.get_members.return_value = []

                # Mock time progression (6 attempts total)
                time_mock.side_effect = [0, 10, 20, 30, 40, 50, 60]

                # Should eventually succeed after counter reset
                firmware._validate_resources_stability(task.node)

                # Verify all 6 attempts were made for system
                self.assertEqual(system_mock.call_count, 6)
                # Manager and chassis called only 5 times (not on failed)
                self.assertEqual(manager_mock.call_count, 5)
                self.assertEqual(chassis_mock.call_count, 5)

                # Verify verbose logging about BMC recovery was called
                expected_log_call = mock.call(
                    'BMC resource validation failed for node %(node)s: '
                    '%(error)s. This may indicate the BMC is still '
                    'restarting or recovering from firmware update.',
                    {'node': task.node.uuid, 'error': mock.ANY})
                mock_log.debug.assert_has_calls([expected_log_call])

    def test__validate_resources_stability_manager_failure(self):
        """Test BMC resource validation when Manager resource fails."""
        firmware = redfish_fw.RedfishFirmware()

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            with mock.patch.object(redfish_utils, 'get_system',
                                   autospec=True) as system_mock, \
                 mock.patch.object(redfish_utils, 'get_manager',
                                   autospec=True) as manager_mock, \
                 mock.patch.object(time, 'time', autospec=True) as time_mock:

                # Mock system success, manager failure
                system_mock.return_value = mock.Mock()
                manager_mock.side_effect = exception.RedfishError(
                    'manager error')

                # Mock time progression to exceed timeout
                time_mock.side_effect = [0, 500]

                # Should raise RedfishError due to timeout
                self.assertRaises(exception.RedfishError,
                                  firmware._validate_resources_stability,
                                  task.node)

    def test__validate_resources_stability_network_adapters_failure(self):
        """Test validation when NetworkAdapters resource fails."""
        firmware = redfish_fw.RedfishFirmware()

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            with mock.patch.object(redfish_utils, 'get_system',
                                   autospec=True) as system_mock, \
                 mock.patch.object(redfish_utils, 'get_manager',
                                   autospec=True) as manager_mock, \
                 mock.patch.object(redfish_utils, 'get_chassis',
                                   autospec=True) as chassis_mock, \
                 mock.patch.object(time, 'time', autospec=True) as time_mock:

                # Mock system and manager success, NetworkAdapters failure
                system_mock.return_value = mock.Mock()
                manager_mock.return_value = mock.Mock()
                chassis_mock.side_effect = exception.RedfishError(
                    'chassis error')

                # Mock time progression to exceed timeout
                time_mock.side_effect = [0, 500]

                # Should raise RedfishError due to timeout
                self.assertRaises(exception.RedfishError,
                                  firmware._validate_resources_stability,
                                  task.node)

    def test__validate_resources_stability_custom_config(self):
        """Test BMC resource validation with custom configuration values."""
        cfg.CONF.set_override('firmware_update_required_successes', 5,
                              'redfish')
        cfg.CONF.set_override('firmware_update_validation_interval', 5,
                              'redfish')

        firmware = redfish_fw.RedfishFirmware()

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            with mock.patch.object(redfish_utils, 'get_system',
                                   autospec=True) as system_mock, \
                 mock.patch.object(redfish_utils, 'get_manager',
                                   autospec=True) as manager_mock, \
                 mock.patch.object(redfish_utils, 'get_chassis',
                                   autospec=True) as chassis_mock, \
                 mock.patch.object(time, 'time', autospec=True) as time_mock, \
                 mock.patch.object(time, 'sleep',
                                   autospec=True) as sleep_mock:

                # Mock successful resource responses
                system_mock.return_value = mock.Mock()
                manager_mock.return_value = mock.Mock()
                net_adapters = chassis_mock.return_value.network_adapters
                net_adapters.get_members.return_value = []

                # Mock time progression (5 successful attempts)
                time_mock.side_effect = [0, 5, 10, 15, 20, 25]

                # Should complete successfully after 5 consecutive successes
                firmware._validate_resources_stability(task.node)

                # Verify all resources checked 5 times (custom required)
                self.assertEqual(system_mock.call_count, 5)
                self.assertEqual(manager_mock.call_count, 5)
                self.assertEqual(chassis_mock.call_count, 5)

                # Verify sleep was called with custom interval
                expected_calls = [mock.call(5)] * 4  # 4 sleeps between 5
                sleep_mock.assert_has_calls(expected_calls)

    def test__validate_resources_stability_network_adapters_none(self):
        """Test validation succeeds when network_adapters is None."""
        firmware = redfish_fw.RedfishFirmware()

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            with mock.patch.object(redfish_utils, 'get_system',
                                   autospec=True) as system_mock, \
                 mock.patch.object(redfish_utils, 'get_manager',
                                   autospec=True) as manager_mock, \
                 mock.patch.object(redfish_utils, 'get_chassis',
                                   autospec=True) as chassis_mock, \
                 mock.patch.object(time, 'time', autospec=True) as time_mock, \
                 mock.patch.object(time, 'sleep', autospec=True):

                # Mock successful resource responses but network_adapters None
                system_mock.return_value = mock.Mock()
                manager_mock.return_value = mock.Mock()
                chassis_mock.return_value.network_adapters = None

                # Mock time progression to simulate consecutive successes
                time_mock.side_effect = [0, 1, 2, 3]

                # Should complete successfully (None network_adapters is OK)
                firmware._validate_resources_stability(task.node)

                # Verify all resources were checked 3 times
                self.assertEqual(system_mock.call_count, 3)
                self.assertEqual(manager_mock.call_count, 3)
                self.assertEqual(chassis_mock.call_count, 3)

    def test__validate_resources_stability_network_adapters_missing_attr(self):
        """Test validation succeeds when network_adapters is missing."""
        firmware = redfish_fw.RedfishFirmware()

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            with mock.patch.object(redfish_utils, 'get_system',
                                   autospec=True) as system_mock, \
                 mock.patch.object(redfish_utils, 'get_manager',
                                   autospec=True) as manager_mock, \
                 mock.patch.object(redfish_utils, 'get_chassis',
                                   autospec=True) as chassis_mock, \
                 mock.patch.object(time, 'time', autospec=True) as time_mock, \
                 mock.patch.object(time, 'sleep', autospec=True):

                # Mock successful resource responses
                system_mock.return_value = mock.Mock()
                manager_mock.return_value = mock.Mock()
                # network_adapters raises MissingAttributeError
                type(chassis_mock.return_value).network_adapters = (
                    mock.PropertyMock(
                        side_effect=sushy.exceptions.MissingAttributeError))

                # Mock time progression to simulate consecutive successes
                time_mock.side_effect = [0, 1, 2, 3]

                # Should complete successfully (missing network_adapters is OK)
                firmware._validate_resources_stability(task.node)

                # Verify all resources were checked 3 times
                self.assertEqual(system_mock.call_count, 3)
                self.assertEqual(manager_mock.call_count, 3)
                self.assertEqual(chassis_mock.call_count, 3)

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    def test__validate_resources_stability_badrequest_error(self, mock_log):
        """Test BMC resource validation handles BadRequestError correctly."""
        firmware = redfish_fw.RedfishFirmware()

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            with mock.patch.object(redfish_utils, 'get_system',
                                   autospec=True) as system_mock, \
                 mock.patch.object(time, 'time', autospec=True) as time_mock, \
                 mock.patch.object(time, 'sleep', autospec=True):

                # Mock BadRequestError from sushy with proper arguments
                mock_response = mock.Mock()
                mock_response.status_code = 400
                system_mock.side_effect = sushy.exceptions.BadRequestError(
                    'http://test', mock_response, mock_response)

                # Mock time progression: start at 0, try once at 10, timeout
                # at 500, this allows at least one loop iteration to trigger
                # the exception
                time_mock.side_effect = [0, 10, 500]

                # Should raise RedfishError due to timeout
                self.assertRaises(exception.RedfishError,
                                  firmware._validate_resources_stability,
                                  task.node)

                # Verify verbose logging about BMC recovery was called
                expected_log_call = mock.call(
                    'BMC resource validation failed for node %(node)s: '
                    '%(error)s. This may indicate the BMC is still '
                    'restarting or recovering from firmware update.',
                    {'node': task.node.uuid, 'error': mock.ANY})
                mock_log.debug.assert_has_calls([expected_log_call])

    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(deploy_utils, 'set_async_step_flags', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_execute_firmware_update',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_update_bmc_uses_configured_timeout(self, mock_get_update_service,
                                                mock_execute_fw_update,
                                                mock_set_async_flags,
                                                mock_get_system,
                                                mock_get_manager):
        """Test BMC firmware update sets up version checking."""
        settings = [{'component': 'bmc', 'url': 'http://bmc/v1.0.0'}]

        # Mock system
        mock_system = mock.Mock()
        mock_get_system.return_value = mock_system

        # Mock BMC version reading
        mock_manager = mock.Mock()
        mock_manager.firmware_version = '1.0.0'
        mock_get_manager.return_value = mock_manager

        # add task_monitor to the side effect
        mock_execute_fw_update.side_effect = self._mock_exc_fwup_side_effect

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.service_step = {'step': 'update',
                                      'interface': 'firmware'}
            result = task.driver.firmware.update(task, settings)

            # BMC uses version checking, not immediate reboot
            mock_set_async_flags.assert_called_once_with(
                task.node,
                reboot=False,
                polling=True
            )
            # Verify BMC version check tracking is set up
            info = task.node.driver_internal_info
            fw_updates = info.get('redfish_fw_updates', [])
            self.assertEqual(1, len(fw_updates))
            self.assertIn('bmc_check_start_time', fw_updates[0])
            self.assertIn('bmc_fw_version_before_update', info)
            self.assertEqual(states.SERVICEWAIT, result)

    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(deploy_utils, 'set_async_step_flags', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_execute_firmware_update',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_update_bmc_uses_bmc_constant(self, mock_get_update_service,
                                          mock_execute_fw_update,
                                          mock_set_async_flags,
                                          mock_get_system,
                                          mock_get_manager):
        """Test BMC firmware update detection works with BMC constant."""
        settings = [{'component': redfish_utils.BMC,
                     'url': 'http://bmc/v1.0.0'}]

        # Mock system
        mock_system = mock.Mock()
        mock_get_system.return_value = mock_system

        # Mock BMC version reading
        mock_manager = mock.Mock()
        mock_manager.firmware_version = '1.0.0'
        mock_get_manager.return_value = mock_manager

        # add task_monitor to the side effect
        mock_execute_fw_update.side_effect = self._mock_exc_fwup_side_effect

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.service_step = {'step': 'update',
                                      'interface': 'firmware'}
            result = task.driver.firmware.update(task, settings)

            # BMC uses version checking, not immediate reboot
            mock_set_async_flags.assert_called_once_with(
                task.node,
                reboot=False,
                polling=True
            )
            # Verify BMC version check tracking is set up
            info = task.node.driver_internal_info
            fw_updates = info.get('redfish_fw_updates', [])
            self.assertEqual(1, len(fw_updates))
            self.assertIn('bmc_check_start_time', fw_updates[0])
            self.assertIn('bmc_fw_version_before_update', info)
            self.assertEqual(states.SERVICEWAIT, result)

    @mock.patch.object(redfish_fw.RedfishFirmware, '_execute_firmware_update',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_update_records_version_before_submitting(
            self, update_service_mock, execute_mock):
        self.read_version_mock.return_value = '1.0'

        def submit(firmware, node, update_service, settings):
            # The version is read before the update is submitted.
            self.assertEqual('1.0', settings[0]['version_before_update'])
            self._mock_exc_fwup_side_effect(firmware, node, update_service,
                                            settings)

        execute_mock.side_effect = submit
        settings = [{'component': 'bios', 'url': 'http://bios/v1.1'}]
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.service_step = {'step': 'update',
                                      'interface': 'firmware'}
            task.driver.firmware.update(task, settings)

            execute_mock.assert_called_once()
            self.read_version_mock.assert_called_once_with(mock.ANY, task,
                                                           'bios')
            fw_updates = task.node.driver_internal_info['redfish_fw_updates']
            self.assertEqual('1.0', fw_updates[0]['version_before_update'])

    @mock.patch.object(redfish_fw.RedfishFirmware, '_execute_firmware_update',
                       autospec=True)
    def test_continue_updates_records_version_before_submitting(
            self, execute_mock):
        self.read_version_mock.return_value = '1.0'
        submitted = []
        execute_mock.side_effect = (
            lambda firmware, node, update_service, settings:
            submitted.append(dict(settings[0])))
        settings = [{'component': 'bios', 'url': 'http://bios/v1.0',
                     'verify': {}},
                    {'component': 'bios', 'url': 'http://bios/v1.1'}]
        with task_manager.acquire(self.context, self.node.uuid) as task:
            task.driver.firmware._continue_updates(task, mock.Mock(),
                                                   settings)

        self.assertEqual(1, len(submitted))
        self.assertEqual('http://bios/v1.1', submitted[0]['url'])
        self.assertEqual('1.0', submitted[0]['version_before_update'])

    @mock.patch.object(deploy_utils, 'set_async_step_flags', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_execute_firmware_update',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_update_non_bmc_uses_wait_parameter(self, mock_get_update_service,
                                                mock_execute_fw_update,
                                                mock_set_async_flags):
        """Test non-BMC firmware update with wait parameter (obsolete)."""
        # NOTE: This test is kept for historical reference but the wait
        # parameter on BIOS updates is no longer used as BIOS reboots
        # immediately when task starts rather than waiting
        settings = [{'component': 'bios', 'url': 'http://bios/v1.0.0',
                     'wait': 120}]

        # add task_monitor to the side effect
        mock_execute_fw_update.side_effect = self._mock_exc_fwup_side_effect

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.service_step = {'step': 'update',
                                      'interface': 'firmware'}
            result = task.driver.firmware.update(task, settings)

            # Verify reboot=True is set for BIOS
            mock_set_async_flags.assert_called_once_with(
                task.node,
                reboot=True,
                polling=True
            )
            self.assertEqual(states.SERVICEWAIT, result)

    @mock.patch.object(deploy_utils, 'set_async_step_flags', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_execute_firmware_update',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_update_non_bmc_no_wait_parameter(self, mock_get_update_service,
                                              mock_execute_fw_update,
                                              mock_set_async_flags):
        """Test non-BMC firmware update without wait parameter."""
        settings = [{'component': 'bios', 'url': 'http://bios/v1.0.0'}]

        # add task_monitor to the side effect
        mock_execute_fw_update.side_effect = self._mock_exc_fwup_side_effect

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.service_step = {'step': 'update',
                                      'interface': 'firmware'}
            result = task.driver.firmware.update(task, settings)

            # Verify reboot=True is set for BIOS
            mock_set_async_flags.assert_called_once_with(
                task.node,
                reboot=True,
                polling=True
            )
            self.assertEqual(states.SERVICEWAIT, result)

    @mock.patch.object(deploy_utils, 'set_async_step_flags', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_execute_firmware_update',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_update_mixed_components_with_bmc(self, mock_get_update_service,
                                              mock_execute_fw_update,
                                              mock_set_async_flags):
        """Test mixed component update with BIOS and BMC."""
        settings = [
            {'component': 'bios', 'url': 'http://bios/v1.0.0', 'wait': 120},
            {'component': 'bmc', 'url': 'http://bmc/v1.0.0', 'wait': 60}
        ]

        # add task_monitor to the side effect
        mock_execute_fw_update.side_effect = self._mock_exc_fwup_side_effect

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.service_step = {'step': 'update',
                                      'interface': 'firmware'}
            result = task.driver.firmware.update(task, settings)

            # First component is BIOS, so reboot=True
            mock_set_async_flags.assert_called_once_with(
                task.node,
                reboot=True,
                polling=True
            )
            self.assertEqual(states.SERVICEWAIT, result)

    @mock.patch.object(deploy_utils, 'set_async_step_flags', autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_execute_firmware_update',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_update_bmc_with_explicit_wait(self, mock_get_update_service,
                                           mock_execute_fw_update,
                                           mock_get_system,
                                           mock_get_manager,
                                           mock_set_async_flags):
        """Test BMC update with explicit wait."""
        settings = [{'component': 'bmc', 'url': 'http://bmc/v1.0.0',
                     'wait': 90}]

        # Mock system
        mock_system = mock.Mock()
        mock_get_system.return_value = mock_system

        # Mock BMC version reading
        mock_manager = mock.Mock()
        mock_manager.firmware_version = '1.0.0'
        mock_get_manager.return_value = mock_manager

        # add task_monitor to the side effect
        mock_execute_fw_update.side_effect = self._mock_exc_fwup_side_effect

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.service_step = {'step': 'update',
                                      'interface': 'firmware'}
            result = task.driver.firmware.update(task, settings)

            # BMC uses version checking, not immediate reboot
            mock_set_async_flags.assert_called_once_with(
                task.node,
                reboot=False,
                polling=True
            )
            # Verify wait time is stored
            info = task.node.driver_internal_info
            fw_updates = info['redfish_fw_updates']
            self.assertEqual(90, fw_updates[0]['wait'])
            self.assertEqual(states.SERVICEWAIT, result)

    @mock.patch.object(deploy_utils, 'set_async_step_flags', autospec=True)
    @mock.patch.object(redfish_utils, 'get_manager', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_execute_firmware_update',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_update_bmc_no_immediate_reboot(self, mock_get_update_service,
                                            mock_execute_fw_update,
                                            mock_get_system,
                                            mock_get_manager,
                                            mock_set_async_flags):
        """Test BMC firmware update does not set immediate reboot."""
        settings = [{'component': 'bmc', 'url': 'http://bmc/v1.0.0'}]

        # Mock system
        mock_system = mock.Mock()
        mock_get_system.return_value = mock_system

        # Mock BMC version reading
        mock_manager = mock.Mock()
        mock_manager.firmware_version = '1.0.0'
        mock_get_manager.return_value = mock_manager

        # add task_monitor to the side effect
        mock_execute_fw_update.side_effect = self._mock_exc_fwup_side_effect

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.service_step = {'step': 'update',
                                      'interface': 'firmware'}
            result = task.driver.firmware.update(task, settings)

            # Verify reboot=False for BMC updates
            mock_set_async_flags.assert_called_once_with(
                task.node,
                reboot=False,
                polling=True
            )
            # Verify we return wait state to keep step active
            self.assertEqual(states.SERVICEWAIT, result)

            # Verify BMC version check tracking is set up
            info = task.node.driver_internal_info
            fw_updates = info.get('redfish_fw_updates', [])
            self.assertEqual(1, len(fw_updates))
            self.assertIn('bmc_check_start_time', fw_updates[0])
            self.assertIn('bmc_fw_version_before_update', info)

    @mock.patch.object(deploy_utils, 'set_async_step_flags', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_execute_firmware_update',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_update_nic_no_immediate_reboot(self, mock_get_update_service,
                                            mock_execute_fw_update,
                                            mock_set_async_flags):
        """Test NIC firmware update sets reboot flag, waits for task."""
        settings = [{'component': 'nic:BCM57414', 'url': 'http://nic/v1.0.0'}]

        # add task_monitor to the side effect
        mock_execute_fw_update.side_effect = self._mock_exc_fwup_side_effect

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.service_step = {'step': 'update',
                                      'interface': 'firmware'}
            result = task.driver.firmware.update(task, settings)

            # Verify reboot=False for NIC updates (task monitoring logic
            # will decide whether to trigger a reboot)
            mock_set_async_flags.assert_called_once_with(
                task.node,
                reboot=False,
                polling=True
            )
            # Verify we return wait state to keep step active
            self.assertEqual(states.SERVICEWAIT, result)

    @mock.patch.object(deploy_utils, 'set_async_step_flags', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_execute_firmware_update',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_update_bios_sets_reboot_flag(self, mock_get_update_service,
                                          mock_execute_fw_update,
                                          mock_set_async_flags):
        """Test BIOS firmware update sets reboot flag."""
        settings = [{'component': 'bios', 'url': 'http://bios/v1.0.0'}]

        # add task_monitor to the side effect
        mock_execute_fw_update.side_effect = self._mock_exc_fwup_side_effect

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            # Set up node as if in service step
            task.node.service_step = {'step': 'update',
                                      'interface': 'firmware'}
            result = task.driver.firmware.update(task, settings)

            # Verify reboot=True for BIOS updates
            mock_set_async_flags.assert_called_once_with(
                task.node,
                reboot=True,
                polling=True
            )
            # Verify we return wait state to keep step active
            self.assertEqual(states.SERVICEWAIT, result)

    @mock.patch.object(timeutils, 'utcnow', autospec=True)
    @mock.patch.object(timeutils, 'parse_isotime', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(deploy_utils, 'set_async_step_flags', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_get_current_bmc_version', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_bmc_version_check_timeout_sets_reboot_flag(
            self, mock_get_update_service, mock_get_bmc_version,
            mock_set_async_flags, mock_continue_updates,
            mock_parse_isotime, mock_utcnow):
        """Test BMC version check timeout sets reboot request flag."""
        import datetime
        start_time = datetime.datetime(2025, 1, 1, 0, 0, 0,
                                       tzinfo=datetime.timezone.utc)
        current_time = start_time + datetime.timedelta(seconds=301)
        mock_parse_isotime.return_value = start_time
        mock_utcnow.return_value = current_time
        settings = [{'component': 'bmc', 'url': 'http://bmc/v1.0.0',
                     'wait': 300, 'task_monitor': '/tasks/1',
                     'bmc_check_start_time': '2025-01-01T00:00:00.000000'}]

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            # Set up node with BMC version checking in progress
            task.node.set_driver_internal_info(
                'redfish_fw_updates', settings)

            # Mock BMC is unresponsive
            mock_get_bmc_version.return_value = None

            # Call the BMC update completion handler
            firmware_interface = redfish_fw.RedfishFirmware()
            firmware_interface._handle_bmc_update_completion(
                task, mock_get_update_service.return_value,
                settings, settings[0])

            # Verify reboot flag is set
            info = task.node.driver_internal_info
            self.assertTrue(info.get('firmware_reboot_requested'))

            # Verify async flags updated with reboot=True
            mock_set_async_flags.assert_called_once_with(
                task.node,
                reboot=True,
                polling=True
            )

            # Verify _continue_updates was called
            mock_continue_updates.assert_called_once()

    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_validate_resources_stability', autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_get_current_bmc_version', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_bmc_version_change_with_multiple_components_triggers_reboot(
            self, mock_get_update_service, mock_get_bmc_version,
            mock_continue_updates, mock_power_action, validate_mock):
        """Test BMC version change with multiple components triggers reboot."""
        settings = [
            {'component': 'bmc', 'url': 'http://bmc/v1.0.0',
             'wait': 300, 'task_monitor': '/tasks/1',
             'bmc_check_start_time': '2025-01-01T00:00:00.000000'},
            {'component': 'nic:BCM57414', 'url': 'http://nic/v1.0.0',
             'task_monitor': '/tasks/2'}
        ]

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            # Set up node with BMC version before update
            task.node.set_driver_internal_info(
                'bmc_fw_version_before_update', '1.0.0')
            task.node.set_driver_internal_info(
                'redfish_fw_updates', settings)

            # Mock BMC version has changed
            mock_get_bmc_version.return_value = '2.0.0'

            # Call the BMC update completion handler
            firmware_interface = redfish_fw.RedfishFirmware()
            firmware_interface._handle_bmc_update_completion(
                task, mock_get_update_service.return_value,
                settings, settings[0])

            # Verify version check was called
            mock_get_bmc_version.assert_called_once_with(
                firmware_interface, task.node)

            # Verify the reboot is to be verified before continuing
            info = task.node.driver_internal_info
            fw_updates = info.get('redfish_fw_updates', [])
            self.assertIn('verify', fw_updates[0])

            # Verify bmc_fw_version_before_update is removed
            self.assertNotIn('bmc_fw_version_before_update', info)

            # Verify settings were saved
            self.assertEqual(2, len(fw_updates))

            # Verify reboot was triggered, once the BMC is stable
            validate_mock.assert_called_once_with(firmware_interface,
                                                  task.node)
            mock_power_action.assert_called_once_with(
                task, states.REBOOT, None)

            # Verify _continue_updates was NOT called (reboot happens first)
            mock_continue_updates.assert_not_called()

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_get_current_bmc_version', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_bmc_version_change_last_component_continues_updates(
            self, mock_get_update_service, mock_get_bmc_version,
            mock_power_action, mock_continue_updates):
        """Test BMC version change as last component continues updates."""
        settings = [
            {'component': 'bmc', 'url': 'http://bmc/v1.0.0',
             'wait': 300, 'task_monitor': '/tasks/1',
             'bmc_check_start_time': '2025-01-01T00:00:00.000000'}
        ]

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            # Set up node with BMC version before update
            task.node.set_driver_internal_info(
                'bmc_fw_version_before_update', '1.0.0')
            task.node.set_driver_internal_info(
                'redfish_fw_updates', settings)

            # Mock BMC version has changed
            mock_get_bmc_version.return_value = '2.0.0'

            # Call the BMC update completion handler
            firmware_interface = redfish_fw.RedfishFirmware()
            firmware_interface._handle_bmc_update_completion(
                task, mock_get_update_service.return_value,
                settings, settings[0])

            # Verify version check was called
            mock_get_bmc_version.assert_called_once_with(
                firmware_interface, task.node)

            # Verify bmc_fw_version_before_update is removed
            info = task.node.driver_internal_info
            self.assertNotIn('bmc_fw_version_before_update', info)

            # Verify bmc_update_completed flag is NOT set (last component)
            fw_updates = info.get('redfish_fw_updates', [])
            self.assertNotIn('bmc_update_completed', fw_updates[0])

            # Verify reboot was NOT triggered (last component)
            mock_power_action.assert_not_called()

            # Verify _continue_updates WAS called (proceeds to completion)
            mock_continue_updates.assert_called_once_with(
                firmware_interface, task,
                mock_get_update_service.return_value, settings)

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(deploy_utils, 'set_async_step_flags', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_validate_resources_stability', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_nic_completion_sets_reboot_flag(
            self, mock_get_task_monitor, mock_get_update_service,
            mock_validate_resources, mock_set_async_flags,
            mock_continue_updates):
        """Test NIC firmware task completion sets reboot request flag."""
        settings = [{'component': 'nic:BCM57414',
                     'url': 'http://nic/v1.0.0',
                     'task_monitor': '/tasks/1'}]

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            # Set up node with NIC update in progress
            # Set nic_needs_post_completion_reboot to simulate hardware
            # that started update immediately but needs reboot after completion
            settings[0]['nic_needs_post_completion_reboot'] = True
            task.node.clean_step = {'interface': 'firmware',
                                    'step': 'update'}
            task.node.set_driver_internal_info(
                'redfish_fw_updates', settings)

            # Mock task completion
            mock_task_monitor = mock.Mock()
            mock_task_monitor.is_processing = False
            mock_task = mock.Mock()
            mock_task.task_state = sushy.TASK_STATE_COMPLETED
            mock_task.task_status = sushy.HEALTH_OK
            mock_task.messages = []
            mock_task_monitor.get_task.return_value = mock_task
            mock_get_task_monitor.return_value = mock_task_monitor

            # Call the check method
            firmware_interface = redfish_fw.RedfishFirmware()
            firmware_interface._check_node_redfish_firmware_update(task)

            # Verify reboot flag is set
            info = task.node.driver_internal_info
            self.assertTrue(info.get('firmware_reboot_requested'))

            # Verify _continue_updates was called
            mock_continue_updates.assert_called_once()

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(deploy_utils, 'set_async_step_flags', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_validate_resources_stability', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_nic_completion_reboot_already_triggered(
            self, mock_get_task_monitor, mock_get_update_service,
            mock_validate_resources, mock_set_async_flags,
            mock_continue_updates):
        """Test NIC completion when reboot was triggered during Starting."""
        settings = [{'component': 'nic:BCM57414',
                     'url': 'http://nic/v1.0.0',
                     'task_monitor': '/tasks/1',
                     'nic_reboot_triggered': True,
                     'nic_starting_timestamp': '2025-01-01T00:00:00',
                     'nic_needs_post_completion_reboot': True}]

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.clean_step = {'interface': 'firmware',
                                    'step': 'update'}
            task.node.set_driver_internal_info(
                'redfish_fw_updates', settings)

            mock_task_monitor = mock.Mock()
            mock_task_monitor.is_processing = False
            mock_task = mock.Mock()
            mock_task.task_state = sushy.TASK_STATE_COMPLETED
            mock_task.task_status = sushy.HEALTH_OK
            mock_task.messages = []
            mock_task_monitor.get_task.return_value = mock_task
            mock_get_task_monitor.return_value = mock_task_monitor

            firmware_interface = redfish_fw.RedfishFirmware()
            firmware_interface._check_node_redfish_firmware_update(task)

            # Reboot already happened - no reboot flag should be set
            info = task.node.driver_internal_info
            self.assertIsNone(info.get('firmware_reboot_requested'))

            # All NIC-specific flags should be cleaned up
            updated_settings = info['redfish_fw_updates']
            self.assertNotIn('nic_reboot_triggered', updated_settings[0])
            self.assertNotIn('nic_starting_timestamp', updated_settings[0])
            self.assertNotIn('nic_needs_post_completion_reboot',
                             updated_settings[0])

            mock_continue_updates.assert_called_once()

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(deploy_utils, 'set_async_step_flags', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_validate_resources_stability', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_nic_completion_no_flags_requests_reboot(
            self, mock_get_task_monitor, mock_get_update_service,
            mock_validate_resources, mock_set_async_flags,
            mock_continue_updates, mock_log):
        """Test NIC completion with no flags set requests reboot for safety."""
        settings = [{'component': 'nic:BCM57414',
                     'url': 'http://nic/v1.0.0',
                     'task_monitor': '/tasks/1'}]

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.clean_step = {'interface': 'firmware',
                                    'step': 'update'}
            task.node.set_driver_internal_info(
                'redfish_fw_updates', settings)

            mock_task_monitor = mock.Mock()
            mock_task_monitor.is_processing = False
            mock_task = mock.Mock()
            mock_task.task_state = sushy.TASK_STATE_COMPLETED
            mock_task.task_status = sushy.HEALTH_OK
            mock_task.messages = []
            mock_task_monitor.get_task.return_value = mock_task
            mock_get_task_monitor.return_value = mock_task_monitor

            firmware_interface = redfish_fw.RedfishFirmware()
            firmware_interface._check_node_redfish_firmware_update(task)

            # Neither flag was set - reboot requested for safety
            info = task.node.driver_internal_info
            self.assertTrue(info.get('firmware_reboot_requested'))

            # Verify warning was logged
            mock_log.warning.assert_any_call(
                'NIC firmware update task completed for node '
                '%(node)s but no reboot flag was set (task may have '
                'completed very quickly). Requesting reboot to ensure '
                'firmware is applied.', {'node': task.node.uuid})

            mock_continue_updates.assert_called_once()

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(deploy_utils, 'set_async_step_flags', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_validate_resources_stability', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_nic_completion_cleans_up_all_flags(
            self, mock_get_task_monitor, mock_get_update_service,
            mock_validate_resources, mock_set_async_flags,
            mock_continue_updates):
        """Test NIC completion cleans up all NIC-specific flags."""
        settings = [{'component': 'nic:BCM57414',
                     'url': 'http://nic/v1.0.0',
                     'task_monitor': '/tasks/1',
                     'nic_needs_post_completion_reboot': True,
                     'nic_starting_timestamp': '2025-01-01T00:00:00',
                     'nic_reboot_triggered': False}]

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.clean_step = {'interface': 'firmware',
                                    'step': 'update'}
            task.node.set_driver_internal_info(
                'redfish_fw_updates', settings)

            mock_task_monitor = mock.Mock()
            mock_task_monitor.is_processing = False
            mock_task = mock.Mock()
            mock_task.task_state = sushy.TASK_STATE_COMPLETED
            mock_task.task_status = sushy.HEALTH_OK
            mock_task.messages = []
            mock_task_monitor.get_task.return_value = mock_task
            mock_get_task_monitor.return_value = mock_task_monitor

            firmware_interface = redfish_fw.RedfishFirmware()
            firmware_interface._check_node_redfish_firmware_update(task)

            # needs_post_reboot was True, so reboot flag should be set
            info = task.node.driver_internal_info
            self.assertTrue(info.get('firmware_reboot_requested'))

            # All NIC-specific flags should be cleaned up
            updated_settings = info['redfish_fw_updates']
            self.assertNotIn('nic_needs_post_completion_reboot',
                             updated_settings[0])
            self.assertNotIn('nic_starting_timestamp', updated_settings[0])
            self.assertNotIn('nic_reboot_triggered', updated_settings[0])

            mock_continue_updates.assert_called_once()

    # NOTE(zigo): cache_firmware_components makes real HTTP calls to the
    # node's fake BMC address, which may hang for longer than the per-test
    # 60s SIGALRM timeout in restricted-network build environments
    # (see Debian bug #1149372).
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       'cache_firmware_components', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_validate_resources_stability', autospec=True)
    @mock.patch.object(manager_utils, 'notify_conductor_resume_clean',
                       autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_clear_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_final_update_with_reboot_flag_triggers_reboot(
            self, mock_get_update_service, mock_clear_updates,
            mock_power_action, mock_resume_clean, validate_mock,
            cache_firmware_components_mock):
        """Test final firmware update with reboot flag triggers reboot."""
        settings = [{'component': 'bmc', 'url': 'http://bmc/v1.0.0',
                     'task_monitor': '/tasks/1'}]

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            # Set up node as if in cleaning
            task.node.clean_step = {'step': 'update', 'interface': 'firmware'}

            # Set up final update with reboot requested
            task.node.set_driver_internal_info(
                'redfish_fw_updates', settings)
            task.node.set_driver_internal_info(
                'firmware_reboot_requested', True)

            # Call _continue_updates with last firmware
            firmware_interface = redfish_fw.RedfishFirmware()
            firmware_interface._continue_updates(
                task, mock_get_update_service.return_value, settings)

            # Verify reboot was triggered
            mock_power_action.assert_called_once_with(
                task, states.REBOOT, None)
            self.assertNotIn('firmware_reboot_requested',
                             task.node.driver_internal_info)

            # The step resumes only once the update has been verified
            self.assertIn('verify', settings[0])
            mock_clear_updates.assert_not_called()
            # The BMC is validated after its update, before the reboot.
            validate_mock.assert_called_once()
            cache_firmware_components_mock.assert_not_called()
            mock_resume_clean.assert_not_called()

    # NOTE(zigo): cache_firmware_components makes real HTTP calls to the
    # node's fake BMC address, which may hang for longer than the per-test
    # 60s SIGALRM timeout in restricted-network build environments
    # (see Debian bug #1149372).
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       'cache_firmware_components', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_validate_resources_stability', autospec=True)
    @mock.patch.object(manager_utils, 'notify_conductor_resume_clean',
                       autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_clear_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_final_update_without_reboot_flag_no_reboot(
            self, mock_get_update_service, mock_clear_updates,
            mock_power_action, mock_resume_clean, validate_mock,
            cache_firmware_components_mock):
        """Test final firmware update without reboot flag skips reboot."""
        settings = [{'component': 'bmc', 'url': 'http://bmc/v1.0.0',
                     'task_monitor': '/tasks/1'}]

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            # Set up node as if in cleaning
            task.node.clean_step = {'step': 'update', 'interface': 'firmware'}

            # Set up final update WITHOUT reboot requested
            task.node.set_driver_internal_info(
                'redfish_fw_updates', settings)
            # Don't set firmware_reboot_requested

            # Call _continue_updates with last firmware
            firmware_interface = redfish_fw.RedfishFirmware()
            firmware_interface._continue_updates(
                task, mock_get_update_service.return_value, settings)

            # Verify reboot was NOT triggered
            mock_power_action.assert_not_called()

            # Verify BMC validation was called before resuming conductor
            validate_mock.assert_called_once()
            # Verify firmware components were refreshed before resuming
            cache_firmware_components_mock.assert_called_once()

            # Verify resume clean was still called
            mock_resume_clean.assert_called_once_with(task)

    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_bios_reboot_on_task_starting(
            self, mock_get_task_monitor, mock_get_update_service,
            mock_power_action):
        """Test BIOS update triggers reboot when task reaches STARTING."""
        settings = [{'component': 'bios', 'url': 'http://bios/v1.0.1',
                     'task_monitor': '/tasks/1'}]

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            # Set up node with BIOS update in progress
            task.node.set_driver_internal_info('redfish_fw_updates', settings)
            task.node.clean_step = {'step': 'update', 'interface': 'firmware'}

            # Mock task monitor to return is_processing=True
            mock_task_monitor = mock.Mock()
            mock_task_monitor.is_processing = True
            mock_get_task_monitor.return_value = mock_task_monitor

            # Mock the task state as STARTING
            mock_task = mock.Mock()
            mock_task.task_state = sushy.TASK_STATE_STARTING
            mock_task_monitor.get_task.return_value = mock_task

            # Call the check method
            firmware_interface = redfish_fw.RedfishFirmware()
            firmware_interface._check_node_redfish_firmware_update(task)

            # Verify reboot was triggered
            mock_power_action.assert_called_once_with(
                task, states.REBOOT, None)

            # Verify the flag was set to prevent repeated reboots
            updated_settings = task.node.driver_internal_info[
                'redfish_fw_updates']
            self.assertTrue(updated_settings[0].get('bios_reboot_triggered'))

    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_bios_no_repeated_reboot_after_flag_set(
            self, mock_get_task_monitor, mock_get_update_service,
            mock_power_action):
        """Test BIOS update doesn't reboot again after flag is set."""
        settings = [{'component': 'bios', 'url': 'http://bios/v1.0.1',
                     'task_monitor': '/tasks/1',
                     'bios_reboot_triggered': True}]

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            # Set up node with BIOS update in progress and flag already set
            task.node.set_driver_internal_info('redfish_fw_updates', settings)
            task.node.clean_step = {'step': 'update', 'interface': 'firmware'}

            # Mock task monitor to return is_processing=True
            mock_tm = mock.Mock()
            mock_tm.is_processing = True

            mock_task = mock.Mock()
            mock_task.task_state = sushy.TASK_STATE_RUNNING
            mock_tm.get_task.return_value = mock_task

            mock_get_task_monitor.return_value = mock_tm

            # Call the check method
            firmware_interface = redfish_fw.RedfishFirmware()
            firmware_interface._check_node_redfish_firmware_update(task)

            # Verify reboot was NOT triggered again
            mock_power_action.assert_not_called()

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_bios_reboot_on_completion_without_prior_reboot(
            self, mock_get_task_monitor, mock_get_update_service,
            mock_power_action, mock_continue_updates, mock_log):
        """Test BIOS task completion triggers reboot when not triggered before.

        This test verifies the alternate path where a BIOS firmware update
        task completes very quickly (e.g., HPE iLO staging firmware) before
        Ironic can trigger a reboot during the STARTING state. In this case,
        when the task reaches COMPLETED state and bios_reboot_triggered is
        not set, we should:
        1. Trigger a reboot to apply the staged firmware
        2. NOT call _continue_updates (return early)
        3. Set the bios_reboot_triggered flag
        """
        settings = [{'component': 'bios', 'url': 'http://bios/v1.0.1',
                     'task_monitor': '/tasks/1'}]

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            # Set up node with BIOS update in progress
            # Note: bios_reboot_triggered is NOT set
            task.node.set_driver_internal_info('redfish_fw_updates', settings)
            task.node.clean_step = {'step': 'update', 'interface': 'firmware'}

            # Mock task monitor showing task is completed
            mock_task_monitor = mock.Mock()
            mock_task_monitor.is_processing = False
            mock_task = mock.Mock()
            mock_task.task_state = sushy.TASK_STATE_COMPLETED
            mock_task.task_status = sushy.HEALTH_OK
            mock_task.messages = []
            mock_task_monitor.get_task.return_value = mock_task
            mock_get_task_monitor.return_value = mock_task_monitor

            # Call the check method
            firmware_interface = redfish_fw.RedfishFirmware()
            firmware_interface._check_node_redfish_firmware_update(task)

            # Verify reboot WAS triggered
            mock_power_action.assert_called_once_with(
                task, states.REBOOT, None)

            # Verify _continue_updates was NOT called (early return)
            mock_continue_updates.assert_not_called()

            # Verify the flag was set to prevent repeated reboots
            updated_settings = task.node.driver_internal_info[
                'redfish_fw_updates']
            self.assertTrue(updated_settings[0].get('bios_reboot_triggered'))

            # Verify LOG.info was called with the correct message
            mock_log.info.assert_any_call(
                'BIOS firmware update task completed for node '
                '%(node)s but reboot was not triggered yet. '
                'Triggering reboot now to apply staged firmware.',
                {'node': task.node.uuid})

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_bios_continue_after_completion_with_prior_reboot(
            self, mock_get_task_monitor, mock_get_update_service,
            mock_power_action, mock_continue_updates, mock_log):
        """Test BIOS task completion continues when reboot already triggered.

        This test verifies the else path where a BIOS firmware update task
        completes and the reboot was already triggered (during STARTING state).
        In this case, when the task reaches COMPLETED state and
        bios_reboot_triggered is already set, we should:
        1. NOT trigger another reboot
        2. Call _continue_updates to proceed with next firmware
        3. Clean up the bios_reboot_triggered flag
        """
        settings = [{'component': 'bios', 'url': 'http://bios/v1.0.1',
                     'task_monitor': '/tasks/1',
                     'bios_reboot_triggered': True}]  # Flag already set

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            # Set up node with BIOS update in progress
            # Note: bios_reboot_triggered IS set (reboot already happened)
            task.node.set_driver_internal_info('redfish_fw_updates', settings)
            task.node.clean_step = {'step': 'update', 'interface': 'firmware'}

            # Mock task monitor showing task is completed
            mock_task_monitor = mock.Mock()
            mock_task_monitor.is_processing = False
            mock_task = mock.Mock()
            mock_task.task_state = sushy.TASK_STATE_COMPLETED
            mock_task.task_status = sushy.HEALTH_OK
            mock_task.messages = []
            mock_task_monitor.get_task.return_value = mock_task
            mock_get_task_monitor.return_value = mock_task_monitor

            # Call the check method
            firmware_interface = redfish_fw.RedfishFirmware()
            firmware_interface._check_node_redfish_firmware_update(task)

            # Verify reboot was NOT triggered (already happened)
            mock_power_action.assert_not_called()

            # Verify _continue_updates WAS called
            mock_continue_updates.assert_called_once_with(
                firmware_interface, task, mock_get_update_service.return_value,
                settings)

            # Verify the flag was cleaned up (popped from settings)
            updated_settings = task.node.driver_internal_info[
                'redfish_fw_updates']
            self.assertIsNone(updated_settings[0].get('bios_reboot_triggered'))

            # Verify LOG.info was called with the correct message
            mock_log.info.assert_any_call(
                'BIOS firmware update task completed for node '
                '%(node)s. System was already rebooted. '
                'Proceeding with continuation.',
                {'node': task.node.uuid})

    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_bios_handle_task_starting_sets_flag_correctly(
            self, mock_get_task_monitor, mock_power_action):
        """Test _handle_bios_task_starting sets flag correctly with lock.

        This test verifies that when _handle_bios_task_starting is called:
        1. The bios_reboot_triggered flag is set
        2. task.node reflects the flag immediately after the method returns

        If node = task.node were captured BEFORE upgrade_lock (the bug),
        this test would fail because task.node would be stale and not
        have the flag.

        With the correct order (upgrade_lock first, then node = task.node),
        the test passes because changes are saved to the correct object.
        """
        settings = [{'component': 'bios', 'url': 'http://bios/v1.0.1',
                     'task_monitor': '/tasks/1'}]

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            # Set up node with BIOS update in progress
            task.node.set_driver_internal_info('redfish_fw_updates', settings)
            task.node.clean_step = {'step': 'update', 'interface': 'firmware'}
            task.node.save()

            # Mock task monitor showing STARTING state
            mock_task_monitor = mock.Mock()
            mock_task = mock.Mock()
            mock_task.task_state = sushy.TASK_STATE_STARTING
            mock_task_monitor.get_task.return_value = mock_task
            mock_get_task_monitor.return_value = mock_task_monitor

            # Mock upgrade_lock to simulate what happens in production:
            # Replace task.node with a fresh copy from DB
            original_upgrade_lock = task.upgrade_lock
            def mock_upgrade_lock():
                original_upgrade_lock()
                # Simulate production behavior: replace task.node
                # with fresh copy
                task.node = objects.Node.get(self.context, task.node.uuid)

            with mock.patch.object(task, 'upgrade_lock',
                                   side_effect=mock_upgrade_lock,
                                   autospec=True):
                # Call the actual method being tested
                firmware_interface = redfish_fw.RedfishFirmware()
                result = firmware_interface._handle_bios_task_starting(
                    task, mock_task_monitor, settings, settings[0])

            # Verify reboot was triggered
            self.assertTrue(result,
                            'Method should return True when reboot triggered')
            mock_power_action.assert_called_once()

            # CRITICAL TEST: Verify task.node has the flag
            # If the order were wrong (node captured before upgrade_lock),
            # task.node would be a stale object without the flag
            current_settings = task.node.driver_internal_info.get(
                'redfish_fw_updates', [{}])
            self.assertTrue(
                current_settings[0].get('bios_reboot_triggered'),
                'Flag must be in task.node after method returns. '
                'If this fails, node was captured before upgrade_lock.')

            # Verify the flag is also persisted to DB
            task.node.refresh()
            refreshed_settings = task.node.driver_internal_info.get(
                'redfish_fw_updates', [{}])
            self.assertTrue(
                refreshed_settings[0].get('bios_reboot_triggered'),
                'Flag must be persisted to database')


@mock.patch.object(redfish_utils, 'get_system', autospec=True)
class RedfishFirmwareVerifyTestCase(db_base.DbTestCase):
    """Rebooting the node to apply firmware, and verifying it after."""

    def setUp(self):
        super().setUp()
        self.config(enabled_hardware_types=['redfish'],
                    enabled_power_interfaces=['redfish'],
                    enabled_boot_interfaces=['redfish-virtual-media'],
                    enabled_management_interfaces=['redfish'],
                    enabled_firmware_interfaces=['redfish'])
        self.config(firmware_update_post_reboot_wait=600, group='redfish')
        self.node = obj_utils.create_test_node(
            self.context, driver='redfish', driver_info=INFO_DICT,
            provision_state=states.CLEANWAIT,
            clean_step={'step': 'update', 'interface': 'firmware'})
        self.firmware = redfish_fw.RedfishFirmware()
        self.settings = [
            {'component': 'bios', 'url': 'http://bios/v2',
             'task_monitor': '/redfish/v1/TaskService/Tasks/JID_123'},
        ]

    def _system(self, state=None, bios_version=None):
        system = mock.Mock(spec=['boot_progress', 'json', 'bios_version',
                                 'identity'])
        system.boot_progress = (mock.Mock(last_state=state)
                                if state is not None else None)
        system.json = {}
        system.bios_version = bios_version
        return system

    def _verify(self, seconds_ago=60, **kwargs):
        verify = {
            'reboot_time': (timeutils.utcnow()
                            - datetime.timedelta(seconds=seconds_ago)
                            ).isoformat(),
            'before': {'state': 'OSRunning'},
            'new_boot': False,
            'boot_passed': False,
        }
        verify.update(kwargs)
        return verify

    def _task_monitor(self, state=sushy.TASK_STATE_COMPLETED,
                      status=sushy.HEALTH_OK):
        sushy_task = mock.Mock(task_state=state, task_status=status,
                               messages=[])
        task_monitor = mock.Mock()
        task_monitor.get_task.return_value = sushy_task
        return task_monitor

    def _poll(self, verify, settings=None, jids=None):
        settings = settings or self.settings
        settings[0]['verify'] = verify
        self.node.refresh()
        self.node.set_driver_internal_info('redfish_fw_updates', settings)
        if jids:
            self.node.set_driver_internal_info('firmware_lc_jids', jids)
        self.node.save()
        verify_applied = self.firmware._verify_applied

        def record_waiting(*args):
            self.waiting = verify_applied(*args)
            return self.waiting

        with task_manager.acquire(self.context, self.node.uuid) as task, \
                mock.patch.object(self.firmware, '_verify_applied',
                                  autospec=True, side_effect=record_waiting):
            # As _check_node_redfish_firmware_update() does.
            if self.firmware._poll_verify(task, settings, settings[0]):
                self.firmware._continue_updates(
                    task, mock.sentinel.update_service, settings)
            return task

    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    def test_reboot_to_apply_records_verify(self, power_mock, get_system_mock):
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OS_RUNNING)
        self.node.set_driver_internal_info('firmware_reboot_requested', True)
        self.node.save()
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.firmware._reboot_to_apply(task, self.settings)

            power_mock.assert_called_once_with(task, states.REBOOT, None)
            info = task.node.driver_internal_info
            self.assertNotIn('firmware_reboot_requested', info)
            self.assertEqual(['JID_123'], info['firmware_lc_jids'])
            verify = info['redfish_fw_updates'][0]['verify']
            self.assertEqual({'state': 'OSRunning'}, verify['before'])

    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    def test_reboot_to_apply_upgrades_lock(self, power_mock, get_system_mock):
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OS_RUNNING)
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            self.firmware._reboot_to_apply(task, self.settings)

            self.assertFalse(task.shared)
            power_mock.assert_called_once_with(task, states.REBOOT, None)
            self.assertIn('verify',
                          task.node.driver_internal_info[
                              'redfish_fw_updates'][0])

    @mock.patch.object(manager_utils, 'cleaning_error_handler', autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    def test_reboot_to_apply_fails(self, power_mock, error_mock,
                                   get_system_mock):
        get_system_mock.side_effect = exception.RedfishError(error='boom')
        power_mock.side_effect = exception.PowerStateFailure(
            pstate=states.REBOOT)
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.firmware._reboot_to_apply(task, self.settings)

            error_mock.assert_called_once_with(task, mock.ANY,
                                               traceback=False)
            self.assertIn('Failed to reboot', error_mock.call_args[0][1])
            self.assertNotIn('redfish_fw_updates',
                             task.node.driver_internal_info)

    @mock.patch.object(redfish_fw.RedfishFirmware, '_handle_wait_completion',
                       autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_poll_verify',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_check_node_verified_update_waits(self, update_service_mock,
                                              poll_mock, wait_mock,
                                              get_system_mock):
        # The wait of an update only starts once it is verified, so a
        # running wait is handled without verifying the update again.
        for seconds_ago, done in ((60, False), (601, True)):
            with self.subTest(done=done):
                poll_mock.reset_mock()
                wait_mock.reset_mock()
                self.settings[0].update(
                    verify=self._verify(), wait=600,
                    wait_start_time=(
                        timeutils.utcnow()
                        - datetime.timedelta(seconds=seconds_ago)
                    ).isoformat())
                self.node.set_driver_internal_info('redfish_fw_updates',
                                                   self.settings)
                self.node.save()
                with task_manager.acquire(self.context,
                                          self.node.uuid) as task:
                    self.firmware._check_node_redfish_firmware_update(task)
                poll_mock.assert_not_called()
                self.assertEqual(done, wait_mock.called)

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_poll_verify',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_check_node_polls_verify(self, update_service_mock, poll_mock,
                                     continue_mock, get_system_mock):
        self.settings[0]['verify'] = self._verify()
        self.node.set_driver_internal_info('redfish_fw_updates',
                                           self.settings)
        self.node.save()
        for verified in (False, True):
            with self.subTest(verified=verified):
                poll_mock.reset_mock()
                poll_mock.return_value = verified
                with task_manager.acquire(self.context,
                                          self.node.uuid) as task:
                    self.firmware._check_node_redfish_firmware_update(task)
                    poll_mock.assert_called_once_with(
                        self.firmware, task, self.settings, self.settings[0])
                    if verified:
                        continue_mock.assert_called_once_with(
                            self.firmware, task,
                            update_service_mock.return_value, self.settings)
                    else:
                        continue_mock.assert_not_called()

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_task_still_running(self, tm_mock, continue_mock,
                                get_system_mock):
        get_system_mock.return_value = self._system()
        tm_mock.return_value = self._task_monitor(sushy.TASK_STATE_RUNNING)
        self._poll(self._verify())
        continue_mock.assert_not_called()
        self.assertEqual('its task is still Running', self.waiting)

    @mock.patch.object(manager_utils, 'cleaning_error_handler', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_task_failed(self, tm_mock, error_mock, get_system_mock):
        get_system_mock.return_value = self._system()
        tm_mock.return_value = self._task_monitor(
            sushy.TASK_STATE_EXCEPTION, sushy.HEALTH_CRITICAL)
        task = self._poll(self._verify())
        error_mock.assert_called_once_with(task, mock.ANY, traceback=False)
        self.node.refresh()
        self.assertNotIn('redfish_fw_updates', self.node.driver_internal_info)

    @mock.patch.object(manager_utils, 'cleaning_error_handler', autospec=True)
    @mock.patch.object(drac_fw, 'check_lc_jobs', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_lc_job_failed(self, tm_mock, lc_mock, error_mock,
                           get_system_mock):
        get_system_mock.return_value = self._system()
        tm_mock.side_effect = exception.RedfishResourceNotFound(error='gone')
        lc_mock.return_value = (drac_fw.LCJobStatus.ERROR, 'JID_123 failed')
        task = self._poll(self._verify(), jids=['JID_123'])
        lc_mock.assert_called_once_with(task, ['JID_123'])
        error_mock.assert_called_once_with(task, mock.ANY, traceback=False)
        self.assertIn('JID_123 failed', error_mock.call_args[0][1])

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(drac_fw, 'check_lc_jobs', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_lc_job_running(self, tm_mock, lc_mock, continue_mock,
                            get_system_mock):
        get_system_mock.return_value = self._system()
        tm_mock.side_effect = exception.RedfishResourceNotFound(error='gone')
        lc_mock.return_value = (drac_fw.LCJobStatus.RUNNING, 'JID_123')
        self._poll(self._verify(), jids=['JID_123'])
        continue_mock.assert_not_called()

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(drac_fw, 'check_lc_jobs', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_lc_job_unreadable_retries(self, tm_mock, lc_mock, continue_mock,
                                       get_system_mock):
        get_system_mock.return_value = self._system()
        tm_mock.side_effect = exception.RedfishResourceNotFound(error='gone')
        lc_mock.side_effect = sushy.exceptions.ConnectionError(
            url='x', error='boom')
        self._poll(self._verify(), jids=['JID_123'])
        continue_mock.assert_not_called()
        self.node.refresh()
        self.assertEqual(['JID_123'],
                         self.node.driver_internal_info['firmware_lc_jids'])

    @mock.patch.object(manager_utils, 'cleaning_error_handler', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(drac_fw, 'check_lc_jobs', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_lc_job_running_past_boot_wait(self, tm_mock, lc_mock,
                                           continue_mock, error_mock,
                                           get_system_mock):
        # Only the overall timeout bounds a job still applying firmware.
        get_system_mock.return_value = self._system()
        tm_mock.side_effect = exception.RedfishResourceNotFound(error='gone')
        lc_mock.return_value = (drac_fw.LCJobStatus.RUNNING, 'JID_123')
        verify = self._verify(seconds_ago=3600)
        self._poll(verify, jids=['JID_123'])
        continue_mock.assert_not_called()
        error_mock.assert_not_called()
        self.assertEqual('Lifecycle Controller jobs JID_123 are still '
                         'running', self.waiting)

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(drac_fw, 'check_lc_jobs', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_lc_jobs_unavailable(self, tm_mock, lc_mock, continue_mock,
                                 log_mock, get_system_mock):
        # Nothing to check the jobs in: the other checks decide.
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OS_RUNNING)
        tm_mock.side_effect = exception.RedfishResourceNotFound(error='gone')
        lc_mock.return_value = (drac_fw.LCJobStatus.UNAVAILABLE, None)
        self._poll(self._verify(new_boot=True), jids=['JID_123'])
        continue_mock.assert_called_once()
        self.node.refresh()
        self.assertNotIn('firmware_lc_jids', self.node.driver_internal_info)
        self.assertTrue(any('cannot be checked' in c[0][0]
                            for c in log_mock.debug.call_args_list))

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(drac_fw, 'check_lc_jobs', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_lc_done_still_needs_boot_progress(self, tm_mock, lc_mock,
                                               continue_mock,
                                               get_system_mock):
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.MEMORY)
        tm_mock.side_effect = exception.RedfishResourceNotFound(error='gone')
        lc_mock.return_value = (drac_fw.LCJobStatus.DONE, None)
        verify = self._verify()
        self._poll(verify, jids=['JID_123'])
        continue_mock.assert_not_called()
        self.node.refresh()
        self.assertNotIn('firmware_lc_jids', self.node.driver_internal_info)
        self.assertEqual('BootProgress is MemoryInitializationStarted',
                         self.waiting)

        # Finished jobs are not checked again.
        self._poll(verify)
        lc_mock.assert_called_once()

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(drac_fw, 'check_lc_jobs', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_boot_progress_holds_while_lc_running(self, tm_mock, lc_mock,
                                                  continue_mock,
                                                  get_system_mock):
        tm_mock.side_effect = exception.RedfishResourceNotFound(error='gone')
        verify = self._verify(new_boot=True)
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OS_RUNNING)
        lc_mock.return_value = (drac_fw.LCJobStatus.RUNNING, 'JID_123')
        self._poll(verify, jids=['JID_123'])
        continue_mock.assert_not_called()
        self.assertTrue(verify['boot_passed'])

        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OEM)
        lc_mock.return_value = (drac_fw.LCJobStatus.DONE, None)
        self._poll(verify)
        continue_mock.assert_called_once()

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_verify_recorded_by_earlier_version(self, tm_mock, continue_mock,
                                                get_system_mock):
        # An update rebooted to apply by an earlier version of Ironic has
        # no boot_passed, and the fields it no longer uses.
        tm_mock.return_value = self._task_monitor()
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OS_RUNNING)
        verify = self._verify(new_boot=True, waiting=None, passed=False)
        del verify['boot_passed']
        self._poll(verify)
        continue_mock.assert_called_once()

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_no_boot_progress_waits(self, tm_mock, continue_mock,
                                    get_system_mock):
        get_system_mock.return_value = self._system()
        tm_mock.return_value = self._task_monitor()
        verify = self._verify(seconds_ago=599, before={'state': None})
        self._poll(verify)
        continue_mock.assert_not_called()
        self.assertEqual('the node reports no BootProgress', self.waiting)

        self._poll(self._verify(seconds_ago=601, before={'state': None}))
        continue_mock.assert_called_once()

    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    def test_reboot_to_apply_records_version_without_boot_progress(
            self, power_mock, get_system_mock):
        # The BMC may already report the new version before the reboot, so
        # the version read before the update was submitted is kept.
        for state, recorded in ((None, {'version_before': '1.0'}),
                                (sushy.BootProgressStates.OS_RUNNING, {})):
            with self.subTest(state=state):
                get_system_mock.return_value = self._system(
                    state, bios_version='1.1')
                settings = [dict(self.settings[0],
                                 version_before_update='1.0')]
                with task_manager.acquire(self.context,
                                          self.node.uuid) as task:
                    self.firmware._reboot_to_apply(task, settings)

                    verify = task.node.driver_internal_info[
                        'redfish_fw_updates'][0]['verify']
                    self.assertEqual(
                        recorded,
                        {k: v for k, v in verify.items()
                         if k == 'version_before'})

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    def test_no_boot_progress_version_reported_before_reboot_passes(
            self, power_mock, tm_mock, continue_mock, get_system_mock):
        # sushy-tools reports the new version as soon as the update task
        # completes, before the reboot.
        get_system_mock.return_value = self._system(bios_version='1.1')
        tm_mock.return_value = self._task_monitor()
        settings = [{'component': 'bios', 'url': 'http://bios/v2',
                     'task_monitor': '/redfish/v1/TaskService/Tasks/42',
                     'version_before_update': '1.0'}]
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.firmware._reboot_to_apply(task, settings)

        self._poll(settings[0]['verify'], settings=settings)
        continue_mock.assert_called_once()
        self.assertIsNone(self.waiting)

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_no_boot_progress_new_version_passes(self, tm_mock,
                                                 continue_mock,
                                                 get_system_mock):
        # The firmware shows applied long before the wait is over.
        get_system_mock.return_value = self._system(bios_version='1.1')
        tm_mock.return_value = self._task_monitor()
        verify = self._verify(seconds_ago=60, before={'state': None},
                              version_before='1.0')
        self._poll(verify)
        continue_mock.assert_called_once()
        self.assertIsNone(self.waiting)
        self.assertTrue(verify['boot_passed'])

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_no_boot_progress_same_version_waits(self, tm_mock,
                                                 continue_mock,
                                                 get_system_mock):
        # The old version, or none at all, is no proof: the BMC may not
        # have caught up yet, or the firmware was flashed again.
        tm_mock.return_value = self._task_monitor()
        for bios_version in ('1.0', None):
            with self.subTest(bios_version=bios_version):
                get_system_mock.return_value = self._system(
                    bios_version=bios_version)
                self._poll(self._verify(seconds_ago=60,
                                        before={'state': None},
                                        version_before='1.0'))
                continue_mock.assert_not_called()
                self.assertEqual('the node reports no BootProgress',
                                 self.waiting)

    @mock.patch.object(redfish_fw.RedfishFirmware, 'retrieve_nic_components',
                       autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_no_boot_progress_new_nic_version_passes(self, tm_mock,
                                                     continue_mock, nics_mock,
                                                     get_system_mock):
        get_system_mock.return_value = self._system()
        tm_mock.return_value = self._task_monitor()
        nics_mock.return_value = [
            {'component': 'nic:NIC.2', 'current_version': '9.9'},
            {'component': 'nic:NIC.1', 'current_version': '2.0'}]
        settings = [{'component': 'nic:NIC.1', 'url': 'http://nic/v2',
                     'task_monitor': '/redfish/v1/TaskService/Tasks/JID_1'}]
        self._poll(self._verify(seconds_ago=60, before={'state': None},
                                version_before='1.0'), settings=settings)
        continue_mock.assert_called_once()

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_boot_progress_gap_is_not_proof(self, tm_mock, continue_mock,
                                            get_system_mock):
        # Reported before the reboot, missing now: Dell iDRAC reports no
        # BootProgress for a few seconds just before OSRunning.
        get_system_mock.return_value = self._system()
        tm_mock.return_value = self._task_monitor()
        verify = self._verify(new_boot=True)
        self._poll(verify)
        continue_mock.assert_not_called()
        self.assertEqual('BootProgress is not reported', self.waiting)

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_stale_boot_progress_ignored_until_reset(
            self, tm_mock, continue_mock, get_system_mock):
        tm_mock.return_value = self._task_monitor()
        verify = self._verify()
        # The state of the previous boot, and no reset yet.
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OS_RUNNING)
        self._poll(verify)
        continue_mock.assert_not_called()

        # The host resets.
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.MEMORY)
        self._poll(verify)
        continue_mock.assert_not_called()
        self.assertTrue(verify['new_boot'])

        # And boots past POST again.
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OS_RUNNING)
        self._poll(verify)
        continue_mock.assert_called_once()

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_oem_state_is_not_proof_of_reset(self, tm_mock, continue_mock,
                                             get_system_mock):
        # Dell iDRAC reports OEM after POST when no boot device is found,
        # so a boot still in progress before the reboot may end in OEM.
        tm_mock.return_value = self._task_monitor()
        verify = self._verify(before={'state': 'PCIResourceConfigStarted'})
        for state in (sushy.BootProgressStates.OEM,
                      sushy.BootProgressStates.OS_RUNNING):
            get_system_mock.return_value = self._system(state)
            self._poll(verify)
        continue_mock.assert_not_called()
        self.assertFalse(verify['new_boot'])

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_oem_after_os_running_is_reset(self, tm_mock, continue_mock,
                                           get_system_mock):
        # Dell iDRAC can report OEM for most of the boot after a reboot,
        # from the first poll until the OS runs, with no other state seen.
        tm_mock.return_value = self._task_monitor()
        verify = self._verify()
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OEM)
        self._poll(verify)
        self.assertTrue(verify['new_boot'])
        continue_mock.assert_not_called()

        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OS_RUNNING)
        self._poll(verify)
        continue_mock.assert_called_once()

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_post_not_finished(self, tm_mock, continue_mock,
                               get_system_mock):
        tm_mock.return_value = self._task_monitor()
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.MEMORY)
        self._poll(self._verify())
        continue_mock.assert_not_called()

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_cleaning_passes_after_post(self, tm_mock, continue_mock,
                                        get_system_mock):
        tm_mock.return_value = self._task_monitor()
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OS_BOOT_STARTED)
        self._poll(self._verify(new_boot=True))
        continue_mock.assert_called_once()

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_servicing_waits_for_os_running(self, tm_mock, continue_mock,
                                            get_system_mock):
        self.node.clean_step = None
        self.node.service_step = {'step': 'update', 'interface': 'firmware'}
        self.node.provision_state = states.SERVICEWAIT
        self.node.save()
        tm_mock.return_value = self._task_monitor()
        verify = self._verify(new_boot=True)
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OS_BOOT_STARTED)
        self._poll(verify)
        continue_mock.assert_not_called()
        self.assertEqual('BootProgress is OSBootStarted', self.waiting)

        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OS_RUNNING)
        self._poll(verify)
        continue_mock.assert_called_once()

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_boot_wait_expires(self, tm_mock, continue_mock, log_mock,
                               get_system_mock):
        tm_mock.return_value = self._task_monitor()
        for state in (sushy.BootProgressStates.MEMORY,
                      sushy.BootProgressStates.OS_RUNNING, None):
            with self.subTest(state=state):
                continue_mock.reset_mock()
                log_mock.reset_mock()
                get_system_mock.return_value = self._system(state)
                self._poll(self._verify(seconds_ago=599))
                continue_mock.assert_not_called()

                self._poll(self._verify(seconds_ago=601))
                continue_mock.assert_called_once()
                log_mock.warning.assert_called_once()
                self.assertIn('Not every BMC shows this',
                              log_mock.warning.call_args[0][0])

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_boot_progress_read_error_waits(self, tm_mock, continue_mock,
                                            get_system_mock):
        tm_mock.return_value = self._task_monitor()
        system = self._system()
        type(system).boot_progress = mock.PropertyMock(
            side_effect=sushy.exceptions.ConnectionError(
                url='http://bmc', error='timeout'))
        get_system_mock.return_value = system
        verify = self._verify(seconds_ago=60)
        self._poll(verify)
        continue_mock.assert_not_called()
        self.assertIn('could not be read', self.waiting)

    @mock.patch.object(manager_utils, 'cleaning_error_handler', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_task_running_past_boot_wait(self, tm_mock, continue_mock,
                                         error_mock, get_system_mock):
        # Only the overall timeout bounds a task still in progress.
        tm_mock.return_value = self._task_monitor(sushy.TASK_STATE_RUNNING)
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OS_RUNNING)
        self._poll(self._verify(seconds_ago=3600, new_boot=True))
        continue_mock.assert_not_called()
        error_mock.assert_not_called()

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_waiting_logged(self, tm_mock, continue_mock, log_mock,
                            get_system_mock):
        def waits(log):
            return [c[0][1]['reason'] for c in log.call_args_list
                    if 'not verified yet' in c[0][0]]

        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.MEMORY)
        tm_mock.return_value = self._task_monitor(sushy.TASK_STATE_RUNNING)
        verify = self._verify()
        self._poll(verify)
        self.assertEqual('its task is still Running', self.waiting)

        tm_mock.return_value = self._task_monitor()
        self._poll(verify)
        self.assertEqual('BootProgress is MemoryInitializationStarted',
                         self.waiting)
        self.assertEqual(['its task is still Running',
                          'BootProgress is MemoryInitializationStarted'],
                         waits(log_mock.debug))
        self.assertEqual([], waits(log_mock.info))
        continue_mock.assert_not_called()

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(drac_fw, 'check_lc_jobs', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_applied_logs_each_check(self, tm_mock, lc_mock, continue_mock,
                                     log_mock, get_system_mock):
        tm_mock.return_value = self._task_monitor()
        lc_mock.return_value = (drac_fw.LCJobStatus.DONE, None)
        verify = self._verify()
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.MEMORY)
        self._poll(verify, jids=['JID_123'])
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OS_RUNNING)
        self._poll(verify)
        continue_mock.assert_called_once()
        # Only the update applied is a unit of work.
        messages = [c[0][0] % c[0][1] for c in log_mock.info.call_args_list]
        self.assertEqual(1, len(messages))
        self.assertTrue(messages[0].endswith(
            'firmware update applied on node %s.' % self.node.uuid))
        # The reset, the LC jobs, what is awaited, then the boot.
        debug = [c[0][0] % c[0][1] for c in log_mock.debug.call_args_list
                 if self.node.uuid in c[0][0] % c[0][1]]
        self.assertTrue(debug[0].startswith(
            'Node %s has reset since it was rebooted' % self.node.uuid))
        self.assertIn('JID_123 finished', debug[1])
        self.assertIn('not verified yet', debug[2])
        self.assertEqual('Node %s reached BootProgress OSRunning after the '
                         'reboot to apply firmware.' % self.node.uuid,
                         debug[3])

    @mock.patch.object(redfish_fw, 'LOG', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_applied_task_gone_no_boot_progress(self, tm_mock, continue_mock,
                                                log_mock, get_system_mock):
        get_system_mock.return_value = self._system()
        tm_mock.side_effect = exception.RedfishResourceNotFound(error='gone')
        verify = self._verify(seconds_ago=601, before={'state': None})
        self._poll(verify)
        continue_mock.assert_called_once()
        messages = [c[0][0] % c[0][1]
                    for c in log_mock.warning.call_args_list]
        self.assertTrue(any('task is gone' in m for m in messages))
        self.assertIn('Node %s reports no BootProgress, so its boot after '
                      'the reboot to apply firmware cannot be confirmed '
                      'within 600 seconds. Continuing the firmware update '
                      'step without boot confirmation.'
                      % self.node.uuid, messages)

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_task_gone_from_monitor(self, tm_mock, continue_mock,
                                    get_system_mock):
        get_system_mock.return_value = self._system()
        tm_mock.return_value.get_task.side_effect = (
            sushy.exceptions.ResourceNotFoundError(
                'GET', '/redfish/v1/TaskService/Tasks/JID_123', mock.Mock()))
        self._poll(self._verify(seconds_ago=601, before={'state': None}))
        continue_mock.assert_called_once()

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_task_read_error_is_not_gone(self, tm_mock, continue_mock,
                                         get_system_mock):
        # Only a task the BMC no longer has counts as gone.
        get_system_mock.return_value = self._system()
        tm_mock.side_effect = exception.RedfishError(error='denied')
        verify = self._verify(before={'state': None})
        self._poll(verify)
        continue_mock.assert_not_called()
        self.assertEqual('its task could not be read', self.waiting)

    @mock.patch.object(redfish_fw.RedfishFirmware, '_continue_updates',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_waiting_for_reset(self, tm_mock, continue_mock, get_system_mock):
        tm_mock.return_value = self._task_monitor()
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OS_RUNNING)
        verify = self._verify()
        self._poll(verify)
        self.assertEqual('BootProgress is OSRunning, but the node has not '
                         'been seen to reset since the reboot',
                         self.waiting)

    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(manager_utils, 'notify_conductor_resume_clean',
                       autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, 'cache_firmware_components',
                       autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_validate_resources_stability', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_verified_last_update_resumes(self, tm_mock, validate_mock,
                                          cache_mock, resume_mock, power_mock,
                                          get_system_mock):
        tm_mock.return_value = self._task_monitor()
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OS_RUNNING)
        task = self._poll(self._verify(new_boot=True))
        # No second reboot: the update has been applied.
        power_mock.assert_not_called()
        # Only a BMC update needs the BMC validated.
        validate_mock.assert_not_called()
        resume_mock.assert_called_once_with(task)
        self.node.refresh()
        self.assertNotIn('redfish_fw_updates', self.node.driver_internal_info)

    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_execute_firmware_update',
                       autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_validate_resources_stability', autospec=True)
    @mock.patch.object(redfish_utils, 'get_task_monitor', autospec=True)
    def test_verified_update_starts_next(self, tm_mock, validate_mock,
                                         execute_mock, power_mock,
                                         get_system_mock):
        tm_mock.return_value = self._task_monitor()
        get_system_mock.return_value = self._system(
            sushy.BootProgressStates.OS_RUNNING)
        settings = self.settings + [{'component': 'bmc',
                                     'url': 'http://bmc/v2'}]
        self._poll(self._verify(new_boot=True), settings)
        power_mock.assert_not_called()
        validate_mock.assert_not_called()
        execute_mock.assert_called_once_with(
            self.firmware, mock.ANY, mock.sentinel.update_service,
            [{'component': 'bmc', 'url': 'http://bmc/v2',
              'version_before_update': None}])

    @mock.patch.object(redfish_fw.RedfishFirmware, '_reboot_to_apply',
                       autospec=True)
    def test_bios_task_starting_reboots_to_apply(self, reboot_mock,
                                                 get_system_mock):
        task_monitor = self._task_monitor(sushy.TASK_STATE_STARTING)
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.assertTrue(self.firmware._handle_bios_task_starting(
                task, task_monitor, self.settings, self.settings[0]))
            reboot_mock.assert_called_once_with(self.firmware, task,
                                                self.settings)

    @mock.patch.object(redfish_fw.RedfishFirmware, '_reboot_to_apply',
                       autospec=True)
    def test_bios_completed_early_reboots_to_apply(self, reboot_mock,
                                                   get_system_mock):
        sushy_task = self._task_monitor().get_task.return_value
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.firmware._handle_task_completion(
                task, sushy_task, [], mock.sentinel.update_service,
                self.settings, self.settings[0])
            reboot_mock.assert_called_once_with(self.firmware, task,
                                                self.settings)

    @mock.patch.object(redfish_fw.RedfishFirmware, '_reboot_to_apply',
                       autospec=True)
    def test_bios_task_gone_reboots_to_apply(self, reboot_mock,
                                             get_system_mock):
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.firmware._handle_bios_task_monitor_disappeared(
                task, task.node, self.settings[0],
                mock.sentinel.update_service, self.settings)
            reboot_mock.assert_called_once_with(self.firmware, task,
                                                self.settings)

    @mock.patch.object(redfish_fw.RedfishFirmware, '_reboot_to_apply',
                       autospec=True)
    def test_nic_starting_reboots_to_apply(self, reboot_mock,
                                           get_system_mock):
        settings = [{'component': 'nic:NIC.1', 'url': 'http://nic/v2',
                     'task_monitor': '/tasks/1',
                     'nic_starting_timestamp': (
                         timeutils.utcnow()
                         - datetime.timedelta(seconds=60)).isoformat()}]
        task_monitor = self._task_monitor(sushy.TASK_STATE_STARTING)
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.assertTrue(self.firmware._handle_nic_task_starting(
                task, task_monitor, settings, settings[0]))
            reboot_mock.assert_called_once_with(self.firmware, task,
                                                settings)

    def test_request_reboot_records_jid(self, get_system_mock):
        nic = {'component': 'nic:NIC.1', 'url': 'http://nic/v2',
               'task_monitor': '/redfish/v1/TaskMonitors/JID_1'}
        no_jid = {'component': 'nic:NIC.2', 'url': 'http://nic/v2',
                  'task_monitor': '/tasks/2'}
        self.firmware._request_reboot(self.node, nic)
        self.firmware._request_reboot(self.node, nic)
        self.firmware._request_reboot(self.node, no_jid)
        info = self.node.driver_internal_info
        self.assertTrue(info['firmware_reboot_requested'])
        self.assertEqual(['JID_1'], info['firmware_lc_jids'])

    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    def test_reboot_to_apply_keeps_deferred_jids(self, power_mock,
                                                 get_system_mock):
        # A NIC staged earlier in the step is applied by this reboot.
        get_system_mock.return_value = self._system()
        self.node.set_driver_internal_info('firmware_reboot_requested', True)
        self.node.set_driver_internal_info('firmware_lc_jids', ['JID_0'])
        self.node.save()
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.firmware._reboot_to_apply(task, self.settings)

            info = task.node.driver_internal_info
            self.assertEqual(['JID_0', 'JID_123'], info['firmware_lc_jids'])
            self.assertNotIn('firmware_reboot_requested', info)

    @mock.patch.object(redfish_fw.RedfishFirmware, '_reboot_to_apply',
                       autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_validate_resources_stability', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware,
                       '_get_current_bmc_version', autospec=True)
    @mock.patch.object(redfish_fw.RedfishFirmware, '_submit_simple_update',
                       autospec=True)
    def test_staged_nic_reboot_survives_next_component(
            self, submit_mock, version_mock, validate_mock, reboot_mock,
            get_system_mock):
        # [nic, bmc]: the NIC's reboot is requested before the BMC update,
        # and must still happen once the BMC update is complete.
        get_system_mock.return_value.managers = []
        version_mock.return_value = '1.0'
        settings = [
            {'component': 'nic:NIC.1', 'url': 'http://nic/v2',
             'task_monitor': '/redfish/v1/TaskMonitors/JID_1'},
            {'component': 'bmc', 'url': 'http://bmc/v2'},
        ]
        self.node.set_driver_internal_info('redfish_fw_updates', settings)
        # Set when the NIC update was submitted.
        deploy_utils.set_async_step_flags(self.node, reboot=False,
                                          polling=True)
        self.node.save()
        sushy_task = self._task_monitor().get_task.return_value
        with task_manager.acquire(self.context, self.node.uuid) as task:
            # The NIC update completes and needs a reboot to apply.
            self.firmware._handle_task_completion(
                task, sushy_task, [], mock.Mock(), settings, settings[0])
            reboot_mock.assert_not_called()
            self.assertEqual('bmc', settings[0]['component'])
            info = task.node.driver_internal_info
            self.assertTrue(info['firmware_reboot_requested'])
            self.assertEqual(['JID_1'], info['firmware_lc_jids'])

            # The BMC update completes without a version change, once the
            # poller has finished waiting for it.
            settings[0].pop('wait')
            settings[0].pop('wait_start_time')
            settings[0]['bmc_check_start_time'] = (
                timeutils.utcnow() - datetime.timedelta(hours=1)).isoformat()
            task.node.set_driver_internal_info(
                'bmc_fw_version_before_update', '1.0')
            self.firmware._handle_bmc_update_completion(
                task, mock.Mock(), settings, settings[0])
            reboot_mock.assert_called_once_with(self.firmware, task, settings)

    @mock.patch.object(redfish_fw.RedfishFirmware, '_execute_firmware_update',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_update_service', autospec=True)
    def test_update_clears_stale_requests(self, update_service_mock,
                                          execute_mock, get_system_mock):
        get_system_mock.return_value = self._system()
        self.node.set_driver_internal_info('firmware_reboot_requested', True)
        self.node.set_driver_internal_info('firmware_lc_jids', ['JID_0'])
        self.node.save()
        with task_manager.acquire(self.context, self.node.uuid) as task:
            task.driver.firmware.update(
                task, [{'component': 'bios', 'url': 'http://bios/v2'}])
            info = task.node.driver_internal_info
            self.assertNotIn('firmware_reboot_requested', info)
            self.assertNotIn('firmware_lc_jids', info)
