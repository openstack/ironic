# Copyright 2019 Red Hat, Inc.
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

import types
from unittest import mock

import sushy

from ironic.common import boot_devices
from ironic.common import exception
from ironic.common import states
from ironic.conductor import configdrive_utils
from ironic.conductor import task_manager
from ironic.conductor import utils as manager_utils
from ironic.drivers.modules import boot_mode_utils
from ironic.drivers.modules import deploy_utils
from ironic.drivers.modules import image_utils
from ironic.drivers.modules.redfish import boot as redfish_boot
from ironic.drivers.modules.redfish import utils as redfish_utils
from ironic.tests.unit.db import base as db_base
from ironic.tests.unit.db import utils as db_utils
from ironic.tests.unit.objects import utils as obj_utils
from ironic.tests.unit.stubs import make_fake_get_oem_extension_dell_manager

INFO_DICT = db_utils.get_test_redfish_info()


class RedfishVirtualMediaBootTestCase(db_base.DbTestCase):

    def setUp(self):
        super(RedfishVirtualMediaBootTestCase, self).setUp()
        self.config(enabled_hardware_types=['redfish'],
                    enabled_power_interfaces=['redfish'],
                    enabled_boot_interfaces=['redfish-virtual-media'],
                    enabled_management_interfaces=['redfish'],
                    enabled_inspect_interfaces=['redfish'],
                    enabled_bios_interfaces=['redfish'])
        self.node = obj_utils.create_test_node(
            self.context, driver='redfish', driver_info=INFO_DICT)

    @mock.patch.object(deploy_utils, 'get_boot_option', lambda node: 'ramdisk')
    def test_parse_driver_info_ramdisk(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info = {}
            task.node.automated_clean = False
            actual_driver_info = redfish_boot._parse_driver_info(task.node)
            self.assertEqual({'can_provide_config': False},
                             actual_driver_info)

    def test_parse_driver_info_deploy(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            actual_driver_info = redfish_boot._parse_driver_info(task.node)

            self.assertIn('kernel', actual_driver_info['deploy_kernel'])
            self.assertIn('ramdisk', actual_driver_info['deploy_ramdisk'])
            self.assertIn('bootloader', actual_driver_info['bootloader'])
            self.assertTrue(actual_driver_info['can_provide_config'])

    def test_parse_driver_info_iso(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info.update(
                {'deploy_iso': 'http://boot.iso'})

            actual_driver_info = redfish_boot._parse_driver_info(task.node)

            self.assertEqual('http://boot.iso',
                             actual_driver_info['deploy_iso'])
            self.assertFalse(actual_driver_info['can_provide_config'])

    def test_parse_driver_info_iso_deprecated(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info.update(
                {'redfish_deploy_iso': 'http://boot.iso'})

            actual_driver_info = redfish_boot._parse_driver_info(task.node)

            self.assertEqual('http://boot.iso',
                             actual_driver_info['deploy_iso'])
            self.assertFalse(actual_driver_info['can_provide_config'])

    def test_parse_driver_info_removable(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info.update(
                {'deploy_iso': 'http://boot.iso',
                 'config_via_removable': True}
            )

            actual_driver_info = redfish_boot._parse_driver_info(task.node)
            self.assertTrue(actual_driver_info['config_via_removable'])
            self.assertTrue(actual_driver_info['can_provide_config'])

    @mock.patch.object(redfish_boot.LOG, 'warning', autospec=True)
    def test_parse_driver_info_removable_deprecated(self, mock_log):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader',
                 'config_via_floppy': True}
            )

            actual_driver_info = redfish_boot._parse_driver_info(task.node)
            self.assertTrue(actual_driver_info['config_via_removable'])
            self.assertTrue(mock_log.called)

    def test_parse_driver_info_rescue(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.RESCUING
            task.node.driver_info.update(
                {'rescue_kernel': 'kernel',
                 'rescue_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            actual_driver_info = redfish_boot._parse_driver_info(task.node)

            self.assertIn('kernel', actual_driver_info['rescue_kernel'])
            self.assertIn('ramdisk', actual_driver_info['rescue_ramdisk'])
            self.assertIn('bootloader', actual_driver_info['bootloader'])

    def test_parse_driver_info_exc(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            self.assertRaises(exception.MissingParameterValue,
                              redfish_boot._parse_driver_info,
                              task.node)

    def _test_parse_driver_info_from_conf(self, mode='deploy', by_arch=False):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            if mode == 'rescue':
                task.node.provision_state = states.RESCUING

            if by_arch:
                ramdisk = 'glance://%s_ramdisk_uuid' % mode
                kernel = 'glance://%s_kernel_uuid' % mode

                config = {
                    '%s_ramdisk_by_arch' % mode: {'x86_64': ramdisk},
                    '%s_kernel_by_arch' % mode: {'x86_64': kernel}
                }
                expected = {
                    '%s_ramdisk' % mode: ramdisk,
                    '%s_kernel' % mode: kernel
                }
            else:
                expected = {
                    '%s_ramdisk' % mode: 'glance://%s_ramdisk_uuid' % mode,
                    '%s_kernel' % mode: 'glance://%s_kernel_uuid' % mode
                }
                config = expected

            self.config(group='conductor', **config)

            image_info = redfish_boot._parse_driver_info(task.node)

            for key, value in expected.items():
                self.assertEqual(value, image_info[key])

    def test_parse_driver_info_from_conf_deploy(self):
        self._test_parse_driver_info_from_conf()

    def test_parse_driver_info_from_conf_rescue(self):
        self._test_parse_driver_info_from_conf(mode='rescue')

    def test_parse_driver_info_from_conf_deploy_by_arch(self):
        self._test_parse_driver_info_from_conf(by_arch=True)

    def test_parse_driver_info_from_conf_rescue_by_arch(self):
        self._test_parse_driver_info_from_conf(mode='rescue', by_arch=True)

    def _test_parse_driver_info_mixed_source(self, mode='deploy',
                                             by_arch=False):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            if mode == 'rescue':
                task.node.provision_state = states.RESCUING

            if by_arch:
                kernel_config = {
                    '%s_kernel_by_arch' % mode: {
                        'x86': 'glance://%s_kernel_uuid' % mode
                    }
                }
            else:
                kernel_config = {
                    '%s_kernel' % mode: 'glance://%s_kernel_uuid' % mode
                }

            ramdisk_config = {
                '%s_ramdisk' % mode: 'glance://%s_ramdisk_uuid' % mode,
            }

            self.config(group='conductor', **kernel_config)

            task.node.driver_info.update(ramdisk_config)

            self.assertRaises(exception.MissingParameterValue,
                              redfish_boot._parse_driver_info, task.node)

    def test_parse_driver_info_mixed_source_deploy(self):
        self._test_parse_driver_info_mixed_source()

    def test_parse_driver_info_mixed_source_rescue(self):
        self._test_parse_driver_info_mixed_source(mode='rescue')

    def test_parse_driver_info_mixed_source_deploy_by_arch(self):
        self._test_parse_driver_info_mixed_source(by_arch=True)

    def test_parse_driver_info_mixed_source_rescue_by_arch(self):
        self._test_parse_driver_info_mixed_source(mode='rescue', by_arch=True)

    def _test_parse_driver_info_choose_by_arch(self, mode='deploy'):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            if mode == 'rescue':
                task.node.provision_state = states.RESCUING
            task.node.properties['cpu_arch'] = 'aarch64'
            wrong_ramdisk = 'glance://wrong_%s_ramdisk_uuid' % mode
            wrong_kernel = 'glance://wrong_%s_kernel_uuid' % mode
            ramdisk = 'glance://%s_ramdisk_uuid' % mode
            kernel = 'glance://%s_kernel_uuid' % mode

            config = {
                '%s_ramdisk_by_arch' % mode: {
                    'x86_64': wrong_ramdisk, 'aarch64': ramdisk},
                '%s_kernel_by_arch' % mode: {
                    'x86_64': wrong_kernel, 'aarch64': kernel}
            }
            expected = {
                '%s_ramdisk' % mode: ramdisk,
                '%s_kernel' % mode: kernel
            }

            self.config(group='conductor', **config)

            image_info = redfish_boot._parse_driver_info(task.node)

            for key, value in expected.items():
                self.assertEqual(value, image_info[key])

    def test_parse_driver_info_choose_by_arch_deploy(self):
        self._test_parse_driver_info_choose_by_arch()

    def test_parse_driver_info_choose_by_arch_rescue(self):
        self._test_parse_driver_info_choose_by_arch(mode='rescue')

    def _test_parse_driver_info_choose_by_hierarchy(self, mode='deploy',
                                                    set_dinfo=False):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            ramdisk = 'glance://def_%s_ramdisk_uuid' % mode
            kernel = 'glance://def_%s_kernel_uuid' % mode
            dinfo_ramdisk = 'glance://di_%s_ramdisk_uuid' % mode
            dinfo_kernel = 'glance://di_%s_kernel_uuid' % mode
            ramdisk_by_arch = 'glance://%s_ramdisk_by_arch_uuid' % mode
            kernel_by_arch = 'glance://%s_kernel_by_arch_uuid' % mode

            if mode == 'rescue':
                task.node.provision_state = states.RESCUING

            if set_dinfo:
                expected = {
                    '%s_kernel' % mode: dinfo_kernel,
                    '%s_ramdisk' % mode: dinfo_ramdisk
                }
                task.node.driver_info.update(expected)
            else:
                expected = {
                    '%s_ramdisk' % mode: ramdisk,
                    '%s_kernel' % mode: kernel
                }

            config = {
                '%s_kernel_by_arch' % mode: {
                    'x86_64': kernel_by_arch},
                '%s_ramdisk_by_arch' % mode: {
                    'x86_64': ramdisk_by_arch},
                '%s_kernel' % mode: kernel,
                '%s_ramdisk' % mode: ramdisk,
            }

            self.config(group='conductor', **config)

            image_info = redfish_boot._parse_driver_info(task.node)

            for key, value in expected.items():
                self.assertEqual(value, image_info[key])

    def test_parse_driver_info_choose_by_hierarchy_deploy(self):
        """Test to ensure driver_info will override by_arch and defaults."""
        self._test_parse_driver_info_choose_by_hierarchy(set_dinfo=True)

    def test_parse_driver_info_choose_by_hierarchy_rescue(self):
        """Test to ensure driver_info will override in rescue."""
        self._test_parse_driver_info_choose_by_hierarchy(mode='rescue',
                                                         set_dinfo=True)

    def test_parse_driver_info_mismatched_override(self):
        """This test validates partial rd/kernel overrides are ignored"""
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:

            task.node.driver_info.update(
                {'deploy_kernel': 'glance://ignoreme'}
            )

            expected = {
                'deploy_kernel': 'glance://defaultkernel',
                'deploy_ramdisk': 'glance://defaultramdisk'
            }

            config = {
                'deploy_ramdisk_by_arch': {
                    'x86_64': 'glance://ignoremetoo'},
                'deploy_kernel': 'glance://defaultkernel',
                'deploy_ramdisk': 'glance://defaultramdisk'
            }

            self.config(group='conductor', **config)

            image_info = redfish_boot._parse_driver_info(task.node)

            for key, value in expected.items():
                self.assertEqual(value, image_info[key])

    def test_parse_deploy_info(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            task.node.instance_info.update(
                {'image_source': 'http://boot/iso',
                 'kernel': 'http://kernel/img',
                 'ramdisk': 'http://ramdisk/img'})

            actual_instance_info = redfish_boot._parse_deploy_info(task.node)

            self.assertEqual(
                'http://boot/iso', actual_instance_info['image_source'])
            self.assertEqual(
                'http://kernel/img', actual_instance_info['kernel'])
            self.assertEqual(
                'http://ramdisk/img', actual_instance_info['ramdisk'])

    def test_parse_deploy_info_exc(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            self.assertRaises(exception.MissingParameterValue,
                              redfish_boot._parse_deploy_info,
                              task.node)

    @mock.patch.object(redfish_utils, 'parse_driver_info', autospec=True)
    def test_validate_local(self, mock_parse_driver_info):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.instance_info = {}

            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            task.driver.boot.validate(task)

    @mock.patch.object(deploy_utils, 'get_boot_option', lambda node: 'ramdisk')
    @mock.patch.object(redfish_utils, 'parse_driver_info', autospec=True)
    @mock.patch.object(deploy_utils, 'validate_image_properties',
                       autospec=True)
    def test_validate_kernel_ramdisk(self, mock_validate_image_properties,
                                     mock_parse_driver_info):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.instance_info.update(
                {'kernel': 'kernel',
                 'ramdisk': 'ramdisk',
                 'image_source': 'http://image/source'}
            )

            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            task.driver.boot.validate(task)

            mock_validate_image_properties.assert_called_once_with(
                task, mock.ANY)

    @mock.patch.object(deploy_utils, 'get_boot_option', lambda node: 'ramdisk')
    @mock.patch.object(redfish_utils, 'parse_driver_info', autospec=True)
    @mock.patch.object(deploy_utils, 'validate_image_properties',
                       autospec=True)
    def test_validate_boot_iso(self, mock_validate_image_properties,
                               mock_parse_driver_info):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.instance_info.update(
                {'boot_iso': 'http://localhost/file.iso'}
            )

            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            task.driver.boot.validate(task)

            mock_validate_image_properties.assert_called_once_with(
                task, mock.ANY)

    @mock.patch.object(redfish_utils, 'parse_driver_info', autospec=True)
    @mock.patch.object(deploy_utils, 'validate_image_properties',
                       autospec=True)
    def test_validate_correct_vendor(self, mock_validate_image_properties,
                                     mock_parse_driver_info):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.instance_info.update(
                {'kernel': 'kernel',
                 'ramdisk': 'ramdisk',
                 'image_source': 'http://image/source'}
            )

            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            task.node.properties['vendor'] = "Ironic Co."

            task.driver.boot.validate(task)

    def test__validate_vendor_incompatible_with_idrac(self):
        get_oem_extension = make_fake_get_oem_extension_dell_manager(9)
        managers = [mock.Mock(firmware_version='5.10.30.00',
                              manager_type=sushy.MANAGER_TYPE_BMC,
                              get_oem_extension=get_oem_extension)]
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.instance_info.update(
                {'kernel': 'kernel',
                 'ramdisk': 'ramdisk',
                 'image_source': 'http://image/source'}
            )

            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            task.node.properties['vendor'] = "Dell Inc."

            self.assertRaisesRegex(
                exception.InvalidParameterValue, "iDRAC9",
                task.driver.boot._validate_vendor, task, managers)

    def test__validate_vendor_compatible_with_idrac9_v6(self):
        get_oem_extension = make_fake_get_oem_extension_dell_manager(9)
        managers = [mock.Mock(firmware_version='6.00.00.00',
                              manager_type=sushy.MANAGER_TYPE_BMC,
                              get_oem_extension=get_oem_extension)]
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.instance_info.update(
                {'kernel': 'kernel',
                 'ramdisk': 'ramdisk',
                 'image_source': 'http://image/source'}
            )

            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            task.node.properties['vendor'] = "Dell Inc."

            task.driver.boot._validate_vendor(task, managers)

    def test__validate_vendor_compatible_with_idrac9_v7(self):
        get_oem_extension = make_fake_get_oem_extension_dell_manager(9)
        managers = [mock.Mock(firmware_version='7.00.00.00',
                              manager_type=sushy.MANAGER_TYPE_BMC,
                              get_oem_extension=get_oem_extension)]
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.instance_info.update(
                {'kernel': 'kernel',
                 'ramdisk': 'ramdisk',
                 'image_source': 'http://image/source'}
            )

            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            task.node.properties['vendor'] = "Dell Inc."

            task.driver.boot._validate_vendor(task, managers)

    def test__validate_vendor_compatible_with_idrac10(self):
        get_oem_extension = make_fake_get_oem_extension_dell_manager(10)
        managers = [mock.Mock(firmware_version='5.10.30.00',
                              manager_type=sushy.MANAGER_TYPE_BMC,
                              get_oem_extension=get_oem_extension)]
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.instance_info.update(
                {'kernel': 'kernel',
                 'ramdisk': 'ramdisk',
                 'image_source': 'http://image/source'}
            )

            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            task.node.properties['vendor'] = "Dell Inc."

            task.driver.boot._validate_vendor(task, managers)

    @mock.patch.object(redfish_utils, 'parse_driver_info', autospec=True)
    @mock.patch.object(deploy_utils, 'validate_image_properties',
                       autospec=True)
    def test_validate_missing(self, mock_validate_image_properties,
                              mock_parse_driver_info):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            self.assertRaises(exception.MissingParameterValue,
                              task.driver.boot.validate, task)

    @mock.patch.object(redfish_utils, 'parse_driver_info', autospec=True)
    def test_validate_inspection(self, mock_parse_driver_info):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            task.driver.boot.validate_inspection(task)

            mock_parse_driver_info.assert_called_once_with(task.node)

    @mock.patch.object(redfish_utils, 'parse_driver_info', autospec=True)
    def test_validate_inspection_missing(self, mock_parse_driver_info):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            self.assertRaises(exception.MissingParameterValue,
                              task.driver.boot.validate_inspection, task)

    @mock.patch.object(redfish_boot.RedfishVirtualMediaBoot,
                       '_validate_vendor', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(image_utils, 'prepare_deploy_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_select_transport_protocol',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_detect_supported_transport_protocols',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_parse_driver_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_power_action',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_ramdisk_with_params(
            self, mock_system, mock_boot_mode_utils, mock_node_power_action,
            mock__parse_driver_info, mock_detect_protocols,
            mock_select_protocol, mock__insert_vmedia, mock__eject_vmedia,
            mock_prepare_deploy_iso, mock_node_set_boot_device,
            mock_validate_vendor):

        managers = mock_system.return_value.managers
        mock_detect_protocols.return_value = ['HTTP', 'HTTPS']
        mock_select_protocol.return_value = 'HTTPS'
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.provision_state = states.DEPLOYING
            driver_info = task.node.driver_info
            driver_info['vmedia_transport_protocol'] = 'HTTPS'
            task.node.driver_info = driver_info

            mock__parse_driver_info.return_value = {}
            mock_prepare_deploy_iso.return_value = 'image-url'

            task.driver.boot.prepare_ramdisk(task, {})

            mock_validate_vendor.assert_called_once_with(
                task.driver.boot, task, managers
            )

            mock_node_power_action.assert_called_once_with(
                task, states.POWER_OFF)

            mock__eject_vmedia.assert_called_once_with(
                task, managers, sushy.VIRTUAL_MEDIA_CD)

            mock__insert_vmedia.assert_called_once_with(
                task, managers, 'image-url', sushy.VIRTUAL_MEDIA_CD,
                username=None, password=None, transfer_protocol='HTTPS')

            token = task.node.driver_internal_info['agent_secret_token']
            self.assertTrue(token)

            expected_params = {
                'ipa-agent-token': token,
                'ipa-debug': '1',
                'boot_method': 'vmedia',
            }

            mock_prepare_deploy_iso.assert_called_once_with(
                task, expected_params, 'deploy', {})

            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.CDROM, False)

            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)

            self.assertTrue(task.node.driver_internal_info[
                'agent_secret_token_pregenerated'])

    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(image_utils, 'prepare_deploy_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_select_transport_protocol',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_detect_supported_transport_protocols',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_parse_driver_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_power_action',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_ramdisk_no_debug(
            self, mock_system, mock_boot_mode_utils, mock_node_power_action,
            mock__parse_driver_info, mock_detect_protocols,
            mock_select_protocol, mock__insert_vmedia, mock__eject_vmedia,
            mock_prepare_deploy_iso, mock_node_set_boot_device):
        self.config(debug=False)
        managers = mock_system.return_value.managers
        mock_detect_protocols.return_value = ['HTTP']
        mock_select_protocol.return_value = 'HTTP'
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING

            mock__parse_driver_info.return_value = {}
            mock_prepare_deploy_iso.return_value = 'image-url'

            task.driver.boot.prepare_ramdisk(task, {})

            mock_node_power_action.assert_called_once_with(
                task, states.POWER_OFF)

            mock__eject_vmedia.assert_called_once_with(
                task, managers, sushy.VIRTUAL_MEDIA_CD)

            mock__insert_vmedia.assert_called_once_with(
                task, managers, 'image-url', sushy.VIRTUAL_MEDIA_CD,
                username=None, password=None)

            expected_params = {
                'ipa-agent-token': mock.ANY,
                'boot_method': 'vmedia',
            }

            mock_prepare_deploy_iso.assert_called_once_with(
                task, expected_params, 'deploy', {})

            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.CDROM, False)

            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)

    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(image_utils, 'prepare_floppy_image', autospec=True)
    @mock.patch.object(image_utils, 'prepare_deploy_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_has_vmedia_device', autospec=True)
    @mock.patch.object(redfish_boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_select_transport_protocol',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_detect_supported_transport_protocols',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_parse_driver_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_power_action',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_ramdisk_with_floppy(
            self, mock_system, mock_boot_mode_utils, mock_node_power_action,
            mock__parse_driver_info, mock_detect_protocols,
            mock_select_protocol, mock__insert_vmedia, mock__eject_vmedia,
            mock__has_vmedia_device, mock_prepare_deploy_iso,
            mock_prepare_floppy_image, mock_node_set_boot_device):
        system = mock_system.return_value
        managers = mock_system.return_value.managers
        mock_detect_protocols.return_value = ['HTTP']
        mock_select_protocol.return_value = 'HTTP'
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.provision_state = states.DEPLOYING

            d_info = {
                'config_via_removable': True
            }

            mock__parse_driver_info.return_value = d_info

            mock__has_vmedia_device.return_value = sushy.VIRTUAL_MEDIA_FLOPPY
            mock_prepare_floppy_image.return_value = 'floppy-image-url'
            mock_prepare_deploy_iso.return_value = 'cd-image-url'

            task.driver.boot.prepare_ramdisk(task, {})

            mock_node_power_action.assert_called_once_with(
                task, states.POWER_OFF)

            mock__has_vmedia_device.assert_called_once_with(
                managers,
                [sushy.VIRTUAL_MEDIA_USBSTICK, sushy.VIRTUAL_MEDIA_FLOPPY],
                system=system)

            eject_calls = [
                mock.call(task, managers, dev)
                for dev in (sushy.VIRTUAL_MEDIA_FLOPPY,
                            sushy.VIRTUAL_MEDIA_CD)
            ]

            mock__eject_vmedia.assert_has_calls(eject_calls)

            insert_calls = [
                mock.call(task, managers, 'floppy-image-url',
                          sushy.VIRTUAL_MEDIA_FLOPPY),
                mock.call(task, managers, 'cd-image-url',
                          sushy.VIRTUAL_MEDIA_CD,
                          username=None, password=None),
            ]

            mock__insert_vmedia.assert_has_calls(insert_calls)

            expected_params = {
                'boot_method': 'vmedia',
                'ipa-debug': '1',
                'ipa-agent-token': mock.ANY,
            }

            mock_prepare_deploy_iso.assert_called_once_with(
                task, expected_params, 'deploy', d_info)

            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.CDROM, False)

            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)

    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(image_utils, 'prepare_floppy_image', autospec=True)
    @mock.patch.object(image_utils, 'prepare_deploy_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_has_vmedia_device', autospec=True)
    @mock.patch.object(redfish_boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_select_transport_protocol',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_detect_supported_transport_protocols',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_parse_driver_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_power_action',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_ramdisk_with_usb(
            self, mock_system, mock_boot_mode_utils, mock_node_power_action,
            mock__parse_driver_info, mock_detect_protocols,
            mock_select_protocol, mock__insert_vmedia, mock__eject_vmedia,
            mock__has_vmedia_device, mock_prepare_deploy_iso,
            mock_prepare_floppy_image, mock_node_set_boot_device):
        system = mock_system.return_value
        managers = mock_system.return_value.managers
        mock_detect_protocols.return_value = ['HTTP']
        mock_select_protocol.return_value = 'HTTP'
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.provision_state = states.DEPLOYING

            d_info = {
                'config_via_removable': True
            }

            mock__parse_driver_info.return_value = d_info

            mock__has_vmedia_device.return_value = sushy.VIRTUAL_MEDIA_USBSTICK
            mock_prepare_floppy_image.return_value = 'floppy-image-url'
            mock_prepare_deploy_iso.return_value = 'cd-image-url'

            task.driver.boot.prepare_ramdisk(task, {})

            mock_node_power_action.assert_called_once_with(
                task, states.POWER_OFF)

            mock__has_vmedia_device.assert_called_once_with(
                managers,
                [sushy.VIRTUAL_MEDIA_USBSTICK, sushy.VIRTUAL_MEDIA_FLOPPY],
                system=system)

            eject_calls = [
                mock.call(task, managers, dev)
                for dev in (sushy.VIRTUAL_MEDIA_USBSTICK,
                            sushy.VIRTUAL_MEDIA_CD)
            ]

            mock__eject_vmedia.assert_has_calls(eject_calls)

            insert_calls = [
                mock.call(task, managers, 'floppy-image-url',
                          sushy.VIRTUAL_MEDIA_USBSTICK),
                mock.call(task, managers, 'cd-image-url',
                          sushy.VIRTUAL_MEDIA_CD,
                          username=None, password=None),
            ]

            mock__insert_vmedia.assert_has_calls(insert_calls)

            expected_params = {
                'boot_method': 'vmedia',
                'ipa-debug': '1',
                'ipa-agent-token': mock.ANY,
            }

            mock_prepare_deploy_iso.assert_called_once_with(
                task, expected_params, 'deploy', d_info)

            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.CDROM, False)

            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)

    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(image_utils, 'prepare_deploy_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_select_transport_protocol',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_detect_supported_transport_protocols',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_parse_driver_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_power_action',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_ramdisk_no_config(
            self, mock_system, mock_boot_mode_utils, mock_node_power_action,
            mock__parse_driver_info, mock_detect_protocols,
            mock_select_protocol, mock__insert_vmedia, mock__eject_vmedia,
            mock_prepare_deploy_iso, mock_node_set_boot_device):

        managers = mock_system.return_value.managers
        mock_detect_protocols.return_value = ['HTTP']
        mock_select_protocol.return_value = 'HTTP'
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.provision_state = states.DEPLOYING

            mock__parse_driver_info.return_value = {
                'can_provide_config': False}
            mock_prepare_deploy_iso.return_value = 'image-url'

            task.driver.boot.prepare_ramdisk(task, {})

            mock_node_power_action.assert_called_once_with(
                task, states.POWER_OFF)

            mock__eject_vmedia.assert_called_once_with(
                task, managers, sushy.VIRTUAL_MEDIA_CD)

            mock__insert_vmedia.assert_called_once_with(
                task, managers, 'image-url', sushy.VIRTUAL_MEDIA_CD,
                username=None, password=None)

            expected_params = {
                'ipa-debug': '1',
                'boot_method': 'vmedia',
            }

            mock_prepare_deploy_iso.assert_called_once_with(
                task, expected_params, 'deploy', {})

            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.CDROM, False)

            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)

            self.assertNotIn('agent_secret_token',
                             task.node.driver_internal_info)
            self.assertNotIn('agent_secret_token_pregenerated',
                             task.node.driver_internal_info)

    @mock.patch.object(manager_utils, 'is_fast_track', lambda task: True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(image_utils, 'prepare_deploy_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_has_vmedia_device', autospec=True)
    @mock.patch.object(redfish_boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_select_transport_protocol',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_detect_supported_transport_protocols',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_parse_driver_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_power_action',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_ramdisk_fast_track(
            self, mock_system, mock_boot_mode_utils, mock_node_power_action,
            mock__parse_driver_info, mock_detect_protocols,
            mock_select_protocol, mock__insert_vmedia, mock__eject_vmedia,
            mock__has_vmedia_device,
            mock_prepare_deploy_iso, mock_node_set_boot_device):
        system = mock_system.return_value
        managers = mock_system.return_value.managers
        mock_detect_protocols.return_value = ['HTTP']
        mock_select_protocol.return_value = 'HTTP'
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.provision_state = states.DEPLOYING
            mock__has_vmedia_device.return_value = sushy.VIRTUAL_MEDIA_CD

            task.driver.boot.prepare_ramdisk(task, {})

            mock__has_vmedia_device.assert_called_once_with(
                managers, sushy.VIRTUAL_MEDIA_CD, inserted=True,
                system=system)

            mock_node_power_action.assert_not_called()
            mock__eject_vmedia.assert_not_called()
            mock__insert_vmedia.assert_not_called()
            mock_prepare_deploy_iso.assert_not_called()
            mock_node_set_boot_device.assert_not_called()
            mock_boot_mode_utils.sync_boot_mode.assert_not_called()

    @mock.patch.object(manager_utils, 'is_fast_track', lambda task: True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(image_utils, 'prepare_deploy_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_has_vmedia_device', autospec=True)
    @mock.patch.object(redfish_boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_select_transport_protocol',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_detect_supported_transport_protocols',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_parse_driver_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_power_action',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_ramdisk_fast_track_impossible(
            self, mock_system, mock_boot_mode_utils, mock_node_power_action,
            mock__parse_driver_info, mock_detect_protocols,
            mock_select_protocol, mock__insert_vmedia, mock__eject_vmedia,
            mock__has_vmedia_device,
            mock_prepare_deploy_iso, mock_node_set_boot_device):
        system = mock_system.return_value
        managers = mock_system.return_value.managers
        mock_detect_protocols.return_value = ['HTTP']
        mock_select_protocol.return_value = 'HTTP'
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.provision_state = states.DEPLOYING
            mock__has_vmedia_device.return_value = False

            mock__parse_driver_info.return_value = {}
            mock_prepare_deploy_iso.return_value = 'image-url'

            task.driver.boot.prepare_ramdisk(task, {})

            mock__has_vmedia_device.assert_called_once_with(
                managers, sushy.VIRTUAL_MEDIA_CD, inserted=True,
                system=system)

            mock_node_power_action.assert_called_once_with(
                task, states.POWER_OFF)

            mock__eject_vmedia.assert_called_once_with(
                task, managers, sushy.VIRTUAL_MEDIA_CD)

            mock__insert_vmedia.assert_called_once_with(
                task, managers, 'image-url', sushy.VIRTUAL_MEDIA_CD,
                username=None, password=None)

            token = task.node.driver_internal_info['agent_secret_token']
            self.assertTrue(token)

            expected_params = {
                'ipa-agent-token': token,
                'ipa-debug': '1',
                'boot_method': 'vmedia',
            }

            mock_prepare_deploy_iso.assert_called_once_with(
                task, expected_params, 'deploy', {})

            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.CDROM, False)

            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)

            self.assertTrue(task.node.driver_internal_info[
                'agent_secret_token_pregenerated'])

    @mock.patch.object(redfish_boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_floppy_image', autospec=True)
    @mock.patch.object(redfish_boot, '_parse_driver_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_power_action',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_clean_up_ramdisk(
            self, mock_system, mock_node_power_action, mock__parse_driver_info,
            mock_cleanup_floppy_image, mock_cleanup_iso_image,
            mock__eject_vmedia):

        managers = mock_system.return_value.managers
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING
            task.node.driver_info['config_via_removable'] = True

            task.driver.boot.clean_up_ramdisk(task)

            mock_node_power_action.assert_called_once_with(
                task, states.POWER_OFF)
            mock_cleanup_iso_image.assert_called_once_with(task)

            mock_cleanup_floppy_image.assert_called_once_with(task)

            eject_calls = [
                mock.call(task, managers, sushy.VIRTUAL_MEDIA_CD),
                mock.call(task, managers, sushy.VIRTUAL_MEDIA_USBSTICK),
                mock.call(task, managers, sushy.VIRTUAL_MEDIA_FLOPPY)
            ]

            mock__eject_vmedia.assert_has_calls(eject_calls)

    @mock.patch.object(redfish_boot.RedfishVirtualMediaBoot,
                       '_eject_all', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_power_action',
                       autospec=True)
    def test_clean_up_ramdisk_powers_off_before_eject(
            self, mock_node_power_action, mock_eject_all):
        call_order = []
        mock_node_power_action.side_effect = (
            lambda *args, **kwargs: call_order.append('power_off'))
        mock_eject_all.side_effect = (
            lambda *args, **kwargs: call_order.append('eject'))

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING

            task.driver.boot.clean_up_ramdisk(task)

            mock_node_power_action.assert_called_once_with(
                task, states.POWER_OFF)
            mock_eject_all.assert_called_once_with(task.driver.boot, task)
            self.assertEqual(['power_off', 'eject'], call_order)

    @mock.patch.object(redfish_boot.RedfishVirtualMediaBoot,
                       '_validate_vendor', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(image_utils, 'prepare_deploy_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_select_transport_protocol',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_detect_supported_transport_protocols',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_parse_driver_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_power_action',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_ramdisk_disable_power_off(
            self, mock_system, mock_boot_mode_utils, mock_node_power_action,
            mock__parse_driver_info, mock_detect_protocols,
            mock_select_protocol, mock__insert_vmedia, mock__eject_vmedia,
            mock_prepare_deploy_iso, mock_node_set_boot_device,
            mock_validate_vendor):

        managers = mock_system.return_value.managers
        mock_detect_protocols.return_value = ['HTTP', 'HTTPS']
        mock_select_protocol.return_value = 'HTTPS'
        self.node.disable_power_off = True
        self.node.save()
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.provision_state = states.DEPLOYING

            mock__parse_driver_info.return_value = {}
            mock_prepare_deploy_iso.return_value = 'image-url'

            task.driver.boot.prepare_ramdisk(task, {})

            # The node must not be powered off, the caller reboots it.
            mock_node_power_action.assert_not_called()

            mock__eject_vmedia.assert_called_once_with(
                task, managers, sushy.VIRTUAL_MEDIA_CD)
            mock__insert_vmedia.assert_called_once_with(
                task, managers, 'image-url', sushy.VIRTUAL_MEDIA_CD,
                username=None, password=None)
            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.CDROM, False)
            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)

    @mock.patch.object(redfish_boot.RedfishVirtualMediaBoot,
                       '_eject_all', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_power_action',
                       autospec=True)
    def test_clean_up_ramdisk_disable_power_off(
            self, mock_node_power_action, mock_eject_all):
        self.node.disable_power_off = True
        self.node.save()
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING

            task.driver.boot.clean_up_ramdisk(task)

            mock_node_power_action.assert_not_called()
            mock_eject_all.assert_called_once_with(task.driver.boot, task)

    @mock.patch.object(redfish_boot.RedfishVirtualMediaBoot,
                       '_eject_all', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_select_transport_protocol',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_detect_supported_transport_protocols',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_parse_deploy_info', autospec=True)
    @mock.patch.object(redfish_boot, 'manager_utils', autospec=True)
    @mock.patch.object(redfish_boot, 'deploy_utils', autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_instance_normal_boot(
            self, mock_system, mock_boot_mode_utils, mock_deploy_utils,
            mock_manager_utils, mock__parse_deploy_info,
            mock_detect_protocols, mock_select_protocol,
            mock__insert_vmedia, mock__eject_vmedia,
            mock_prepare_boot_iso, mock_clean_up_instance):

        managers = mock_system.return_value.managers
        mock_detect_protocols.return_value = ['HTTP']
        mock_select_protocol.return_value = 'HTTP'
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING
            d_i_info = task.node.driver_internal_info
            d_i_info['root_uuid_or_disk_id'] = self.node.uuid
            task.node.driver_internal_info = d_i_info

            mock_deploy_utils.get_boot_option.return_value = 'net'

            d_info = {
                'deploy_kernel': 'kernel',
                'deploy_ramdisk': 'ramdisk',
                'bootloader': 'bootloader'
            }

            mock__parse_deploy_info.return_value = d_info

            mock_prepare_boot_iso.return_value = 'image-url'

            task.driver.boot.prepare_instance(task)

            expected_params = {
                'root_uuid': self.node.uuid
            }

            mock_prepare_boot_iso.assert_called_once_with(
                task, d_info, **expected_params)

            mock__eject_vmedia.assert_called_once_with(
                task, managers, sushy.VIRTUAL_MEDIA_CD)

            mock__insert_vmedia.assert_called_once_with(
                task, managers, 'image-url', sushy.VIRTUAL_MEDIA_CD,
                username=None, password=None)

            mock_manager_utils.node_set_boot_device.assert_called_once_with(
                task, boot_devices.CDROM, persistent=True)

            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)
            csb = mock_boot_mode_utils.configure_secure_boot_if_needed
            csb.assert_called_once_with(task)

    @mock.patch.object(redfish_boot.RedfishVirtualMediaBoot,
                       '_eject_all', autospec=True)
    @mock.patch.object(image_utils, 'prepare_configdrive_image', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_select_transport_protocol',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_detect_supported_transport_protocols',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_parse_deploy_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'deploy_utils', autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_instance_ramdisk_boot(
            self, mock_system, mock_boot_mode_utils, mock_deploy_utils,
            mock_node_set_boot_device, mock__parse_deploy_info,
            mock_detect_protocols, mock_select_protocol,
            mock__insert_vmedia, mock__eject_vmedia, mock_prepare_boot_iso,
            mock_prepare_disk, mock_clean_up_instance):

        configdrive = 'Y29udGVudA=='
        managers = mock_system.return_value.managers
        mock_detect_protocols.return_value = ['HTTP']
        mock_select_protocol.return_value = 'HTTP'
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING
            d_i_info = task.node.driver_internal_info
            d_i_info['root_uuid_or_disk_id'] = self.node.uuid
            task.node.driver_internal_info = d_i_info
            i_info = task.node.instance_info
            i_info['configdrive'] = configdrive
            task.node.instance_info = i_info

            mock_deploy_utils.get_boot_option.return_value = 'ramdisk'

            d_info = {
                'deploy_kernel': 'kernel',
                'deploy_ramdisk': 'ramdisk',
                'bootloader': 'bootloader'
            }
            mock__parse_deploy_info.return_value = d_info

            mock_prepare_boot_iso.return_value = 'image-url'
            mock_prepare_disk.return_value = 'cd-url'

            task.driver.boot.prepare_instance(task)

            mock_clean_up_instance.assert_called_once_with(mock.ANY, task)

            mock_prepare_boot_iso.assert_called_once_with(task, d_info)
            mock_prepare_disk.assert_called_once_with(task, configdrive)

            mock__eject_vmedia.assert_has_calls([
                mock.call(task, managers, sushy.VIRTUAL_MEDIA_CD),
                mock.call(task, managers, sushy.VIRTUAL_MEDIA_USBSTICK),
            ])

            mock__insert_vmedia.assert_has_calls([
                mock.call(task, managers,
                          'image-url', sushy.VIRTUAL_MEDIA_CD,
                          username=None, password=None),
                mock.call(task, managers,
                          'cd-url', sushy.VIRTUAL_MEDIA_USBSTICK),
            ])

            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.CDROM, persistent=True)

            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)

    @mock.patch.object(redfish_boot.RedfishVirtualMediaBoot,
                       '_eject_all', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_select_transport_protocol',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_detect_supported_transport_protocols',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_parse_deploy_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'deploy_utils', autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_instance_ramdisk_boot_iso(
            self, mock_system, mock_boot_mode_utils, mock_deploy_utils,
            mock_node_set_boot_device, mock__parse_deploy_info,
            mock_detect_protocols, mock_select_protocol,
            mock__insert_vmedia, mock__eject_vmedia, mock_prepare_boot_iso,
            mock_clean_up_instance):

        managers = mock_system.return_value.managers
        mock_detect_protocols.return_value = ['HTTP']
        mock_select_protocol.return_value = 'HTTP'
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING
            d_i_info = task.node.driver_internal_info
            d_i_info['root_uuid_or_disk_id'] = self.node.uuid
            task.node.driver_internal_info = d_i_info
            i_info = task.node.instance_info
            i_info['configdrive'] = None
            task.node.instance_info = i_info

            mock_deploy_utils.get_boot_option.return_value = 'ramdisk'

            d_info = {
                'deploy_kernel': 'kernel',
                'deploy_ramdisk': 'ramdisk',
                'bootloader': 'bootloader'
            }

            mock__parse_deploy_info.return_value = d_info
            mock_prepare_boot_iso.return_value = 'image-url'

            task.driver.boot.prepare_instance(task)

            mock_prepare_boot_iso.assert_called_once_with(task, d_info)

            mock__eject_vmedia.assert_called_once_with(
                task, managers, sushy.VIRTUAL_MEDIA_CD)

            mock__insert_vmedia.assert_called_once_with(
                task, managers, 'image-url', sushy.VIRTUAL_MEDIA_CD,
                username=None, password=None)

            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.CDROM, persistent=True)

            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)

    @mock.patch.object(redfish_boot.RedfishVirtualMediaBoot,
                       '_eject_all', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_parse_deploy_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'deploy_utils', autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_instance_ramdisk_boot_iso_boot(
            self, mock_system, mock_boot_mode_utils, mock_deploy_utils,
            mock_node_set_boot_device, mock__parse_deploy_info,
            mock__insert_vmedia, mock__eject_vmedia, mock_prepare_boot_iso,
            mock_clean_up_instance):

        managers = mock_system.return_value.managers
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING
            i_info = task.node.instance_info
            i_info['boot_iso'] = "super-magic"
            del i_info['configdrive']
            task.node.instance_info = i_info
            mock_deploy_utils.get_boot_option.return_value = 'ramdisk'
            mock__parse_deploy_info.return_value = {}

            mock_prepare_boot_iso.return_value = 'image-url'

            task.driver.boot.prepare_instance(task)

            mock_prepare_boot_iso.assert_called_once_with(task, {})

            mock__eject_vmedia.assert_called_once_with(
                task, managers, sushy.VIRTUAL_MEDIA_CD)

            mock__insert_vmedia.assert_called_once_with(
                task, managers, 'image-url', sushy.VIRTUAL_MEDIA_CD,
                username=None, password=None)

            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.CDROM, persistent=True)

            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)

    @mock.patch.object(configdrive_utils, 'build_configdrive',
                       autospec=True)
    @mock.patch.object(redfish_boot.RedfishVirtualMediaBoot,
                       '_eject_all', autospec=True)
    @mock.patch.object(image_utils, 'prepare_configdrive_image', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(redfish_boot, '_parse_deploy_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'deploy_utils', autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_instance_ramdisk_boot_render_configdrive(
            self, mock_system, mock_boot_mode_utils, mock_deploy_utils,
            mock_node_set_boot_device, mock__parse_deploy_info,
            mock__insert_vmedia, mock__eject_vmedia, mock_prepare_boot_iso,
            mock_prepare_disk, mock_clean_up_instance, mock_build_configdrive):

        configdrive = 'Y29udGVudA=='
        managers = mock_system.return_value.managers
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING
            d_i_info = task.node.driver_internal_info
            d_i_info['root_uuid_or_disk_id'] = self.node.uuid
            task.node.driver_internal_info = d_i_info
            i_info = task.node.instance_info
            i_info['configdrive'] = {'meta_data': {}}
            task.node.instance_info = i_info

            mock_build_configdrive.return_value = configdrive

            mock_deploy_utils.get_boot_option.return_value = 'ramdisk'

            d_info = {
                'deploy_kernel': 'kernel',
                'deploy_ramdisk': 'ramdisk',
                'bootloader': 'bootloader'
            }
            mock__parse_deploy_info.return_value = d_info

            mock_prepare_boot_iso.return_value = 'image-url'
            mock_prepare_disk.return_value = 'cd-url'

            task.driver.boot.prepare_instance(task)

            mock_clean_up_instance.assert_called_once_with(mock.ANY, task)

            mock_build_configdrive.assert_called_once_with(
                task.node, {'meta_data': {}})
            mock_prepare_boot_iso.assert_called_once_with(task, d_info)
            mock_prepare_disk.assert_called_once_with(task, configdrive)

            mock__eject_vmedia.assert_has_calls([
                mock.call(task, managers, sushy.VIRTUAL_MEDIA_CD),
                mock.call(task, managers, sushy.VIRTUAL_MEDIA_USBSTICK),
            ])

            mock__insert_vmedia.assert_has_calls([
                mock.call(task, managers,
                          'image-url', sushy.VIRTUAL_MEDIA_CD,
                          username=None, password=None),
                mock.call(task, managers,
                          'cd-url', sushy.VIRTUAL_MEDIA_USBSTICK),
            ])

            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.CDROM, persistent=True)

            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)

    @mock.patch.object(boot_mode_utils, 'get_boot_mode', autospec=True)
    @mock.patch.object(boot_mode_utils, 'configure_secure_boot_if_needed',
                       autospec=True)
    @mock.patch.object(boot_mode_utils, 'sync_boot_mode', autospec=True)
    @mock.patch.object(redfish_boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(redfish_boot, 'manager_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def _test_prepare_instance_local_boot(
            self, mock_system, mock_manager_utils,
            mock_cleanup_iso_image, mock__eject_vmedia, mock_sync_boot_mode,
            mock_secure_boot, mock_get_boot_mode):
        mock_get_boot_mode.return_value = 'bios'

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING
            task.node.driver_internal_info[
                'root_uuid_or_disk_id'] = self.node.uuid

            task.driver.boot.prepare_instance(task)

            mock_manager_utils.node_set_boot_device.assert_called_once_with(
                task, boot_devices.DISK, persistent=True)
            mock_cleanup_iso_image.assert_called_once_with(task)
            mock__eject_vmedia.assert_called_once_with(
                task, mock_system.return_value.managers,
                sushy.VIRTUAL_MEDIA_CD)
            mock_sync_boot_mode.assert_called_once_with(task)
            mock_secure_boot.assert_called_once_with(task)

    def test_prepare_instance_local_whole_disk_image(self):
        self.node.driver_internal_info = {'is_whole_disk_image': True}
        self.node.save()
        self._test_prepare_instance_local_boot()

    def test_prepare_instance_local_boot_option(self):
        instance_info = self.node.instance_info
        instance_info['capabilities'] = '{"boot_option": "local"}'
        self.node.instance_info = instance_info
        self.node.save()
        self._test_prepare_instance_local_boot()

    @mock.patch.object(boot_mode_utils, 'deconfigure_secure_boot_if_needed',
                       autospec=True)
    @mock.patch.object(redfish_boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_floppy_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def _test_clean_up_instance(self, mock_system, mock_cleanup_iso_image,
                                mock_cleanup_floppy_image,
                                mock__eject_vmedia, mock_secure_boot):
        managers = mock_system.return_value.managers
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:

            task.driver.boot.clean_up_instance(task)

            mock_cleanup_iso_image.assert_called_once_with(task)
            eject_calls = [mock.call(task, managers, sushy.VIRTUAL_MEDIA_CD)]
            if task.node.driver_info.get('config_via_removable'):
                eject_calls.extend([
                    mock.call(task, managers, sushy.VIRTUAL_MEDIA_USBSTICK),
                    mock.call(task, managers, sushy.VIRTUAL_MEDIA_FLOPPY),
                ])
                mock_cleanup_floppy_image.assert_called_once_with(task)

            mock__eject_vmedia.assert_has_calls(eject_calls)
            mock_secure_boot.assert_called_once_with(task)

    def test_clean_up_instance_only_cdrom(self):
        self._test_clean_up_instance()

    def test_clean_up_instance_cdrom_and_floppy(self):
        driver_info = self.node.driver_info
        driver_info['config_via_removable'] = True
        self.node.driver_info = driver_info
        self.node.save()
        self._test_clean_up_instance()

    @mock.patch.object(boot_mode_utils, 'deconfigure_secure_boot_if_needed',
                       autospec=True)
    @mock.patch.object(deploy_utils, 'get_boot_option', autospec=True)
    @mock.patch.object(redfish_boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_disk_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_clean_up_instance_ramdisk(self, mock_system,
                                       mock_cleanup_iso_image,
                                       mock_cleanup_disk_image,
                                       mock__eject_vmedia,
                                       mock_get_boot_option,
                                       mock_secure_boot):
        managers = mock_system.return_value.managers

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_get_boot_option.return_value = 'ramdisk'

            task.driver.boot.clean_up_instance(task)

            mock_cleanup_iso_image.assert_called_once_with(task)
            mock_cleanup_disk_image.assert_called_once_with(
                task, prefix='configdrive')
            eject_calls = [
                mock.call(task, managers, sushy.VIRTUAL_MEDIA_CD),
                mock.call(task, managers, sushy.VIRTUAL_MEDIA_USBSTICK),
            ]

            mock__eject_vmedia.assert_has_calls(eject_calls)
            mock_secure_boot.assert_called_once_with(task)

    @mock.patch.object(redfish_boot.time, 'sleep', autospec=True)
    @mock.patch.object(redfish_boot.time, 'monotonic', autospec=True)
    def test__wait_for_vmedia_inserted_immediate_success(
            self, mock_monotonic, mock_sleep):
        self.config(vmedia_insert_timeout=10,
                    vmedia_insert_poll_interval=2,
                    group='redfish')
        mock_monotonic.side_effect = [0, 0]
        task = mock.Mock(node=mock.Mock(uuid=self.node.uuid))
        v_media = mock.MagicMock(inserted=False)

        def mark_inserted(force):
            v_media.inserted = True

        v_media.refresh.side_effect = mark_inserted

        redfish_boot._wait_for_vmedia_inserted(task, v_media)

        mock_monotonic.assert_has_calls([mock.call(), mock.call()])
        v_media.refresh.assert_called_once_with(force=True)
        mock_sleep.assert_not_called()

    @mock.patch.object(redfish_boot.time, 'sleep', autospec=True)
    @mock.patch.object(redfish_boot.time, 'monotonic', autospec=True)
    def test__wait_for_vmedia_inserted_after_multiple_refreshes(
            self, mock_monotonic, mock_sleep):
        self.config(vmedia_insert_timeout=10,
                    vmedia_insert_poll_interval=2,
                    group='redfish')
        mock_monotonic.side_effect = [0, 0, 2]
        task = mock.Mock(node=mock.Mock(uuid=self.node.uuid))
        v_media = mock.MagicMock(inserted=False)

        def mark_inserted_on_second_refresh(force):
            if v_media.refresh.call_count == 2:
                v_media.inserted = True

        v_media.refresh.side_effect = mark_inserted_on_second_refresh

        redfish_boot._wait_for_vmedia_inserted(task, v_media)

        self.assertEqual(3, mock_monotonic.call_count)
        self.assertEqual(2, v_media.refresh.call_count)
        mock_sleep.assert_called_once_with(2)

    @mock.patch.object(redfish_boot.time, 'sleep', autospec=True)
    @mock.patch.object(redfish_boot.time, 'monotonic', autospec=True)
    def test__wait_for_vmedia_inserted_timeout(self, mock_monotonic,
                                               mock_sleep):
        self.config(vmedia_insert_timeout=10,
                    vmedia_insert_poll_interval=2,
                    group='redfish')
        mock_monotonic.side_effect = [0, 0, 5, 10]
        task = mock.Mock(node=mock.Mock(uuid=self.node.uuid))
        v_media = mock.MagicMock(inserted=False)

        exc = self.assertRaises(
            exception.IronicException,
            redfish_boot._wait_for_vmedia_inserted, task, v_media)

        self.assertIn('Timed out after 10s', str(exc))
        self.assertIn(self.node.uuid, str(exc))
        self.assertEqual(2, v_media.refresh.call_count)
        self.assertEqual([mock.call(2), mock.call(2)],
                         mock_sleep.call_args_list)

    @mock.patch.object(redfish_boot, '_wait_for_vmedia_inserted',
                       autospec=True)
    def test__insert_vmedia_in_resource_skips_polling_by_default(
            self, mock_wait_for_vmedia_inserted):
        v_media = mock.MagicMock(
            inserted=False, media_types=[sushy.VIRTUAL_MEDIA_CD])
        resource = mock.MagicMock()
        resource.virtual_media.get_members.return_value = [v_media]

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            result = redfish_boot._insert_vmedia_in_resource(
                task, resource, 'img-url', sushy.VIRTUAL_MEDIA_CD, [])

        self.assertTrue(result)
        mock_wait_for_vmedia_inserted.assert_not_called()

    @mock.patch.object(redfish_boot, '_wait_for_vmedia_inserted',
                       autospec=True)
    def test__insert_vmedia_in_resource_propagates_mount_timeout(
            self, mock_wait_for_vmedia_inserted):
        self.config(enable_vmedia_insert_polling=True, group='redfish')
        v_media = mock.MagicMock(
            inserted=False, media_types=[sushy.VIRTUAL_MEDIA_CD])
        resource = mock.MagicMock()
        resource.virtual_media.get_members.return_value = [v_media]
        mock_wait_for_vmedia_inserted.side_effect = exception.IronicException(
            'virtual media mount timed out')

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            self.assertRaises(
                exception.IronicException,
                redfish_boot._insert_vmedia_in_resource,
                task, resource, 'img-url', sushy.VIRTUAL_MEDIA_CD, [])

            v_media.insert_media.assert_called_once_with(
                'img-url', inserted=True, write_protected=True)
            mock_wait_for_vmedia_inserted.assert_called_once_with(
                task, v_media)

    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_anew(self, mock_sys, mock_vmd_sys):

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmd_sys.return_value = False
            mock_vmedia_cd = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_floppy = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_FLOPPY])

            mock_manager = mock.MagicMock()

            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_cd, mock_vmedia_floppy]

            redfish_boot._insert_vmedia(
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

            mock_vmedia_cd.insert_media.assert_called_once_with(
                'img-url', inserted=True, write_protected=True)

            self.assertFalse(mock_vmedia_floppy.insert_media.call_count)

    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_anew_dvd(self, mock_sys, mock_vmd_sys):
        mock_vmd_sys.return_value = False
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmedia_dvd = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_DVD])

            mock_manager = mock.MagicMock()

            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_dvd]

            redfish_boot._insert_vmedia(
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

            mock_vmedia_dvd.insert_media.assert_called_once_with(
                'img-url', inserted=True, write_protected=True)

    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_with_transfer_protocol(self, mock_sys,
                                                   mock_vmd_sys):
        mock_vmd_sys.return_value = False
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmedia_cd = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_manager = mock.MagicMock()
            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_cd]

            redfish_boot._insert_vmedia(
                task, [mock_manager], 'https://media.example/boot.iso',
                sushy.VIRTUAL_MEDIA_CD, transfer_protocol='HTTPS')

            mock_vmedia_cd.insert_media.assert_called_once_with(
                'https://media.example/boot.iso', inserted=True,
                write_protected=True, transfer_protocol='HTTPS')

    @mock.patch('time.sleep', lambda *args, **kwargs: None)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_anew_dvd_retry(self, mock_sys, mock_vmd_sys):
        mock_vmd_sys.return_value = False
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmedia_dvd_1 = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_DVD])

            mock_vmedia_dvd_2 = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_DVD])

            mock_manager = mock.MagicMock()

            def clear_and_raise(*args, **kwargs):
                mock_vmedia_dvd_1.insert_media.side_effect = None
                raise sushy.exceptions.BadRequestError(
                    "POST", 'img-url', mock.MagicMock())
            mock_vmedia_dvd_1.insert_media.side_effect = clear_and_raise
            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_dvd_1, mock_vmedia_dvd_2]

            redfish_boot._insert_vmedia(
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

            self.assertEqual(mock_vmedia_dvd_2.insert_media.call_count, 1)

    @mock.patch('time.sleep', lambda *args, **kwargs: None)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_multiple_errors(self, mock_sys, mock_vmd_sys):
        mock_vmd_sys.return_value = False
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            err_msgs = []
            first_error = "Previous error"
            err_msgs.append(first_error)

            mock_vmedia_cd = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_cd._actions.insert_media = mock.MagicMock()

            error = "Unable to locate the ISO or IMG image file"
            mock_response = mock.MagicMock()
            mock_response.status_code = 500
            mock_response.json.return_value = {
                "error": {"message": error}
            }

            server_error = sushy.exceptions.ServerSideError(
                "POST", 'img-url', mock_response)
            server_error.message = error

            mock_vmedia_cd.insert_media.side_effect = server_error
            mock_manager = mock.MagicMock()
            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_cd]

            # A persistent server-side error is re-raised after the retries;
            # _insert_vmedia is what turns it into a failure.
            self.assertRaises(
                sushy.exceptions.ServerSideError,
                redfish_boot._insert_vmedia_in_resource,
                task, mock_manager, 'img-url',
                sushy.VIRTUAL_MEDIA_CD, err_msgs)

            self.assertEqual(2, len(err_msgs))
            self.assertIn(first_error, err_msgs[0])
            self.assertIn(error, err_msgs[1])

            joined_errors = "; ".join(err_msgs)
            self.assertIn(first_error, joined_errors)
            self.assertIn(error, joined_errors)

            exc = self.assertRaises(
                exception.InvalidParameterValue,
                redfish_boot._insert_vmedia,
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

            exc_str = str(exc)
            self.assertIn(task.node.uuid, exc_str)
            self.assertIn('img-url', exc_str)

    @mock.patch('time.sleep', lambda *args, **kwargs: None)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_same_errors_dedup(self, mock_sys, mock_vmd_sys):
        mock_vmd_sys.return_value = False
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            error = "Unable to locate the ISO or IMG image file"
            mock_response = mock.MagicMock()
            mock_response.status_code = 500
            mock_response.json.return_value = {
                "error": {"message": error}
            }
            server_error = sushy.exceptions.ServerSideError(
                "POST", 'img-url', mock_response)

            mock_vmedia_cd1 = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_cd1.insert_media.side_effect = server_error
            mock_manager1 = mock.MagicMock()
            mock_manager1.virtual_media.get_members.return_value = [
                mock_vmedia_cd1]

            mock_vmedia_cd2 = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_cd2.insert_media.side_effect = server_error
            mock_manager2 = mock.MagicMock()
            mock_manager2.virtual_media.get_members.return_value = [
                mock_vmedia_cd2]

            exc = self.assertRaises(
                exception.InvalidParameterValue,
                redfish_boot._insert_vmedia,
                task, [mock_manager1, mock_manager2],
                'img-url', sushy.VIRTUAL_MEDIA_CD)

            exc_str = str(exc)
            self.assertIn(task.node.uuid, exc_str)
            self.assertIn('img-url', exc_str)
            self.assertNotIn('First error', exc_str)
            self.assertIn('Error:', exc_str)

    @mock.patch('time.sleep', lambda *args, **kwargs: None)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_different_errors(self, mock_sys, mock_vmd_sys):
        mock_vmd_sys.return_value = False
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            error1 = "Unable to locate the ISO or IMG image file"
            mock_response1 = mock.MagicMock()
            mock_response1.status_code = 500
            mock_response1.json.return_value = {
                "error": {"message": error1}
            }
            mock_vmedia_cd1 = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_cd1.insert_media.side_effect = (
                sushy.exceptions.ServerSideError(
                    "POST", 'img-url', mock_response1))
            mock_manager1 = mock.MagicMock()
            mock_manager1.virtual_media.get_members.return_value = [
                mock_vmedia_cd1]

            error2 = "Virtual Media is detached"
            mock_response2 = mock.MagicMock()
            mock_response2.status_code = 500
            mock_response2.json.return_value = {
                "error": {"message": error2}
            }
            mock_vmedia_cd2 = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_cd2.insert_media.side_effect = (
                sushy.exceptions.ServerSideError(
                    "POST", 'img-url', mock_response2))
            mock_manager2 = mock.MagicMock()
            mock_manager2.virtual_media.get_members.return_value = [
                mock_vmedia_cd2]

            exc = self.assertRaises(
                exception.InvalidParameterValue,
                redfish_boot._insert_vmedia,
                task, [mock_manager1, mock_manager2],
                'img-url', sushy.VIRTUAL_MEDIA_CD)

            exc_str = str(exc)
            self.assertIn(task.node.uuid, exc_str)
            self.assertIn('img-url', exc_str)
            self.assertIn('First error', exc_str)
            self.assertIn('Last error', exc_str)

    @mock.patch('time.sleep', lambda *args, **kwargs: None)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_all_missing_action(self, mock_sys, mock_vmd_sys):
        mock_vmd_sys.return_value = False
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmedia_cd = mock.MagicMock(
                inserted=False,
                identity='Slot_0',
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_cd.insert_media.side_effect = (
                sushy.exceptions.MissingActionError(
                    action='#VirtualMedia.InsertMedia',
                    resource=mock_vmedia_cd.path))

            mock_manager = mock.MagicMock()
            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_cd]

            err_msgs = []
            result = redfish_boot._insert_vmedia_in_resource(
                task, mock_manager, 'img-url',
                sushy.VIRTUAL_MEDIA_CD, err_msgs)

            self.assertFalse(result)

            exc = self.assertRaises(
                exception.InvalidParameterValue,
                redfish_boot._insert_vmedia,
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

            exc_str = str(exc)
            self.assertIn(task.node.uuid, exc_str)
            self.assertIn('img-url', exc_str)

    @mock.patch('time.sleep', lambda *args, **kwargs: None)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_retries_server_side_error(self, mock_sys,
                                                      mock_vmd_sys):
        # A transient 5xx (e.g. a Dell eject still in progress) is retried on
        # the same device and then succeeds. story 2008504
        mock_vmd_sys.return_value = False
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmedia_cd = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_CD])

            mock_response = mock.MagicMock()
            mock_response.status_code = 500
            server_error = sushy.exceptions.ServerSideError(
                "POST", 'img-url', mock_response)
            mock_vmedia_cd.insert_media.side_effect = [server_error, None]

            mock_manager = mock.MagicMock()
            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_cd]

            result = redfish_boot._insert_vmedia_in_resource(
                task, mock_manager, 'img-url', sushy.VIRTUAL_MEDIA_CD, [])

            self.assertTrue(result)
            self.assertEqual(2, mock_vmedia_cd.insert_media.call_count)

    def test__test_retry_server_side_error_without_node_uuid(self):
        # Regression: _test_retry also guards _get_vmedia_resources, whose
        # sushy errors have no node_uuid; it must retry, not raise
        # AttributeError.
        mock_response = mock.MagicMock()
        mock_response.status_code = 500
        err = sushy.exceptions.ServerSideError("GET", 'url', mock_response)
        self.assertTrue(redfish_boot._test_retry(err))
        self.assertFalse(redfish_boot._test_retry(ValueError("nope")))

    @mock.patch('time.sleep', lambda *args, **kwargs: None)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_skip_no_action(self, mock_sys, mock_vmd_sys):
        """Test that vMedia slots without InsertMedia action are skipped."""
        mock_vmd_sys.return_value = False
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            # First slot has no InsertMedia action (like Cisco C845A M8 Slot_0)
            mock_vmedia_no_action = mock.MagicMock(
                inserted=False,
                identity='Slot_0',
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_no_action.insert_media.side_effect = (
                sushy.exceptions.MissingActionError(
                    action='#VirtualMedia.InsertMedia',
                    resource=mock_vmedia_no_action.path))

            # Second slot has InsertMedia action (like Cisco C845A M8 Slot_2)
            mock_vmedia_with_action = mock.MagicMock(
                inserted=False,
                identity='Slot_2',
                media_types=[sushy.VIRTUAL_MEDIA_CD])

            mock_manager = mock.MagicMock()
            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_no_action, mock_vmedia_with_action]

            redfish_boot._insert_vmedia(
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

            # First slot should raise MissingActionError and be skipped
            self.assertTrue(mock_vmedia_no_action.insert_media.called)
            self.assertTrue(mock_vmedia_with_action.insert_media.called)

    @mock.patch('time.sleep', lambda *args, **kwargs: None)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_retry_on_http_405(self, mock_sys, mock_vmd_sys):
        """Test that HTTP 405 errors trigger retry with next slot."""
        mock_vmd_sys.return_value = False
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            # First slot raises HTTP 405
            mock_vmedia_405 = mock.MagicMock(
                inserted=False,
                identity='Slot_1',
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_405._actions = mock.MagicMock()
            mock_vmedia_405._actions.insert_media = mock.MagicMock()

            mock_response = mock.MagicMock()
            mock_response.status_code = 405
            http_405_error = sushy.exceptions.HTTPError(
                "PATCH", 'img-url', mock_response)
            http_405_error.status_code = 405
            mock_vmedia_405.insert_media.side_effect = http_405_error

            # Second slot succeeds
            mock_vmedia_success = mock.MagicMock(
                inserted=False,
                identity='Slot_2',
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_success._actions = mock.MagicMock()
            mock_vmedia_success._actions.insert_media = mock.MagicMock()

            mock_manager = mock.MagicMock()
            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_405, mock_vmedia_success]

            redfish_boot._insert_vmedia(
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

            # First slot should fail, second slot should succeed
            self.assertTrue(mock_vmedia_405.insert_media.called)
            self.assertTrue(mock_vmedia_success.insert_media.called)

    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_already_inserted(self, mock_sys, mock_vmd_sys):
        # A stale "inserted" state reporting the same (UUID-derived) image URL
        # must not be trusted: eject and re-insert so the node never boots
        # with nothing mounted.
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmd_sys.return_value = False
            mock_vmedia_cd = mock.MagicMock(
                inserted=True,
                image='img-url',
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_manager = mock.MagicMock()

            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_cd]

            redfish_boot._insert_vmedia(
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

            self.assertEqual(1, mock_vmedia_cd.eject_media.call_count)
            mock_vmedia_cd.insert_media.assert_called_once_with(
                'img-url', inserted=True, write_protected=True)

    def test__insert_vmedia_ejects_all_slots(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.driver.boot._get_acceptable_media_id = mock.MagicMock(
                return_value=None)

            mock_vmedia_free = mock.MagicMock(
                identity='1',
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_stale = mock.MagicMock(
                identity='2',
                inserted=True,
                image='other-url',
                media_types=[sushy.VIRTUAL_MEDIA_CD])

            mock_resource = mock.MagicMock()
            mock_resource.virtual_media.get_members.return_value = [
                mock_vmedia_free, mock_vmedia_stale]

            result = redfish_boot._insert_vmedia_in_resource(
                task, mock_resource, 'img-url', sushy.VIRTUAL_MEDIA_CD, [])

            self.assertTrue(result)
            # The occupied slot is ejected even though we insert elsewhere.
            self.assertEqual(1, mock_vmedia_stale.eject_media.call_count)
            mock_vmedia_free.insert_media.assert_called_once_with(
                'img-url', inserted=True, write_protected=True)
            mock_vmedia_stale.insert_media.assert_not_called()

    @mock.patch('time.sleep', lambda *args, **kwargs: None)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_while_ejecting(self, mock_sys, mock_vmd_sys):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmd_sys.return_value = False
            mock_vmedia_cd = mock.MagicMock(
                inserted=False,
                image='img-url',
                media_types=[sushy.VIRTUAL_MEDIA_CD],
            )
            mock_manager = mock.MagicMock()

            mock_response = mock.MagicMock()
            mock_response.json.return_value = {
                "error": {"message": "Device is ejecting"}
            }

            mock_vmedia_cd.insert_media.side_effect = mock_response
            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_cd]

            redfish_boot._insert_vmedia(
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

            self.assertEqual(mock_vmedia_cd.insert_media.call_count, 1)

    @mock.patch('time.sleep', lambda *args, **kwargs: None)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_bad_device(self, mock_sys, mock_vmd_sys):
        mock_vmd_sys.return_value = False
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmedia_floppy = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_FLOPPY])
            mock_manager = mock.MagicMock()

            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_floppy]

            self.assertRaises(
                exception.InvalidParameterValue,
                redfish_boot._insert_vmedia,
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

    @mock.patch('time.sleep', lambda *args, **kwargs: None)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_empty_media_type(self, mock_sys, mock_vmd_sys):
        mock_vmd_sys.return_value = False
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmedia_empty_media_type = mock.MagicMock(
                inserted=False,
                media_types=[])
            mock_manager = mock.MagicMock()

            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_empty_media_type]

            self.assertRaises(
                exception.InvalidParameterValue,
                redfish_boot._insert_vmedia,
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

    @mock.patch('time.sleep', lambda *args, **kwargs: None)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_all_devices_fail(self, mock_sys, mock_vmd_sys):
        mock_vmd_sys.return_value = False
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmedia_cd = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_cd.insert_media.side_effect = (
                sushy.exceptions.BadRequestError(
                    "POST", 'img-url', mock.MagicMock()))

            mock_manager = mock.MagicMock()
            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_cd]

            err_msgs = []
            result = redfish_boot._insert_vmedia_in_resource(
                task, mock_manager, 'img-url',
                sushy.VIRTUAL_MEDIA_CD, err_msgs)

            self.assertFalse(result)
            self.assertEqual(1, len(err_msgs))

            exc = self.assertRaises(
                exception.InvalidParameterValue,
                redfish_boot._insert_vmedia,
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

            exc_str = str(exc)
            self.assertIn(task.node.uuid, exc_str)
            self.assertIn('img-url', exc_str)

    @mock.patch.object(image_utils, 'cleanup_disk_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_boot, 'redfish_utils', autospec=True)
    def test_eject_vmedia_everything(self, mock_redfish_utils, mock_vmd_sys,
                                     mock_cleanup_iso, mock_cleanup_disk):
        mock_vmd_sys.return_value = False
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmedia_cd = mock.MagicMock(
                inserted=True,
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_floppy = mock.MagicMock(
                inserted=True,
                media_types=[sushy.VIRTUAL_MEDIA_FLOPPY])
            mock_vmedia_dvd = mock.MagicMock(
                inserted=True,
                media_types=[sushy.VIRTUAL_MEDIA_DVD])

            mock_manager = mock.MagicMock()

            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_cd, mock_vmedia_floppy, mock_vmedia_dvd]

            mock_redfish_utils.get_system.return_value.managers = [
                mock_manager]

            redfish_boot.eject_vmedia(task)

            mock_vmedia_cd.eject_media.assert_called_once_with()
            mock_vmedia_floppy.eject_media.assert_called_once_with()
            mock_vmedia_dvd.eject_media.assert_called_once_with()
            mock_cleanup_iso.assert_called_once_with(task)
            mock_cleanup_disk.assert_called_once_with(task,
                                                      prefix='configdrive')

    @mock.patch.object(image_utils, 'cleanup_disk_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_boot, 'redfish_utils', autospec=True)
    def test_eject_vmedia_specific(self, mock_redfish_utils, mock_vmd_sys,
                                   mock_cleanup_iso, mock_cleanup_disk):
        mock_vmd_sys.return_value = False
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmedia_cd = mock.MagicMock(
                inserted=True,
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_floppy = mock.MagicMock(
                inserted=True,
                media_types=[sushy.VIRTUAL_MEDIA_FLOPPY])

            mock_manager = mock.MagicMock()

            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_cd, mock_vmedia_floppy]

            mock_redfish_utils.get_system.return_value.managers = [
                mock_manager]

            redfish_boot.eject_vmedia(task, sushy.VIRTUAL_MEDIA_CD)

            mock_vmedia_cd.eject_media.assert_called_once_with()
            self.assertFalse(mock_vmedia_floppy.eject_media.call_count)
            mock_cleanup_iso.assert_called_once_with(task)
            mock_cleanup_disk.assert_not_called()

    @mock.patch.object(image_utils, 'cleanup_disk_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(redfish_boot, 'redfish_utils', autospec=True)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_boot.LOG, 'debug', autospec=True)
    @mock.patch.object(redfish_boot.LOG, 'info', autospec=True)
    def test_eject_vmedia_with_dvd_cisco_ucs(self, mock_log_info,
                                             mock_log_debug,
                                             mock_vmd_sys,
                                             mock_redfish_utils,
                                             mock_cleanup_iso,
                                             mock_cleanup_disk):
        mock_vmd_sys.return_value = False
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmedia_dvd_1 = mock.MagicMock(
                inserted=True,
                media_types=[sushy.VIRTUAL_MEDIA_DVD])
            mock_vmedia_dvd_2 = mock.MagicMock(
                inserted=True,
                media_types=[sushy.VIRTUAL_MEDIA_DVD])

            mock_manager = mock.MagicMock()

            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_dvd_1, mock_vmedia_dvd_2]

            mock_redfish_utils.get_system.return_value.managers = [
                mock_manager]

            redfish_boot.eject_vmedia(task, sushy.VIRTUAL_MEDIA_CD)

            mock_vmedia_dvd_1.eject_media.assert_called_once_with()
            mock_vmedia_dvd_2.eject_media.assert_called_once_with()

            self.assertEqual(mock_log_info.call_count, 2)
            self.assertEqual(mock_log_debug.call_count, 3)
            mock_cleanup_iso.assert_called_once_with(task)
            mock_cleanup_disk.assert_not_called()

    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_boot, 'redfish_utils', autospec=True)
    def test_eject_vmedia_not_inserted(self, mock_redfish_utils, mock_vmd_sys):

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmd_sys.return_value = False
            mock_vmedia_cd = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_floppy = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_FLOPPY])

            mock_manager = mock.MagicMock()

            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_cd, mock_vmedia_floppy]

            mock_redfish_utils.get_system.return_value.managers = [
                mock_manager]

            redfish_boot.eject_vmedia(task)

            self.assertFalse(mock_vmedia_cd.eject_media.call_count)
            self.assertFalse(mock_vmedia_floppy.eject_media.call_count)

    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_boot, 'redfish_utils', autospec=True)
    def test_eject_vmedia_unknown(self, mock_redfish_utils, mock_vmd_sys):

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmd_sys.return_value = False
            mock_vmedia_cd = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_CD])

            mock_manager = mock.MagicMock()

            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_cd]

            mock_redfish_utils.get_system.return_value.managers = [
                mock_manager]

            redfish_boot.eject_vmedia(task)

            self.assertFalse(mock_vmedia_cd.eject_media.call_count)

    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    def test__has_vmedia_device(self, mock_vmd_sys):
        mock_vmd_sys.return_value = False
        mock_vmedia_cd = mock.MagicMock(
            inserted=False,
            media_types=[sushy.VIRTUAL_MEDIA_CD])
        mock_vmedia_floppy = mock.MagicMock(
            inserted=False,
            media_types=[sushy.VIRTUAL_MEDIA_FLOPPY])

        mock_manager = mock.MagicMock()

        mock_manager.virtual_media.get_members.return_value = [
            mock_vmedia_cd, mock_vmedia_floppy]

        self.assertEqual(
            sushy.VIRTUAL_MEDIA_CD,
            redfish_boot._has_vmedia_device(
                [mock_manager], sushy.VIRTUAL_MEDIA_CD))

        self.assertFalse(
            redfish_boot._has_vmedia_device(
                [mock_manager], sushy.VIRTUAL_MEDIA_CD, inserted=True))

        self.assertFalse(
            redfish_boot._has_vmedia_device(
                [mock_manager], sushy.VIRTUAL_MEDIA_USBSTICK))

    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    def test__has_vmedia_device_inserted(self, mock_vmd_sys):
        mock_vmd_sys.return_value = False
        mock_vmedia_cd = mock.MagicMock(
            inserted=False,
            media_types=[sushy.VIRTUAL_MEDIA_CD])
        mock_vmedia_floppy = mock.MagicMock(
            inserted=True,
            media_types=[sushy.VIRTUAL_MEDIA_FLOPPY])

        mock_manager = mock.MagicMock()

        mock_manager.virtual_media.get_members.return_value = [
            mock_vmedia_cd, mock_vmedia_floppy]

        self.assertEqual(
            sushy.VIRTUAL_MEDIA_FLOPPY,
            redfish_boot._has_vmedia_device(
                [mock_manager], sushy.VIRTUAL_MEDIA_FLOPPY, inserted=True))

    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'redfish_utils', autospec=True)
    def test_detect_transport_protocols_from_sushy_json(
            self, mock_redfish_utils, mock_vmd_sys):
        mock_vmd_sys.return_value = True
        virtual_media = types.SimpleNamespace(
            media_types=[sushy.VIRTUAL_MEDIA_CD],
            json={
                'Actions': {
                    '#VirtualMedia.InsertMedia': {
                        'TransferProtocolType@Redfish.AllowableValues': [
                            'HTTP', 'HTTPS']
                    }
                }
            })
        system = mock_redfish_utils.get_system.return_value
        system.virtual_media.get_members.return_value = [virtual_media]

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            protocols = redfish_boot._detect_supported_transport_protocols(
                task, [], sushy.VIRTUAL_MEDIA_CD)

        self.assertEqual(['HTTP', 'HTTPS'], protocols)

    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'redfish_utils', autospec=True)
    def test_detect_transport_protocols_falls_back_when_field_is_none(
            self, mock_redfish_utils, mock_vmd_sys):
        mock_vmd_sys.return_value = True
        virtual_media = types.SimpleNamespace(
            media_types=[sushy.VIRTUAL_MEDIA_CD],
            transfer_protocol_type=None,
            json={
                'TransferProtocolType': 'HTTPS',
                'Actions': {'#VirtualMedia.InsertMedia': {}}
            })
        system = mock_redfish_utils.get_system.return_value
        system.virtual_media.get_members.return_value = [virtual_media]

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            protocols = redfish_boot._detect_supported_transport_protocols(
                task, [], sushy.VIRTUAL_MEDIA_CD)

        self.assertEqual(['HTTP', 'HTTPS'], protocols)

    def test_validate_rescue_success(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.RESCUING
            task.node.driver_info.update(
                {'rescue_kernel': 'kernel',
                 'rescue_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            task.driver.boot.validate_rescue(task)

    def test_validate_rescue_failed(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.RESCUING
            task.node.driver_info.update(
                {'rescue_kernel': 'kernel',
                 'bootloader': 'bootloader'}
            )

            self.assertRaises(exception.MissingParameterValue,
                              task.driver.boot.validate_rescue, task)


class SelectTransportProtocolTestCase(db_base.DbTestCase):
    """Tests for _select_transport_protocol function."""

    def setUp(self):
        super(SelectTransportProtocolTestCase, self).setUp()
        self.config(enabled_hardware_types=['redfish'],
                    enabled_power_interfaces=['redfish'],
                    enabled_boot_interfaces=['redfish-virtual-media'],
                    enabled_management_interfaces=['redfish'],
                    enabled_inspect_interfaces=['redfish'],
                    enabled_bios_interfaces=['redfish'])
        self.node = obj_utils.create_test_node(
            self.context, driver='redfish', driver_info=INFO_DICT)

    def test_select_transport_protocol_default_http(self):
        """No override configured, should return HTTP."""
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            result = redfish_boot._select_transport_protocol(
                task, ['HTTP', 'NFS', 'CIFS'])
            self.assertEqual('HTTP', result)

    def test_select_transport_protocol_explicit_nfs(self):
        """Override to NFS, NFS supported and configured."""
        self.config(base_url='nfs://server/share', group='nfs')
        self.config(share_path='/mnt/nfs', group='nfs')
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info['vmedia_transport_protocol'] = 'NFS'
            result = redfish_boot._select_transport_protocol(
                task, ['HTTP', 'NFS'])
            self.assertEqual('NFS', result)

    def test_select_transport_protocol_explicit_https(self):
        """Override to HTTPS when HTTPS is supported."""
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info['vmedia_transport_protocol'] = 'HTTPS'
            result = redfish_boot._select_transport_protocol(
                task, ['HTTP', 'HTTPS'])
            self.assertEqual('HTTPS', result)

    def test_select_transport_protocol_explicit_cifs(self):
        """Override to CIFS, CIFS supported and configured."""
        self.config(base_url='cifs://server/share', group='cifs')
        self.config(share_path='/mnt/cifs', group='cifs')
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info['vmedia_transport_protocol'] = 'CIFS'
            result = redfish_boot._select_transport_protocol(
                task, ['HTTP', 'CIFS'])
            self.assertEqual('CIFS', result)

    def test_select_transport_protocol_unsupported_raises(self):
        """Override to NFS but BMC doesn't support it, should raise."""
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info['vmedia_transport_protocol'] = 'NFS'
            self.assertRaises(
                exception.InvalidParameterValue,
                redfish_boot._select_transport_protocol,
                task, ['HTTP'])

    def test_select_transport_protocol_nfs_no_config_raises(self):
        """Override to NFS but NFS not configured, should raise."""
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info['vmedia_transport_protocol'] = 'NFS'
            self.assertRaises(
                exception.InvalidParameterValue,
                redfish_boot._select_transport_protocol,
                task, ['HTTP', 'NFS'])

    def test_select_transport_protocol_cifs_no_config_raises(self):
        """Override to CIFS but CIFS not configured, should raise."""
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info['vmedia_transport_protocol'] = 'CIFS'
            self.assertRaises(
                exception.InvalidParameterValue,
                redfish_boot._select_transport_protocol,
                task, ['HTTP', 'CIFS'])


class RedfishHTTPBootTestCase(db_base.DbTestCase):

    def setUp(self):
        super(RedfishHTTPBootTestCase, self).setUp()
        self.config(enabled_hardware_types=['redfish'],
                    enabled_power_interfaces=['redfish'],
                    enabled_boot_interfaces=['redfish-https'],
                    enabled_management_interfaces=['redfish'],
                    enabled_inspect_interfaces=['redfish'],
                    enabled_bios_interfaces=['redfish'])
        self.node = obj_utils.create_test_node(
            self.context, driver='redfish', driver_info=INFO_DICT)

    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(image_utils, 'prepare_deploy_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_parse_driver_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_power_action',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_ramdisk_with_params(
            self, mock_system, mock_boot_mode_utils, mock_node_power_action,
            mock__parse_driver_info,
            mock_prepare_deploy_iso, mock_node_set_boot_device):

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.provision_state = states.DEPLOYING

            mock__parse_driver_info.return_value = {}
            mock_prepare_deploy_iso.return_value = 'image-url'

            task.driver.boot.prepare_ramdisk(task, {})

            mock_node_power_action.assert_called_once_with(
                task, states.POWER_OFF)

            token = task.node.driver_internal_info['agent_secret_token']
            self.assertTrue(token)

            expected_params = {
                'ipa-agent-token': token,
                'ipa-debug': '1',
                'boot_method': 'vmedia',
            }

            mock_prepare_deploy_iso.assert_called_once_with(
                task, expected_params, 'deploy', {})

            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.UEFIHTTP, False)
            self.assertEqual('image-url',
                             task.node.driver_internal_info.get(
                                 'redfish_uefi_http_url'))
            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)
            self.assertTrue(task.node.driver_internal_info[
                'agent_secret_token_pregenerated'])

    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(image_utils, 'prepare_deploy_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_parse_driver_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_power_action',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_ramdisk_disable_power_off(
            self, mock_system, mock_boot_mode_utils, mock_node_power_action,
            mock__parse_driver_info,
            mock_prepare_deploy_iso, mock_node_set_boot_device):

        self.node.disable_power_off = True
        self.node.save()
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.provision_state = states.DEPLOYING

            mock__parse_driver_info.return_value = {}
            mock_prepare_deploy_iso.return_value = 'image-url'

            task.driver.boot.prepare_ramdisk(task, {})

            mock_node_power_action.assert_not_called()
            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.UEFIHTTP, False)
            self.assertEqual('image-url',
                             task.node.driver_internal_info.get(
                                 'redfish_uefi_http_url'))

    @mock.patch.object(deploy_utils, 'get_boot_option', lambda node: 'ramdisk')
    def test_parse_driver_info_ramdisk(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info = {}
            task.node.automated_clean = False
            actual_driver_info = redfish_boot._parse_driver_info(task.node)
            self.assertEqual({'can_provide_config': False},
                             actual_driver_info)

    def test_parse_driver_info_deploy(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            actual_driver_info = redfish_boot._parse_driver_info(task.node)

            self.assertIn('kernel', actual_driver_info['deploy_kernel'])
            self.assertIn('ramdisk', actual_driver_info['deploy_ramdisk'])
            self.assertIn('bootloader', actual_driver_info['bootloader'])
            self.assertTrue(actual_driver_info['can_provide_config'])

    def test_parse_driver_info_iso(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info.update(
                {'deploy_iso': 'http://boot.iso'})

            actual_driver_info = redfish_boot._parse_driver_info(task.node)

            self.assertEqual('http://boot.iso',
                             actual_driver_info['deploy_iso'])
            self.assertFalse(actual_driver_info['can_provide_config'])

    def test_parse_driver_info_rescue(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.RESCUING
            task.node.driver_info.update(
                {'rescue_kernel': 'kernel',
                 'rescue_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            actual_driver_info = redfish_boot._parse_driver_info(task.node)

            self.assertIn('kernel', actual_driver_info['rescue_kernel'])
            self.assertIn('ramdisk', actual_driver_info['rescue_ramdisk'])
            self.assertIn('bootloader', actual_driver_info['bootloader'])

    def test_parse_driver_info_exc(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            self.assertRaises(exception.MissingParameterValue,
                              redfish_boot._parse_driver_info,
                              task.node)

    def _test_parse_driver_info_from_conf(self, mode='deploy', by_arch=False):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            if mode == 'rescue':
                task.node.provision_state = states.RESCUING

            if by_arch:
                ramdisk = 'glance://%s_ramdisk_uuid' % mode
                kernel = 'glance://%s_kernel_uuid' % mode

                config = {
                    '%s_ramdisk_by_arch' % mode: {'x86_64': ramdisk},
                    '%s_kernel_by_arch' % mode: {'x86_64': kernel}
                }
                expected = {
                    '%s_ramdisk' % mode: ramdisk,
                    '%s_kernel' % mode: kernel
                }
            else:
                expected = {
                    '%s_ramdisk' % mode: 'glance://%s_ramdisk_uuid' % mode,
                    '%s_kernel' % mode: 'glance://%s_kernel_uuid' % mode
                }
                config = expected

            self.config(group='conductor', **config)

            image_info = redfish_boot._parse_driver_info(task.node)

            for key, value in expected.items():
                self.assertEqual(value, image_info[key])

    def test_parse_driver_info_from_conf_deploy(self):
        self._test_parse_driver_info_from_conf()

    def test_parse_driver_info_from_conf_rescue(self):
        self._test_parse_driver_info_from_conf(mode='rescue')

    def test_parse_driver_info_from_conf_deploy_by_arch(self):
        self._test_parse_driver_info_from_conf(by_arch=True)

    def test_parse_driver_info_from_conf_rescue_by_arch(self):
        self._test_parse_driver_info_from_conf(mode='rescue', by_arch=True)

    def _test_parse_driver_info_mixed_source(self, mode='deploy',
                                             by_arch=False):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            if mode == 'rescue':
                task.node.provision_state = states.RESCUING

            if by_arch:
                kernel_config = {
                    '%s_kernel_by_arch' % mode: {
                        'x86': 'glance://%s_kernel_uuid' % mode
                    }
                }
            else:
                kernel_config = {
                    '%s_kernel' % mode: 'glance://%s_kernel_uuid' % mode
                }

            ramdisk_config = {
                '%s_ramdisk' % mode: 'glance://%s_ramdisk_uuid' % mode,
            }

            self.config(group='conductor', **kernel_config)

            task.node.driver_info.update(ramdisk_config)

            self.assertRaises(exception.MissingParameterValue,
                              redfish_boot._parse_driver_info, task.node)

    def test_parse_driver_info_mixed_source_deploy(self):
        self._test_parse_driver_info_mixed_source()

    def test_parse_driver_info_mixed_source_rescue(self):
        self._test_parse_driver_info_mixed_source(mode='rescue')

    def test_parse_driver_info_mixed_source_deploy_by_arch(self):
        self._test_parse_driver_info_mixed_source(by_arch=True)

    def test_parse_driver_info_mixed_source_rescue_by_arch(self):
        self._test_parse_driver_info_mixed_source(mode='rescue', by_arch=True)

    def _test_parse_driver_info_choose_by_arch(self, mode='deploy'):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            if mode == 'rescue':
                task.node.provision_state = states.RESCUING
            task.node.properties['cpu_arch'] = 'aarch64'
            wrong_ramdisk = 'glance://wrong_%s_ramdisk_uuid' % mode
            wrong_kernel = 'glance://wrong_%s_kernel_uuid' % mode
            ramdisk = 'glance://%s_ramdisk_uuid' % mode
            kernel = 'glance://%s_kernel_uuid' % mode

            config = {
                '%s_ramdisk_by_arch' % mode: {
                    'x86_64': wrong_ramdisk, 'aarch64': ramdisk},
                '%s_kernel_by_arch' % mode: {
                    'x86_64': wrong_kernel, 'aarch64': kernel}
            }
            expected = {
                '%s_ramdisk' % mode: ramdisk,
                '%s_kernel' % mode: kernel
            }

            self.config(group='conductor', **config)

            image_info = redfish_boot._parse_driver_info(task.node)

            for key, value in expected.items():
                self.assertEqual(value, image_info[key])

    def test_parse_driver_info_choose_by_arch_deploy(self):
        self._test_parse_driver_info_choose_by_arch()

    def test_parse_driver_info_choose_by_arch_rescue(self):
        self._test_parse_driver_info_choose_by_arch(mode='rescue')

    def _test_parse_driver_info_choose_by_hierarchy(self, mode='deploy',
                                                    set_dinfo=False):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            kname = '%s_kernel' % mode
            rname = '%s_ramdisk' % mode
            ramdisk = 'glance://def_%s_ramdisk_uuid' % mode
            kernel = 'glance://def_%s_kernel_uuid' % mode
            dinfo_ramdisk = 'glance://di_%s_ramdisk_uuid' % mode
            dinfo_kernel = 'glance://di_%s_kernel_uuid' % mode
            ramdisk_by_arch = 'glance://%s_ramdisk_by_arch_uuid' % mode
            kernel_by_arch = 'glance://%s_kernel_by_arch_uuid' % mode

            if mode == 'rescue':
                task.node.provision_state = states.RESCUING

            if set_dinfo:
                expected = {
                    kname: dinfo_kernel,
                    rname: dinfo_ramdisk
                }
                task.node.driver_info.update(expected)
            else:
                expected = {
                    rname: ramdisk,
                    kname: kernel
                }

            config = {
                '%s_kernel_by_arch' % mode: {
                    'x86_64': kernel_by_arch},
                '%s_ramdisk_by_arch' % mode: {
                    'x86_64': ramdisk_by_arch
                },
                rname: ramdisk,
                kname: kernel
            }

            self.config(group='conductor', **config)

            image_info = redfish_boot._parse_driver_info(task.node)

            for key, value in expected.items():
                self.assertEqual(value, image_info[key])

    def test_parse_driver_info_choose_by_hierarchy_deploy(self):
        self._test_parse_driver_info_choose_by_hierarchy(set_dinfo=True)

    def test_parse_driver_info_choose_by_hierarchy_rescue(self):
        self._test_parse_driver_info_choose_by_hierarchy(mode='rescue',
                                                         set_dinfo=True)

    def test_parse_deploy_info(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            task.node.instance_info.update(
                {'image_source': 'http://boot/iso',
                 'kernel': 'http://kernel/img',
                 'ramdisk': 'http://ramdisk/img'})

            actual_instance_info = redfish_boot._parse_deploy_info(task.node)

            self.assertEqual(
                'http://boot/iso', actual_instance_info['image_source'])
            self.assertEqual(
                'http://kernel/img', actual_instance_info['kernel'])
            self.assertEqual(
                'http://ramdisk/img', actual_instance_info['ramdisk'])

    def test_parse_deploy_info_exc(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            self.assertRaises(exception.MissingParameterValue,
                              redfish_boot._parse_deploy_info,
                              task.node)

    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_utils, 'parse_driver_info', autospec=True)
    def test_validate_local(self, mock_parse_driver_info, mock_get_system):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.instance_info = {}
            mock_get_system.return_value.boot.allowed_values = [
                "UefiHttp", "Hdd"]

            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )
            task.driver.boot.validate(task)

    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(redfish_utils, 'parse_driver_info', autospec=True)
    def test_validate_errors_with_lack_of_support(
            self, mock_parse_driver_info, mock_get_system):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.instance_info = {}
            mock_get_system.return_value.boot.allowed_values = ["Hdd"]

            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )
            msg = ("Node %s hardware does not support feature UefiHttp boot, "
                   "which is required based upon the requested configuration."
                   % task.node.uuid)
            self.assertRaisesRegex(
                exception.UnsupportedHardwareFeature,
                msg, task.driver.boot.validate, task)

    @mock.patch.object(redfish_boot.RedfishHttpsBoot, '_validate_hardware',
                       autospec=True)
    @mock.patch.object(deploy_utils, 'get_boot_option', lambda node: 'ramdisk')
    @mock.patch.object(redfish_utils, 'parse_driver_info', autospec=True)
    @mock.patch.object(deploy_utils, 'validate_image_properties',
                       autospec=True)
    def test_validate_kernel_ramdisk(self, mock_validate_image_properties,
                                     mock_parse_driver_info,
                                     mock_validate_hardware):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.instance_info.update(
                {'kernel': 'kernel',
                 'ramdisk': 'ramdisk',
                 'image_source': 'http://image/source'}
            )

            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            task.driver.boot.validate(task)

            mock_validate_image_properties.assert_called_once_with(
                task, mock.ANY)
            mock_validate_hardware.assert_called_once_with(mock.ANY, task)

    @mock.patch.object(redfish_boot.RedfishHttpsBoot, '_validate_hardware',
                       autospec=True)
    @mock.patch.object(deploy_utils, 'get_boot_option', lambda node: 'ramdisk')
    @mock.patch.object(redfish_utils, 'parse_driver_info', autospec=True)
    @mock.patch.object(deploy_utils, 'validate_image_properties',
                       autospec=True)
    def test_validate_boot_iso(self, mock_validate_image_properties,
                               mock_parse_driver_info,
                               mock_validate_hardware):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.instance_info.update(
                {'boot_iso': 'http://localhost/file.iso'}
            )

            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            task.driver.boot.validate(task)

            mock_validate_image_properties.assert_called_once_with(
                task, mock.ANY)
            mock_validate_hardware.assert_called_once_with(mock.ANY, task)

    @mock.patch.object(redfish_boot.RedfishHttpsBoot, '_validate_hardware',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'parse_driver_info', autospec=True)
    @mock.patch.object(deploy_utils, 'validate_image_properties',
                       autospec=True)
    def test_validate_correct_vendor(self, mock_validate_image_properties,
                                     mock_parse_driver_info,
                                     mock_validate_hardware):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.instance_info.update(
                {'kernel': 'kernel',
                 'ramdisk': 'ramdisk',
                 'image_source': 'http://image/source'}
            )

            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            task.node.properties['vendor'] = "Ironic Co."

            task.driver.boot.validate(task)
            mock_validate_hardware.assert_called_once_with(mock.ANY, task)

    @mock.patch.object(redfish_boot.RedfishHttpsBoot, '_validate_hardware',
                       autospec=True)
    @mock.patch.object(redfish_utils, 'parse_driver_info', autospec=True)
    @mock.patch.object(deploy_utils, 'validate_image_properties',
                       autospec=True)
    def test_validate_missing(self, mock_validate_image_properties,
                              mock_parse_driver_info, mock_validate_hardware):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            self.assertRaises(exception.MissingParameterValue,
                              task.driver.boot.validate, task)
            mock_validate_hardware.assert_called_once_with(mock.ANY, task)

    @mock.patch.object(redfish_utils, 'parse_driver_info', autospec=True)
    def test_validate_inspection(self, mock_parse_driver_info):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.driver_info.update(
                {'deploy_kernel': 'kernel',
                 'deploy_ramdisk': 'ramdisk',
                 'bootloader': 'bootloader'}
            )

            task.driver.boot.validate_inspection(task)

            mock_parse_driver_info.assert_called_once_with(task.node)

    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(image_utils, 'prepare_deploy_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_parse_driver_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_power_action',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_ramdisk_no_debug(
            self, mock_system, mock_boot_mode_utils, mock_node_power_action,
            mock__parse_driver_info,
            mock_prepare_deploy_iso, mock_node_set_boot_device):
        self.config(debug=False)
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING

            mock__parse_driver_info.return_value = {}
            mock_prepare_deploy_iso.return_value = 'image-url'

            task.driver.boot.prepare_ramdisk(task, {})

            mock_node_power_action.assert_called_once_with(
                task, states.POWER_OFF)

            expected_params = {
                'ipa-agent-token': mock.ANY,
                'boot_method': 'vmedia',
            }

            mock_prepare_deploy_iso.assert_called_once_with(
                task, expected_params, 'deploy', {})

            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.UEFIHTTP, False)

            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)

    @mock.patch.object(manager_utils, 'is_fast_track', lambda task: True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(image_utils, 'prepare_deploy_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_parse_driver_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_power_action',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_ramdisk_fast_track(
            self, mock_system, mock_boot_mode_utils, mock_node_power_action,
            mock__parse_driver_info,
            mock_prepare_deploy_iso, mock_node_set_boot_device):

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=False) as task:
            task.node.provision_state = states.DEPLOYING

            task.driver.boot.prepare_ramdisk(task, {})

            mock_node_power_action.assert_not_called()
            mock_prepare_deploy_iso.assert_not_called()
            mock_node_set_boot_device.assert_not_called()
            mock_boot_mode_utils.sync_boot_mode.assert_not_called()

    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_floppy_image', autospec=True)
    @mock.patch.object(redfish_boot, '_parse_driver_info', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_clean_up_ramdisk(
            self, mock_system, mock__parse_driver_info,
            mock_cleanup_floppy_image, mock_cleanup_iso_image):

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING
            task.node.driver_info['config_via_removable'] = True

            task.driver.boot.clean_up_ramdisk(task)

            mock_cleanup_iso_image.assert_called_once_with(task)

    @mock.patch.object(redfish_boot.RedfishHttpsBoot,
                       '_clean_up', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_parse_deploy_info', autospec=True)
    @mock.patch.object(redfish_boot, 'manager_utils', autospec=True)
    @mock.patch.object(redfish_boot, 'deploy_utils', autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_instance_normal_boot(
            self, mock_system, mock_boot_mode_utils, mock_deploy_utils,
            mock_manager_utils, mock__parse_deploy_info,
            mock_prepare_boot_iso, mock_clean_up_instance):

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING
            task.node.driver_internal_info[
                'root_uuid_or_disk_id'] = self.node.uuid

            mock_deploy_utils.get_boot_option.return_value = 'net'

            d_info = {
                'deploy_kernel': 'kernel',
                'deploy_ramdisk': 'ramdisk',
                'bootloader': 'bootloader'
            }

            mock__parse_deploy_info.return_value = d_info

            mock_prepare_boot_iso.return_value = 'image-url'

            task.driver.boot.prepare_instance(task)

            expected_params = {
                'root_uuid': self.node.uuid
            }

            mock_prepare_boot_iso.assert_called_once_with(
                task, d_info, **expected_params)

            mock_manager_utils.node_set_boot_device.assert_called_once_with(
                task, boot_devices.UEFIHTTP, persistent=True)

            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)
            csb = mock_boot_mode_utils.configure_secure_boot_if_needed
            csb.assert_called_once_with(task)

    @mock.patch.object(redfish_boot.RedfishHttpsBoot,
                       '_clean_up', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_parse_deploy_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'deploy_utils', autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_instance_ramdisk_boot(
            self, mock_system, mock_boot_mode_utils, mock_deploy_utils,
            mock_node_set_boot_device, mock__parse_deploy_info,
            mock_prepare_boot_iso, mock_clean_up_instance):

        configdrive = 'Y29udGVudA=='
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING
            task.node.driver_internal_info[
                'root_uuid_or_disk_id'] = self.node.uuid
            task.node.instance_info['configdrive'] = configdrive

            mock_deploy_utils.get_boot_option.return_value = 'ramdisk'

            d_info = {
                'deploy_kernel': 'kernel',
                'deploy_ramdisk': 'ramdisk',
                'bootloader': 'bootloader'
            }
            mock__parse_deploy_info.return_value = d_info

            mock_prepare_boot_iso.return_value = 'image-url'

            task.driver.boot.prepare_instance(task)

            mock_clean_up_instance.assert_called_once_with(mock.ANY, task)

            mock_prepare_boot_iso.assert_called_once_with(task, d_info)

            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.UEFIHTTP, persistent=True)

            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)

    @mock.patch.object(redfish_boot.RedfishHttpsBoot,
                       '_clean_up', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_parse_deploy_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'deploy_utils', autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_instance_ramdisk_boot_iso(
            self, mock_system, mock_boot_mode_utils, mock_deploy_utils,
            mock_node_set_boot_device, mock__parse_deploy_info,
            mock_prepare_boot_iso,
            mock_clean_up_instance):

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING
            task.node.driver_internal_info[
                'root_uuid_or_disk_id'] = self.node.uuid
            task.node.instance_info['configdrive'] = None

            mock_deploy_utils.get_boot_option.return_value = 'ramdisk'

            d_info = {
                'deploy_kernel': 'kernel',
                'deploy_ramdisk': 'ramdisk',
                'bootloader': 'bootloader'
            }

            mock__parse_deploy_info.return_value = d_info
            mock_prepare_boot_iso.return_value = 'image-url'

            task.driver.boot.prepare_instance(task)

            mock_prepare_boot_iso.assert_called_once_with(task, d_info)

            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.UEFIHTTP, persistent=True)

            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)

    @mock.patch.object(image_utils, 'cleanup_disk_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_parse_deploy_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'deploy_utils', autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_instance_ramdisk_boot_iso_boot(
            self, mock_system, mock_boot_mode_utils, mock_deploy_utils,
            mock_node_set_boot_device, mock__parse_deploy_info,
            mock_prepare_boot_iso,
            mock_image_cleanup, mock_disk_cleanup):

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING
            i_info = task.node.instance_info
            i_info['boot_iso'] = "super-magic"
            del i_info['configdrive']
            task.node.instance_info = i_info
            mock_deploy_utils.get_boot_option.return_value = 'ramdisk'
            mock__parse_deploy_info.return_value = {}

            mock_prepare_boot_iso.return_value = 'image-url'

            task.driver.boot.prepare_instance(task)

            mock_prepare_boot_iso.assert_called_once_with(task, {})

            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.UEFIHTTP, persistent=True)

            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)
            mock_image_cleanup.assert_called_once_with(task)
            mock_disk_cleanup.assert_not_called()

    @mock.patch.object(image_utils, 'cleanup_disk_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    @mock.patch.object(redfish_boot, '_parse_deploy_info', autospec=True)
    @mock.patch.object(redfish_boot.manager_utils, 'node_set_boot_device',
                       autospec=True)
    @mock.patch.object(redfish_boot, 'deploy_utils', autospec=True)
    @mock.patch.object(redfish_boot, 'boot_mode_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_prepare_instance_ramdisk_boot_render_configdrive(
            self, mock_system, mock_boot_mode_utils, mock_deploy_utils,
            mock_node_set_boot_device, mock__parse_deploy_info,
            mock_prepare_boot_iso,
            mock_image_cleanup, mock_disk_cleanup):

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING
            task.node.driver_internal_info[
                'root_uuid_or_disk_id'] = self.node.uuid
            task.node.instance_info['configdrive'] = {'meta_data': {}}

            mock_deploy_utils.get_boot_option.return_value = 'ramdisk'

            d_info = {
                'deploy_kernel': 'kernel',
                'deploy_ramdisk': 'ramdisk',
                'bootloader': 'bootloader'
            }
            mock__parse_deploy_info.return_value = d_info

            mock_prepare_boot_iso.return_value = 'image-url'

            task.driver.boot.prepare_instance(task)

            mock_prepare_boot_iso.assert_called_once_with(task, d_info)

            mock_node_set_boot_device.assert_called_once_with(
                task, boot_devices.UEFIHTTP, persistent=True)

            mock_boot_mode_utils.sync_boot_mode.assert_called_once_with(task)
            mock_image_cleanup.assert_called_once_with(task)
            mock_disk_cleanup.assert_not_called()

    @mock.patch.object(boot_mode_utils, 'get_boot_mode', autospec=True)
    @mock.patch.object(boot_mode_utils, 'configure_secure_boot_if_needed',
                       autospec=True)
    @mock.patch.object(boot_mode_utils, 'sync_boot_mode', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(redfish_boot, 'manager_utils', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def _test_prepare_instance_local_boot(
            self, mock_system, mock_manager_utils,
            mock_cleanup_iso_image, mock_sync_boot_mode,
            mock_secure_boot, mock_get_boot_mode):
        mock_get_boot_mode.return_value = 'bios'

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            task.node.provision_state = states.DEPLOYING
            task.node.driver_internal_info[
                'root_uuid_or_disk_id'] = self.node.uuid

            task.driver.boot.prepare_instance(task)

            mock_manager_utils.node_set_boot_device.assert_called_once_with(
                task, boot_devices.DISK, persistent=True)
            mock_cleanup_iso_image.assert_called_once_with(task)
            mock_sync_boot_mode.assert_called_once_with(task)
            mock_secure_boot.assert_called_once_with(task)

    def test_prepare_instance_local_whole_disk_image(self):
        self.node.driver_internal_info = {'is_whole_disk_image': True}
        self.node.save()
        self._test_prepare_instance_local_boot()

    def test_prepare_instance_local_boot_option(self):
        instance_info = self.node.instance_info
        instance_info['capabilities'] = '{"boot_option": "local"}'
        self.node.instance_info = instance_info
        self.node.save()
        self._test_prepare_instance_local_boot()

    @mock.patch.object(boot_mode_utils, 'deconfigure_secure_boot_if_needed',
                       autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def _test_clean_up_instance(self, mock_system, mock_cleanup_iso_image,
                                mock_secure_boot):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:

            task.driver.boot.clean_up_instance(task)

            mock_cleanup_iso_image.assert_called_once_with(task)
            mock_secure_boot.assert_called_once_with(task)

    def test_clean_up_instance_only_cdrom(self):
        self._test_clean_up_instance()

    def test_clean_up_instance_cdrom_and_floppy(self):
        driver_info = self.node.driver_info
        driver_info['config_via_removable'] = True
        self.node.driver_info = driver_info
        self.node.save()
        self._test_clean_up_instance()

    @mock.patch.object(boot_mode_utils, 'deconfigure_secure_boot_if_needed',
                       autospec=True)
    @mock.patch.object(deploy_utils, 'get_boot_option', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_disk_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_clean_up_instance_ramdisk(self, mock_system,
                                       mock_cleanup_iso_image,
                                       mock_cleanup_disk_image,
                                       mock_get_boot_option,
                                       mock_secure_boot):

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_get_boot_option.return_value = 'ramdisk'

            task.driver.boot.clean_up_instance(task)

            mock_cleanup_iso_image.assert_called_once_with(task)

            mock_secure_boot.assert_called_once_with(task)
            mock_cleanup_disk_image.assert_not_called()


class RedfishVirtualMediaBootViaSystemTestCase(db_base.DbTestCase):

    def setUp(self):
        super(RedfishVirtualMediaBootViaSystemTestCase, self).setUp()
        self.config(enabled_hardware_types=['redfish'],
                    enabled_power_interfaces=['redfish'],
                    enabled_boot_interfaces=['redfish-virtual-media'],
                    enabled_management_interfaces=['redfish'],
                    enabled_inspect_interfaces=['redfish'],
                    enabled_bios_interfaces=['redfish'])
        self.node = obj_utils.create_test_node(
            self.context, driver='redfish', driver_info=INFO_DICT)

    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_anew(self, mock_system, mock_vmd_sys):

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmd_sys.return_value = True
            mock_vmedia_cd = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_floppy = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_FLOPPY])

            mock_manager = mock.MagicMock()

            mock_system.return_value.virtual_media.get_members.return_value = [
                mock_vmedia_cd, mock_vmedia_floppy]

            redfish_boot._insert_vmedia(
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

            mock_vmedia_cd.insert_media.assert_called_once_with(
                'img-url', inserted=True, write_protected=True)

            self.assertFalse(mock_vmedia_floppy.insert_media.call_count)

    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_anew_dvd(self, mock_system, mock_vmd_sys):
        mock_vmd_sys.return_value = True
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmedia_dvd = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_DVD])

            mock_manager = mock.MagicMock()

            mock_system.return_value.virtual_media.get_members.return_value = [
                mock_vmedia_dvd]

            redfish_boot._insert_vmedia(
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

            mock_vmedia_dvd.insert_media.assert_called_once_with(
                'img-url', inserted=True, write_protected=True)

    @mock.patch('time.sleep', lambda *args, **kwargs: None)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_anew_dvd_retry(self, mock_system, mock_vmd_sys):

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmd_sys.return_value = True
            mock_vmedia_dvd_1 = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_DVD])

            mock_vmedia_dvd_2 = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_DVD])

            mock_manager = mock.MagicMock()

            def clear_and_raise(*args, **kwargs):
                mock_vmedia_dvd_1.insert_media.side_effect = None
                raise sushy.exceptions.BadRequestError(
                    "POST", 'img-url', mock.MagicMock())
            mock_vmedia_dvd_1.insert_media.side_effect = clear_and_raise
            mock_system.return_value.virtual_media.get_members.return_value = [
                mock_vmedia_dvd_1, mock_vmedia_dvd_2]

            redfish_boot._insert_vmedia(
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

            self.assertEqual(mock_vmedia_dvd_2.insert_media.call_count, 1)

    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_already_inserted(self, mock_sys, mock_vmd_sys):
        # A stale "inserted" state reporting the same (UUID-derived) image URL
        # must not be trusted: eject and re-insert so the node never boots
        # with nothing mounted.
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmd_sys.return_value = False
            mock_vmedia_cd = mock.MagicMock(
                inserted=True,
                image='img-url',
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_manager = mock.MagicMock()

            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_cd]

            redfish_boot._insert_vmedia(
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

            self.assertEqual(1, mock_vmedia_cd.eject_media.call_count)
            mock_vmedia_cd.insert_media.assert_called_once_with(
                'img-url', inserted=True, write_protected=True)

    @mock.patch('time.sleep', lambda *args, **kwargs: None)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_while_ejecting(self, mock_system, mock_vmd_sys):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmd_sys.return_value = True
            mock_vmedia_cd = mock.MagicMock(
                inserted=False,
                image='img-url',
                media_types=[sushy.VIRTUAL_MEDIA_CD],
            )
            mock_manager = mock.MagicMock()

            mock_response = mock.MagicMock()
            mock_response.json.return_value = {
                "error": {"message": "Device is ejecting"}
            }

            mock_vmedia_cd.insert_media.side_effect = mock_response
            mock_system.return_value.virtual_media.get_members.return_value = [
                mock_vmedia_cd]

            redfish_boot._insert_vmedia(
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

            self.assertEqual(mock_vmedia_cd.insert_media.call_count, 1)

    @mock.patch('time.sleep', lambda *args, **kwargs: None)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test__insert_vmedia_bad_device(self, mock_sys, mock_vmd_sys):
        mock_vmd_sys.return_value = True
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmedia_floppy = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_FLOPPY])
            mock_system = mock.MagicMock()
            mock_manager = mock.MagicMock()

            mock_system.virtual_media.get_members.return_value = [
                mock_vmedia_floppy]

            self.assertRaises(
                exception.InvalidParameterValue,
                redfish_boot._insert_vmedia,
                task, [mock_manager], 'img-url', sushy.VIRTUAL_MEDIA_CD)

    @mock.patch.object(image_utils, 'cleanup_disk_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_boot, 'redfish_utils', autospec=True)
    def test_eject_vmedia_everything(self, mock_redfish_utils, mock_vmd_sys,
                                     mock_cleanup_iso, mock_cleanup_disk):
        mock_vmd_sys.return_value = True
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmedia_cd = mock.MagicMock(
                inserted=True,
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_floppy = mock.MagicMock(
                inserted=True,
                media_types=[sushy.VIRTUAL_MEDIA_FLOPPY])
            mock_vmedia_dvd = mock.MagicMock(
                inserted=True,
                media_types=[sushy.VIRTUAL_MEDIA_DVD])

            mock_manager = mock.MagicMock()
            mock_system = mock.MagicMock()

            mock_redfish_utils.get_system.return_value = mock_system
            mock_system.managers = [
                mock_manager]

            mock_system.virtual_media.get_members.return_value = [
                mock_vmedia_cd, mock_vmedia_floppy, mock_vmedia_dvd]

            redfish_boot.eject_vmedia(task)

            mock_vmedia_cd.eject_media.assert_called_once_with()
            mock_vmedia_floppy.eject_media.assert_called_once_with()
            mock_vmedia_dvd.eject_media.assert_called_once_with()
            mock_cleanup_iso.assert_called_once_with(task)
            mock_cleanup_disk.assert_called_once_with(task,
                                                      prefix='configdrive')

    @mock.patch.object(image_utils, 'cleanup_disk_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_manager', autospec=True)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_boot, 'redfish_utils', autospec=True)
    def test_eject_vmedia_from_all_resources(self, mock_redfish_utils,
                                             mock_vmd_sys, mock_vmd_mg,
                                             mock_cleanup_iso,
                                             mock_cleanup_disk):
        mock_vmd_sys.return_value = True
        mock_vmd_mg.return_value = True
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmedia_cd = mock.MagicMock(
                inserted=True,
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_floppy = mock.MagicMock(
                inserted=True,
                media_types=[sushy.VIRTUAL_MEDIA_FLOPPY])
            mock_vmedia_dvd = mock.MagicMock(
                inserted=True,
                media_types=[sushy.VIRTUAL_MEDIA_DVD])

            mock_manager = mock.MagicMock()
            mock_system = mock.MagicMock()

            mock_redfish_utils.get_system.return_value = mock_system
            mock_system.managers = [
                mock_manager]

            mock_system.virtual_media.get_members.return_value = [
                mock_vmedia_floppy, mock_vmedia_dvd]
            mock_manager.virtual_media.get_members.return_value = [
                mock_vmedia_cd]

            redfish_boot.eject_vmedia(task)

            mock_vmedia_cd.eject_media.assert_called_once_with()
            mock_vmedia_floppy.eject_media.assert_called_once_with()
            mock_vmedia_dvd.eject_media.assert_called_once_with()
            mock_cleanup_iso.assert_called_once_with(task)
            mock_cleanup_disk.assert_called_once_with(task,
                                                      prefix='configdrive')

    @mock.patch.object(image_utils, 'cleanup_disk_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_boot, 'redfish_utils', autospec=True)
    def test_eject_vmedia_specific(self, mock_redfish_utils, mock_vmd_sys,
                                   mock_cleanup_iso, mock_cleanup_disk):
        mock_vmd_sys.return_value = True
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmedia_cd = mock.MagicMock(
                inserted=True,
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_floppy = mock.MagicMock(
                inserted=True,
                media_types=[sushy.VIRTUAL_MEDIA_FLOPPY])

            mock_system = mock.MagicMock()
            mock_manager = mock.MagicMock()

            mock_redfish_utils.get_system.return_value = mock_system
            mock_system.managers = [
                mock_manager]
            mock_system.virtual_media.get_members.return_value = [
                mock_vmedia_cd, mock_vmedia_floppy]

            redfish_boot.eject_vmedia(task, sushy.VIRTUAL_MEDIA_CD)

            mock_vmedia_cd.eject_media.assert_called_once_with()
            self.assertFalse(mock_vmedia_floppy.eject_media.call_count)
            mock_cleanup_iso.assert_called_once_with(task)
            mock_cleanup_disk.assert_not_called()

    @mock.patch.object(image_utils, 'cleanup_disk_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(redfish_boot, 'redfish_utils', autospec=True)
    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_boot.LOG, 'debug', autospec=True)
    @mock.patch.object(redfish_boot.LOG, 'info', autospec=True)
    def test_eject_vmedia_with_dvd_cisco_ucs(self, mock_log_info,
                                             mock_log_debug,
                                             mock_vmd_sys,
                                             mock_redfish_utils,
                                             mock_cleanup_iso,
                                             mock_cleanup_disk):
        mock_vmd_sys.return_value = True
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmedia_dvd_1 = mock.MagicMock(
                inserted=True,
                media_types=[sushy.VIRTUAL_MEDIA_DVD])
            mock_vmedia_dvd_2 = mock.MagicMock(
                inserted=True,
                media_types=[sushy.VIRTUAL_MEDIA_DVD])

            mock_system = mock.MagicMock()
            mock_manager = mock.MagicMock()

            mock_redfish_utils.get_system.return_value = mock_system
            mock_system.managers = [
                mock_manager]
            mock_system.virtual_media.get_members.return_value = [
                mock_vmedia_dvd_1, mock_vmedia_dvd_2]

            redfish_boot.eject_vmedia(task, sushy.VIRTUAL_MEDIA_CD)

            mock_vmedia_dvd_1.eject_media.assert_called_once_with()
            mock_vmedia_dvd_2.eject_media.assert_called_once_with()

            self.assertEqual(mock_log_info.call_count, 2)
            self.assertEqual(mock_log_debug.call_count, 3)
            mock_cleanup_iso.assert_called_once_with(task)
            mock_cleanup_disk.assert_not_called()

    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_boot, 'redfish_utils', autospec=True)
    def test_eject_vmedia_not_inserted(self, mock_redfish_utils, mock_vmd_sys):

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmd_sys.return_value = True
            mock_vmedia_cd = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_CD])
            mock_vmedia_floppy = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_FLOPPY])

            mock_manager = mock.MagicMock()
            mock_system = mock.MagicMock()

            mock_system.virtual_media.get_members.return_value = [
                mock_vmedia_cd, mock_vmedia_floppy]

            mock_redfish_utils.get_system.return_value.managers = [
                mock_manager]

            redfish_boot.eject_vmedia(task)

            self.assertFalse(mock_vmedia_cd.eject_media.call_count)
            self.assertFalse(mock_vmedia_floppy.eject_media.call_count)

    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    @mock.patch.object(redfish_boot, 'redfish_utils', autospec=True)
    def test_eject_vmedia_unknown(self, mock_redfish_utils, mock_vmd_sys):

        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:
            mock_vmd_sys.return_value = True
            mock_vmedia_cd = mock.MagicMock(
                inserted=False,
                media_types=[sushy.VIRTUAL_MEDIA_CD])

            mock_manager = mock.MagicMock()
            mock_system = mock.MagicMock()

            mock_system.virtual_media.get_members.return_value = [
                mock_vmedia_cd]

            mock_redfish_utils.get_system.return_value.managers = [
                mock_manager]

            redfish_boot.eject_vmedia(task)

            self.assertFalse(mock_vmedia_cd.eject_media.call_count)

    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    def test__has_vmedia_device(self, mock_vmd_sys):
        mock_vmd_sys.return_value = True
        mock_vmedia_cd = mock.MagicMock(
            inserted=False,
            media_types=[sushy.VIRTUAL_MEDIA_CD])
        mock_vmedia_floppy = mock.MagicMock(
            inserted=False,
            media_types=[sushy.VIRTUAL_MEDIA_FLOPPY])

        mock_manager = mock.MagicMock()

        mock_system = mock.MagicMock()
        mock_system.virtual_media.get_members.return_value = [
            mock_vmedia_cd, mock_vmedia_floppy]

        self.assertEqual(
            sushy.VIRTUAL_MEDIA_CD,
            redfish_boot._has_vmedia_device(
                [mock_manager], sushy.VIRTUAL_MEDIA_CD,
                system=mock_system))

        self.assertFalse(
            redfish_boot._has_vmedia_device(
                [mock_manager], sushy.VIRTUAL_MEDIA_CD,
                inserted=True, system=mock_system))

        self.assertFalse(
            redfish_boot._has_vmedia_device(
                [mock_manager], sushy.VIRTUAL_MEDIA_USBSTICK,
                system=mock_system))

    @mock.patch.object(redfish_boot, '_has_vmedia_via_systems', autospec=True)
    def test__has_vmedia_device_inserted(self, mock_vmd_sys):
        mock_vmd_sys.return_value = True
        mock_vmedia_cd = mock.MagicMock(
            inserted=False,
            media_types=[sushy.VIRTUAL_MEDIA_CD])
        mock_vmedia_floppy = mock.MagicMock(
            inserted=True,
            media_types=[sushy.VIRTUAL_MEDIA_FLOPPY])

        mock_manager = mock.MagicMock()
        mock_system = mock.MagicMock()
        mock_system.virtual_media.get_members.return_value = [
            mock_vmedia_cd, mock_vmedia_floppy]

        self.assertEqual(
            sushy.VIRTUAL_MEDIA_FLOPPY,
            redfish_boot._has_vmedia_device(
                [mock_manager], sushy.VIRTUAL_MEDIA_FLOPPY,
                inserted=True, system=mock_system))

    def test__insert_vmedia_in_resource_skips_unacceptable_ids(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:

            # Mock the boot interface to return acceptable_id "1"
            task.driver.boot._get_acceptable_media_id = mock.MagicMock(
                return_value="1")

            # Create two virtual media devices with IDs "2" and "3"
            mock_vmedia_2 = mock.MagicMock()
            mock_vmedia_2.identity = "2"
            mock_vmedia_2.media_types = [sushy.VIRTUAL_MEDIA_CD]
            mock_vmedia_2.inserted = False

            mock_vmedia_3 = mock.MagicMock()
            mock_vmedia_3.identity = "3"
            mock_vmedia_3.media_types = [sushy.VIRTUAL_MEDIA_CD]
            mock_vmedia_3.inserted = False

            # Mock resource with virtual media collection
            mock_resource = mock.MagicMock()
            mock_resource.virtual_media.get_members.return_value = [
                mock_vmedia_2, mock_vmedia_3
            ]

            # Create error messages list
            err_msgs = []

            # Call _insert_vmedia_in_resource
            result = redfish_boot._insert_vmedia_in_resource(
                task, mock_resource, 'http://example.com/boot.iso',
                sushy.VIRTUAL_MEDIA_CD, err_msgs)

            # Should return False since no acceptable media found
            self.assertFalse(result)

            # Verify that _get_acceptable_media_id was called
            task.driver.boot._get_acceptable_media_id.assert_called_once_with(
                task, mock_resource)

            # Verify that no insert_media was called on either device
            # since they were skipped due to unacceptable IDs
            mock_vmedia_2.insert_media.assert_not_called()
            mock_vmedia_3.insert_media.assert_not_called()

    def test__insert_vmedia_in_resource_uses_acceptable_id(self):
        with task_manager.acquire(self.context, self.node.uuid,
                                  shared=True) as task:

            # Mock the boot interface to return acceptable_id "1"
            task.driver.boot._get_acceptable_media_id = mock.MagicMock(
                return_value="1")

            # Create two virtual media devices with IDs "2" and "1"
            mock_vmedia_2 = mock.MagicMock()
            mock_vmedia_2.identity = "2"
            mock_vmedia_2.media_types = [sushy.VIRTUAL_MEDIA_CD]
            mock_vmedia_2.inserted = False

            mock_vmedia_1 = mock.MagicMock()
            mock_vmedia_1.identity = "1"
            mock_vmedia_1.media_types = [sushy.VIRTUAL_MEDIA_CD]
            mock_vmedia_1.inserted = False

            # Mock resource with virtual media collection
            mock_resource = mock.MagicMock()
            mock_resource.virtual_media.get_members.return_value = [
                mock_vmedia_2, mock_vmedia_1
            ]

            # Create error messages list
            err_msgs = []

            # Call _insert_vmedia_in_resource
            result = redfish_boot._insert_vmedia_in_resource(
                task, mock_resource, 'http://example.com/boot.iso',
                sushy.VIRTUAL_MEDIA_CD, err_msgs)

            # Should return True since acceptable media was found and used
            self.assertTrue(result)

            # Verify that _get_acceptable_media_id was called
            task.driver.boot._get_acceptable_media_id.assert_called_once_with(
                task, mock_resource)

            # Verify that first device was skipped (ID "2" != acceptable "1")
            mock_vmedia_2.insert_media.assert_not_called()

            # Verify that second device was used (ID "1" == acceptable "1")
            mock_vmedia_1.insert_media.assert_called_once_with(
                'http://example.com/boot.iso', inserted=True,
                write_protected=True)
