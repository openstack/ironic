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

import time
from urllib.parse import urlparse

from oslo_log import log
from oslo_utils import timeutils
import sushy

from ironic.common import async_steps
from ironic.common import exception
from ironic.common.i18n import _
from ironic.common import metrics_utils
from ironic.common import states
from ironic.conductor import periodics
from ironic.conductor import utils as manager_utils
from ironic.conf import CONF
from ironic.drivers import base
from ironic.drivers.modules import deploy_utils
from ironic.drivers.modules.drac import firmware as drac_fw
from ironic.drivers.modules.redfish import firmware_utils
from ironic.drivers.modules.redfish import utils as redfish_utils
from ironic import objects

LOG = log.getLogger(__name__)

METRICS = metrics_utils.get_metrics_logger(__name__)

# Temporary field names stored in node.driver_internal_info
BMC_FW_VERSION_BEFORE_UPDATE = 'bmc_fw_version_before_update'
FIRMWARE_REBOOT_REQUESTED = 'firmware_reboot_requested'
# The Dell Lifecycle Controller jobs that must finish before the firmware
# applied by a reboot counts as applied: that of the update the node is
# rebooted for, and those of earlier updates whose reboot was deferred
# until then. Kept at node level, as an update whose reboot is deferred
# has left the update list by the time that reboot happens. Removed once
# they have finished.
FIRMWARE_LC_JIDS = 'firmware_lc_jids'

# Temporary field names stored in fw_upd/current_update settings dict
NIC_NEEDS_POST_COMPLETION_REBOOT = 'nic_needs_post_completion_reboot'
NIC_STARTING_TIMESTAMP = 'nic_starting_timestamp'
NIC_REBOOT_TRIGGERED = 'nic_reboot_triggered'
BIOS_REBOOT_TRIGGERED = 'bios_reboot_triggered'
BMC_UPDATE_COMPLETED = 'bmc_update_completed'
# What is known about the reboot applying an update; see _reboot_to_apply.
VERIFY = 'verify'
# Its fields:
# When the reboot was requested, then when it was carried out.
VERIFY_REBOOT_TIME = 'reboot_time'
# The boot markers read before the reboot.
VERIFY_BEFORE = 'before'
# Whether the host has been seen to reset since the reboot.
VERIFY_NEW_BOOT = 'new_boot'
# Whether the boot check, one part of the verification, has passed.
# BootProgress can change again afterwards, e.g. while Lifecycle Controller
# jobs finish, so the result is kept rather than checked again.
VERIFY_BOOT_PASSED = 'boot_passed'
# The firmware version from before the update, where the node reports no
# BootProgress: a different version read since the reboot shows the
# firmware applied.
VERIFY_VERSION_BEFORE = 'version_before'

# The BIOS or NIC firmware version read before the update was submitted.
# Some BMCs, such as sushy-tools, report the new version as soon as the
# update task completes, before the reboot that applies it.
VERSION_BEFORE_UPDATE = 'version_before_update'

# Redfish task states of a task that has not finished.
_TASK_IN_PROGRESS = (sushy.TASK_STATE_NEW, sushy.TASK_STATE_RUNNING,
                     sushy.TASK_STATE_STARTING, sushy.TASK_STATE_PENDING)


def _name(value):
    """The Redfish name of a sushy enum value, for messages."""
    return getattr(value, 'value', value)


class RedfishFirmware(base.FirmwareInterface):

    _FW_SETTINGS_ARGSINFO: dict[str, base.ArgInfo] = {
        'settings': {
            'description': (
                'A list of dicts with firmware components to be updated'
            ),
            'required': True
        }
    }

    def get_properties(self):
        """Return the properties of the interface.

        :returns: dictionary of <property name>:<property description> entries.
        """
        return redfish_utils.COMMON_PROPERTIES.copy()

    def validate(self, task):
        """Validates the driver information needed by the redfish driver.

        :param task: a TaskManager instance containing the node to act on.
        :raises: InvalidParameterValue on malformed parameter(s)
        :raises: MissingParameterValue on missing parameter(s)
        """
        redfish_utils.parse_driver_info(task.node)

    def _read_firmware_components(self, task, system=None, types=None):
        """Read the firmware components of a node, with their versions.

        :param task: a TaskManager instance.
        :param system: the sushy System of the node, if already read.
        :param types: the component types to read, among
            ``redfish_utils.BIOS``, ``redfish_utils.BMC`` and
            ``redfish_utils.NIC``, or None to read them all.
        :returns: a list of dicts with the ``component``, its
            ``current_version``, ``vendor``, ``model`` and
            ``serial_number``.
        """
        settings = []
        # NOTE(iurygregory): currently we will only retrieve BIOS and BMC
        # firmware information through the redfish system and manager.

        if system is None:
            system = redfish_utils.get_system(task.node)

        if types is None or redfish_utils.BIOS in types:
            if system.bios_version:
                bios_fw = {'component': redfish_utils.BIOS,
                           'current_version': system.bios_version,
                           'vendor': None, 'model': None,
                           'serial_number': None}
                settings.append(bios_fw)
            else:
                LOG.debug('Could not retrieve BiosVersion in node '
                          '%(node_uuid)s system %(system)s',
                          {'node_uuid': task.node.uuid,
                           'system': system.identity})

        # NOTE(iurygregory): normally we only relay on the System to
        # perform actions, but to retrieve the BMC Firmware we need to
        # access the Manager.
        if types is None or redfish_utils.BMC in types:
            try:
                manager = redfish_utils.get_manager(task.node, system)
                if manager.firmware_version:
                    bmc_fw = {'component': redfish_utils.BMC,
                              'current_version': manager.firmware_version,
                              'vendor': None,
                              'model': manager.model,
                              'serial_number': None}
                    settings.append(bmc_fw)
                else:
                    LOG.debug('Could not retrieve FirmwareVersion in node '
                              '%(node_uuid)s manager %(manager)s',
                              {'node_uuid': task.node.uuid,
                               'manager': manager.identity})
            except exception.RedfishError:
                LOG.warning('No manager available to retrieve Firmware '
                            'from the bmc of node %s', task.node.uuid)

        if types is None or redfish_utils.NIC in types:
            nic_components = None
            try:
                nic_components = self.retrieve_nic_components(task, system)
            except (exception.RedfishError,
                    sushy.exceptions.BadRequestError,
                    sushy.exceptions.MissingAttributeError) as e:
                # NOTE(janders) if an exception is raised, log a warning
                # with exception details. This is important for HP hardware
                # which at the time of writing this are known to return 400
                # responses to GET NetworkAdapters while OS isn't fully booted
                LOG.warning('Unable to access NetworkAdapters on node '
                            '%(node_uuid)s, Error: %(error)s',
                            {'node_uuid': task.node.uuid, 'error': e})
            # NOTE(janders) if no exception is raised but no NICs are returned,
            # state that clearly but in a lower severity message
            if nic_components == []:
                LOG.debug('Could not retrieve Firmware Package Version from '
                          'NetworkAdapters on node %(node_uuid)s',
                          {'node_uuid': task.node.uuid})
            elif nic_components:
                settings.extend(nic_components)

        return settings

    @METRICS.timer('RedfishFirmware.cache_firmware_components')
    @base.clean_step(priority=0, requires_ramdisk=False)
    @base.service_step(priority=0, requires_ramdisk=False)
    def cache_firmware_components(self, task):
        """Store or update Firmware Components on the given node.

        This method stores Firmware Components to the firmware_information
        table, including when explicitly requested as a clean or service step.
        It reads Redfish without installing firmware or changing power state.

        :param task: a TaskManager instance.
        :raises: UnsupportedDriverExtension, if the node's driver doesn't
            support getting Firmware Components from bare metal.
        """

        node_id = task.node.id
        settings = self._read_firmware_components(task)

        if not settings:
            error_msg = (_('Cannot retrieve firmware for node %s: no '
                           'supported components') % task.node.uuid)
            LOG.error(error_msg)
            raise exception.UnsupportedDriverExtension(error_msg)

        create_list, update_list, nochange_list = (
            objects.FirmwareComponentList.sync_firmware_components(
                task.context, node_id, settings))

        if create_list:
            for new_fw in create_list:
                new_fw_cmp = objects.FirmwareComponent(
                    task.context,
                    node_id=node_id,
                    component=new_fw['component'],
                    current_version=new_fw['current_version'],
                    vendor=new_fw.get('vendor'),
                    model=new_fw.get('model'),
                    serial_number=new_fw.get('serial_number'),
                )
                new_fw_cmp.create()
        if update_list:
            for up_fw in update_list:
                up_fw_cmp = objects.FirmwareComponent.get(
                    task.context,
                    node_id=node_id,
                    name=up_fw['component']
                )
                if up_fw_cmp.current_version != up_fw.get('current_version'):
                    up_fw_cmp.last_version_flashed = up_fw.get(
                        'current_version')
                    up_fw_cmp.current_version = up_fw.get('current_version')
                up_fw_cmp.vendor = up_fw.get('vendor')
                up_fw_cmp.model = up_fw.get('model')
                up_fw_cmp.serial_number = up_fw.get('serial_number')
                up_fw_cmp.save()

    def retrieve_nic_components(self, task, system):
        """Helper function to retrieve all NICs components on a given node.

        :param task: a TaskManager instance.
        :param system: a Redfish System object
        :returns: a list of NIC components
        """
        nic_list = []
        try:
            chassis = redfish_utils.get_chassis(task.node, system)
        except exception.RedfishError:
            LOG.debug('No chassis available to retrieve NetworkAdapters '
                      'firmware information on node %(node_uuid)s',
                      {'node_uuid': task.node.uuid})
            return nic_list

        try:
            network_adapters = chassis.network_adapters
            if network_adapters is None:
                LOG.debug('NetworkAdapters not available on chassis for '
                          'node %(node_uuid)s',
                          {'node_uuid': task.node.uuid})
                return nic_list
            adapters = network_adapters.get_members()
        except sushy.exceptions.MissingAttributeError:
            LOG.debug('NetworkAdapters not available on chassis for '
                      'node %(node_uuid)s',
                      {'node_uuid': task.node.uuid})
            return nic_list

        for net_adp in adapters:
            for net_adp_ctrl in net_adp.controllers:
                fw_pkg_v = net_adp_ctrl.firmware_package_version
                if not fw_pkg_v:
                    continue

                if net_adp.serial_number:
                    net_adp_id = net_adp.serial_number
                    LOG.debug('Using SerialNumber %(serial_number)s for '
                              'NetworkAdapter %(net_adp_id)s',
                              {'serial_number': net_adp.serial_number,
                               'net_adp_id': net_adp.identity})
                else:
                    net_adp_id = net_adp.identity
                    LOG.debug('Using Identity %(identity)s for '
                              'NetworkAdapter %(net_adp_id)s',
                              {'identity': net_adp.identity,
                               'net_adp_id': net_adp.identity})

                net_adp_fw = {
                    'component': (
                        redfish_utils.NIC_COMPONENT_PREFIX
                        + net_adp_id),
                    'current_version': fw_pkg_v,
                    'vendor': net_adp.manufacturer,
                    'model': net_adp.model,
                    'serial_number': net_adp.serial_number,
                }
                nic_list.append(net_adp_fw)

        return nic_list

    @METRICS.timer('RedfishFirmware.update')
    @base.deploy_step(priority=0, abortable=False,
                      argsinfo=_FW_SETTINGS_ARGSINFO)
    @base.clean_step(priority=0, abortable=False,
                     argsinfo=_FW_SETTINGS_ARGSINFO,
                     requires_ramdisk=False)
    @base.service_step(priority=0, abortable=False,
                       argsinfo=_FW_SETTINGS_ARGSINFO,
                       requires_ramdisk=False)
    def update(self, task, settings):
        """Update the Firmware on the node using the settings for components.

        :param task: a TaskManager instance.
        :param settings: a list of dictionaries, each dictionary contains the
            component name and the url that will be used to update the
            firmware.
        :raises: UnsupportedDriverExtension, if the node's driver doesn't
            support update via the interface.
        :raises: InvalidParameterValue, if validation of the settings fails.
        :raises: MissingParamterValue, if some required parameters are
            missing.
        :returns: states.CLEANWAIT if Firmware update with the settings is in
            progress asynchronously of None if it is complete.
        """
        firmware_utils.validate_firmware_interface_update_args(settings)
        node = task.node
        update_service = redfish_utils.get_update_service(node)

        LOG.debug('Updating Firmware on node %(node_uuid)s with settings '
                  '%(settings)s',
                  {'node_uuid': node.uuid, 'settings': settings})
        # Clean any stale temp fields from previous steps. They are kept
        # between the components of this step: a reboot requested by one
        # component may be carried out after later components, and must
        # not be forgotten when the next component is submitted.
        self._clean_temp_fields(node)
        self._record_version_before_update(task, settings[0])
        self._execute_firmware_update(node, update_service, settings)

        # Store updated settings and start time for overall timeout tracking
        node.set_driver_internal_info('redfish_fw_updates', settings)
        node.set_driver_internal_info(
            'redfish_fw_update_start_time',
            timeutils.utcnow().isoformat())
        node.save()

        # Return wait state to keep the step active and let polling handle
        # the monitoring and eventual completion/reboot
        return async_steps.get_return_state(node)

    def _clean_temp_fields(self, node):
        """Clean up temporary fields used during firmware update monitoring.

        This ensures no stale data interferes with new firmware updates.

        :param node: the Ironic node object
        """
        # BMC-related temp fields
        node.del_driver_internal_info(BMC_FW_VERSION_BEFORE_UPDATE)
        # General firmware temp fields
        node.del_driver_internal_info(FIRMWARE_REBOOT_REQUESTED)
        node.del_driver_internal_info(FIRMWARE_LC_JIDS)

    def _setup_bmc_update_monitoring(self, node, fw_upd):
        """Set up monitoring for BMC firmware update.

        BMC updates do not reboot immediately. Instead, we check the BMC
        version periodically. If the version changed, we continue without
        reboot. If timeout expires without version change, we trigger a reboot.

        :param node: the Ironic node object
        :param fw_upd: firmware update settings dict
        """
        # Record current BMC version before update
        try:
            system = redfish_utils.get_system(node)
            manager = redfish_utils.get_manager(node, system)
            current_bmc_version = manager.firmware_version
            node.set_driver_internal_info(
                BMC_FW_VERSION_BEFORE_UPDATE, current_bmc_version)
            LOG.debug('BMC version before update for node %(node)s: '
                      '%(version)s',
                      {'node': node.uuid, 'version': current_bmc_version})
        except Exception as e:
            LOG.warning('Could not read BMC version before update for '
                        'node %(node)s: %(error)s',
                        {'node': node.uuid, 'error': e})

        LOG.info('BMC firmware update for node %(node)s. '
                 'Monitoring BMC version instead of immediate reboot.',
                 {'node': node.uuid})

        # Use wait_interval or default reboot delay
        wait_interval = fw_upd.get('wait')
        if wait_interval is None:
            wait_interval = CONF.redfish.firmware_update_reboot_delay
        fw_upd['wait'] = wait_interval
        # Set wait_start_time for polling interval and bmc_check_start_time
        # for total timeout tracking (wait_start_time gets updated each poll)
        start_time = str(timeutils.utcnow().isoformat())
        fw_upd['wait_start_time'] = start_time
        fw_upd['bmc_check_start_time'] = start_time
        # Mark this as a BMC update so we can handle timeouts properly
        fw_upd['component_type'] = redfish_utils.BMC

        # BMC: Set async flags without immediate reboot
        deploy_utils.set_async_step_flags(
            node,
            reboot=False,
            polling=True
        )

    def _setup_nic_update_monitoring(self, node):
        """Set up monitoring for NIC firmware update.

        NIC firmware behavior varies by hardware. Some NICs update immediately,
        some need reboot to start. The handler will wait 30s and decide whether
        to reboot.

        :param node: the Ironic node object
        """
        LOG.info('NIC firmware update for node %(node)s. Will monitor '
                 'task state to determine if reboot is needed.',
                 {'node': node.uuid})

        # NIC: Set async flags with reboot disabled
        # The task monitoring logic (_handle_nic_task_starting) will decide
        # whether to trigger a reboot after observing the task state.
        deploy_utils.set_async_step_flags(
            node,
            reboot=False,
            polling=True
        )

    def _setup_bios_update_monitoring(self, node):
        """Set up monitoring for BIOS firmware update.

        BIOS updates require a reboot to apply, so we trigger it as soon
        as the update task begins rather than waiting for completion.

        :param node: the Ironic node object
        """
        LOG.info('BIOS firmware update for node %(node)s. Will reboot '
                 'when update task starts.',
                 {'node': node.uuid})

        # BIOS: Set async flags with reboot enabled
        deploy_utils.set_async_step_flags(
            node,
            reboot=True,
            polling=True
        )

    def _setup_default_update_monitoring(self, node, fw_upd):
        """Set up monitoring for unknown/default firmware component types.

        Default behavior for unknown component types uses standard reboot
        handling with configurable wait interval.

        :param node: the Ironic node object
        :param fw_upd: firmware update settings dict
        """
        component = fw_upd.get('component', '')
        LOG.warning(
            'Unknown component type %(component)s for node %(node)s. '
            'Using default firmware update behavior.',
            {'component': component, 'node': node.uuid})

        wait_interval = fw_upd.get('wait')
        if wait_interval is None:
            wait_interval = (
                node.driver_info.get('firmware_update_unresponsive_bmc_wait')
                or CONF.redfish.firmware_update_wait_unresponsive_bmc)
            fw_upd['wait'] = wait_interval

        # Default: Set async flags with reboot enabled
        deploy_utils.set_async_step_flags(
            node,
            reboot=True,
            polling=True
        )

    def _get_current_bmc_version(self, node):
        """Get current BMC firmware version.

        Note: BMC may be temporarily unresponsive after firmware update.
        Expected exceptions (timeouts, connection refused, HTTP errors) are
        caught and logged, returning None to indicate version unavailable.

        :param node: the Ironic node object
        :returns: Current BMC firmware version string, or None if BMC
                  is unresponsive/inaccessible
        """
        try:
            system = redfish_utils.get_system(node)
            manager = redfish_utils.get_manager(node, system)
            return manager.firmware_version
        except (exception.RedfishError,
                exception.RedfishConnectionError,
                sushy.exceptions.SushyError) as e:
            # BMC unresponsiveness is expected after firmware update
            # (timeouts, connection refused, HTTP 4xx/5xx errors)
            LOG.debug('BMC temporarily unresponsive for node %(node)s: '
                      '%(error)s', {'node': node.uuid, 'error': e})
            return None

    def _handle_bmc_update_completion(self, task, update_service,
                                      settings, current_update):
        """Handle BMC firmware update completion with version checking.

        For BMC updates, we don't reboot immediately. Instead, we check
        the BMC version periodically. If the version changed, we continue
        without reboot. If timeout expires without version change, we trigger
        a reboot.

        :param task: a TaskManager instance
        :param update_service: the sushy firmware update service
        :param settings: firmware update settings
        :param current_update: the current firmware update being processed
        """
        # Upgrade the lock to ensure we are using the latest info from
        # the node.
        task.upgrade_lock()
        node = task.node

        # Try to get current BMC version
        # Note: BMC may be unresponsive after firmware update - expected
        current_version = self._get_current_bmc_version(node)
        version_before = node.driver_internal_info.get(
            BMC_FW_VERSION_BEFORE_UPDATE)

        # If we can read the version and it changed, update is complete
        if (current_version is not None
                and version_before is not None
                and current_version != version_before):
            node.del_driver_internal_info(BMC_FW_VERSION_BEFORE_UPDATE)

            # Check if more components are pending updates after BMC update
            if len(settings) > 1:
                # More components to update - trigger reboot before continuing
                # Some hardware can only execute NIC firmware updates after
                # the host reboots following the BMC firmware update.
                LOG.info('BMC firmware update complete for node %(node)s. '
                         'More components pending - triggering reboot before '
                         'continuing to next component.',
                         {'node': node.uuid})
                if self._validate_bmc_stability(task):
                    self._reboot_to_apply(task, settings)
                return
            else:
                # Last component - no reboot needed
                # Servicing/Cleaning will trigger one.
                LOG.info('BMC firmware version for node %(node)s changed '
                         'from %(old)s to %(new)s.  Update complete last '
                         'component',
                         {'node': node.uuid, 'old': version_before,
                          'new': current_version})
                node.save()
                self._continue_updates(task, update_service, settings)
            return

        # Check if we've been checking for too long
        check_start_time = current_update.get('bmc_check_start_time')

        if check_start_time:
            check_start = timeutils.parse_isotime(check_start_time)
            elapsed_time = timeutils.utcnow(True) - check_start
            timeout = current_update.get(
                'wait', CONF.redfish.firmware_update_reboot_delay)
            if elapsed_time.seconds >= timeout:
                # Timeout: version didn't change or BMC unresponsive
                if (current_version is not None
                        and version_before is not None
                        and current_version == version_before):
                    # Version didn't change - skip reboot
                    LOG.info(
                        'BMC firmware version for node %(node)s did not '
                        'change (still %(version)s). Update appears to be '
                        'a no-op or does not require reboot. Continuing '
                        'without reboot.',
                        {'node': node.uuid, 'version': current_version})
                else:
                    # Version changed or we can't tell - reboot to apply
                    LOG.warning(
                        'BMC firmware version check timeout expired for '
                        'node %(node)s after %(elapsed)s seconds. '
                        'Will reboot to complete firmware update.',
                        {'node': node.uuid, 'elapsed': elapsed_time.seconds})
                    # Mark that reboot is needed
                    node.set_driver_internal_info(
                        FIRMWARE_REBOOT_REQUESTED, True)
                    # Enable reboot flag now that we're ready to reboot
                    deploy_utils.set_async_step_flags(
                        node,
                        reboot=True,
                        polling=True
                    )

                node.del_driver_internal_info(BMC_FW_VERSION_BEFORE_UPDATE)
                node.save()
                self._continue_updates(task, update_service, settings)
                return

        # Continue checking - set wait to check again
        wait_interval = (
            CONF.redfish.firmware_update_bmc_version_check_interval)
        current_update['wait'] = wait_interval
        current_update['wait_start_time'] = str(
            timeutils.utcnow().isoformat())
        current_update['bmc_version_checking'] = True
        node.set_driver_internal_info('redfish_fw_updates', settings)
        node.save()

        LOG.debug('BMC firmware version check continuing for node %(node)s. '
                  'Will check again in %(interval)s seconds.',
                  {'node': node.uuid, 'interval': wait_interval})

    def _handle_nic_update_completion(self, task, update_service, settings,
                                      current_update):
        """Handle NIC firmware update completion.

        For NIC updates, check if a reboot is needed based on whether the
        task went through the Running state (needs reboot after completion)
        or if reboot already occurred during the Starting phase.

        :param task: a TaskManager instance
        :param update_service: the sushy firmware update service
        :param settings: firmware update settings
        :param current_update: the current firmware update being processed
        """
        node = task.node

        # Check if reboot was actually triggered during task start
        reboot_triggered = current_update.get(NIC_REBOOT_TRIGGERED, False)
        needs_post_reboot = current_update.get(
            NIC_NEEDS_POST_COMPLETION_REBOOT, False)

        if reboot_triggered:
            LOG.info(
                'NIC firmware update task completed for node '
                '%(node)s. Reboot was triggered during update start.',
                {'node': node.uuid})

            # Clean up flags
            current_update.pop(NIC_NEEDS_POST_COMPLETION_REBOOT, None)
            current_update.pop(NIC_STARTING_TIMESTAMP, None)
            current_update.pop(NIC_REBOOT_TRIGGERED, None)
        elif needs_post_reboot:
            LOG.info(
                'NIC firmware update task completed for node '
                '%(node)s. Reboot required to apply update.',
                {'node': node.uuid})

            # Mark that reboot is needed
            self._request_reboot(node, current_update)

            # Clean up flags
            current_update.pop(NIC_NEEDS_POST_COMPLETION_REBOOT, None)
            current_update.pop(NIC_STARTING_TIMESTAMP, None)
            current_update.pop(NIC_REBOOT_TRIGGERED, None)
        else:
            # Neither flag was set - task completed before we could
            # monitor it. Assume reboot is needed for safety.
            LOG.warning(
                'NIC firmware update task completed for node '
                '%(node)s but no reboot flag was set (task may have '
                'completed very quickly). Requesting reboot to ensure '
                'firmware is applied.', {'node': node.uuid})
            # Mark that reboot is needed
            self._request_reboot(node, current_update)

        self._continue_updates(task, update_service, settings)

    def _request_reboot(self, node, fw_upd):
        """Request a reboot to apply a staged firmware update.

        The reboot may only happen after later components have been
        updated, so the Dell Lifecycle Controller job of the update is
        recorded now for that reboot to wait for.

        :param node: the Ironic node object
        :param fw_upd: the firmware update that needs the reboot
        """
        node.set_driver_internal_info(FIRMWARE_REBOOT_REQUESTED, True)
        self._record_lc_job(node, fw_upd)

    def _record_lc_job(self, node, fw_upd):
        """Record the Dell Lifecycle Controller job of a firmware update.

        The reboot that applies the update waits for the job to finish.

        :param node: the Ironic node object
        :param fw_upd: the firmware update
        """
        jid = drac_fw.jid_from_task_monitor(fw_upd.get('task_monitor'))
        if jid:
            jids = node.driver_internal_info.get(FIRMWARE_LC_JIDS, [])
            if jid not in jids:
                node.set_driver_internal_info(FIRMWARE_LC_JIDS, jids + [jid])

    def _submit_simple_update(self, node, update_service, fw_upd):
        """Submit a SimpleUpdate request and track cleanup.

        Handles systems-collection targeting, firmware file staging,
        the SimpleUpdate call, and cleanup tracking.

        :param node: the node that will have a firmware update executed.
        :param update_service: the sushy firmware update service.
        :param fw_upd: single firmware update settings dict (mutated
            in-place: task_monitor and power_timeout are added).
        :returns: task_monitor_uri string
        """
        fw_upd['power_timeout'] = CONF.redfish.firmware_update_reboot_delay

        try:
            systems_collection = redfish_utils.get_system_collection(node)
        except exception.RedfishError as e:
            LOG.error('Failed getting Redfish Systems Collection'
                      ' for node %(node)s. Error %(error)s',
                      {'node': node.uuid, 'error': e})
            raise exception.RedfishError(error=e)
        count = len(systems_collection.members_identities)
        # NOTE(janders) if we see more than one System on the BMC, assume that
        # we need to explicitly specify Target parameter when calling
        # SimpleUpdate. This is needed for compatibility with sushy-tools
        # in automated testing using VMs.
        if count > 1:
            target = node.driver_info.get('redfish_system_id')
            targets = [target]
        else:
            targets = None

        component_url, cleanup = self._stage_firmware_file(node, fw_upd)

        LOG.debug('Applying new firmware %(url)s for %(component)s on node '
                  '%(node_uuid)s',
                  {'url': fw_upd['url'], 'component': fw_upd['component'],
                   'node_uuid': node.uuid})
        try:
            if targets is not None:
                task_monitor = update_service.simple_update(component_url,
                                                            targets=targets)
            else:
                task_monitor = update_service.simple_update(component_url)
        except sushy.exceptions.MissingAttributeError as e:
            LOG.error('The attribute #UpdateService.SimpleUpdate is missing '
                      'on node %(node)s. Error: %(error)s',
                      {'node': node.uuid, 'error': e.message})
            raise exception.RedfishError(error=e)

        fw_upd['task_monitor'] = task_monitor.task_monitor_uri

        if cleanup:
            fw_clean = node.driver_internal_info.get('firmware_cleanup')
            if not fw_clean:
                fw_clean = [cleanup]
            elif cleanup not in fw_clean:
                fw_clean.append(cleanup)
            node.set_driver_internal_info('firmware_cleanup', fw_clean)

        return task_monitor.task_monitor_uri

    def _execute_firmware_update(self, node, update_service, settings):
        """Executes the next firmware update to the node

        Executes the first firmware update in the settings list to the node.

        :param node: the node that will have a firmware update executed.
        :param update_service: the sushy firmware update service.
        :param settings: remaining settings for firmware update that needs
            to be executed.
        """
        fw_upd = settings[0]
        self._submit_simple_update(node, update_service, fw_upd)
        node.set_driver_internal_info('redfish_fw_updates', settings)

        component = fw_upd.get('component', '')
        component_type = redfish_utils.get_component_type(component)

        if component_type == redfish_utils.BMC:
            self._setup_bmc_update_monitoring(node, fw_upd)
        elif component_type == redfish_utils.NIC:
            self._setup_nic_update_monitoring(node)
        elif component_type == redfish_utils.BIOS:
            self._setup_bios_update_monitoring(node)
        else:
            self._setup_default_update_monitoring(node, fw_upd)

    def _validate_resources_stability(self, node):
        """Validate that BMC resources are consistently available.

        This covers a BMC firmware update, after which the BMC's own web
        service can answer and then drop out again while the new image
        comes up.

        Requires consecutive successful responses from System, Manager,
        and NetworkAdapters resources before considering them stable.
        The number of required successes is configured via
        CONF.redfish.firmware_update_required_successes.
        Timeout is configured via
        CONF.redfish.firmware_update_resource_validation_timeout.

        :param node: the Ironic node object
        :raises: RedfishError if resources don't stabilize within timeout
        """
        timeout = CONF.redfish.firmware_update_resource_validation_timeout
        required_successes = CONF.redfish.firmware_update_required_successes
        validation_interval = CONF.redfish.firmware_update_validation_interval

        # Skip validation if validation is disabled via configuration
        if required_successes == 0 or timeout == 0:
            reasons = []
            if required_successes == 0:
                reasons.append('required_successes=0')
            if timeout == 0:
                reasons.append('validation_timeout=0')

            LOG.info('BMC resource validation disabled (%(reasons)s) for '
                     'node %(node)s',
                     {'reasons': ', '.join(reasons), 'node': node.uuid})
            return

        LOG.debug('Starting resource stability validation for node %(node)s '
                  '(timeout: %(timeout)s seconds, '
                  'required_successes: %(required)s, '
                  'validation_interval: %(interval)s seconds)',
                  {'node': node.uuid, 'timeout': timeout,
                   'required': required_successes,
                   'interval': validation_interval})

        start_time = time.time()
        end_time = start_time + timeout
        consecutive_successes = 0
        last_exc = None

        while time.time() < end_time:
            try:
                # Test System resource
                system = redfish_utils.get_system(node)

                # Test Manager resource
                redfish_utils.get_manager(node, system)

                # Test Chassis and NetworkAdapters resource (if available)
                # Some systems may not have NetworkAdapters, which is valid
                chassis = redfish_utils.get_chassis(node, system)
                try:
                    network_adapters = chassis.network_adapters
                    if network_adapters is not None:
                        network_adapters.get_members()
                except sushy.exceptions.MissingAttributeError:
                    # NetworkAdapters not available is acceptable
                    pass

                # All resources successful
                consecutive_successes += 1
                LOG.debug('Resource validation success %(count)d/%(required)d '
                          'for node %(node)s',
                          {'count': consecutive_successes,
                           'required': required_successes,
                           'node': node.uuid})

                if consecutive_successes >= required_successes:
                    LOG.info('All tested Redfish resources stable and '
                             'available for node %(node)s',
                             {'node': node.uuid})
                    return

            except (exception.RedfishError,
                    exception.RedfishConnectionError,
                    sushy.exceptions.SushyError) as e:
                LOG.debug('BMC resource validation failed for node %(node)s: '
                          '%(error)s. This may indicate the BMC is still '
                          'restarting or recovering from firmware update.',
                          {'node': node.uuid, 'error': e})
                # Resource not available yet, reset counter
                if consecutive_successes > 0:
                    LOG.debug('Resource validation interrupted for node '
                              '%(node)s, resetting success counter '
                              '(error: %(error)s)',
                              {'node': node.uuid, 'error': e})
                consecutive_successes = 0
                last_exc = e

            # Wait before next validation attempt
            time.sleep(validation_interval)
        # Timeout reached without achieving stability
        error_msg = _('BMC resources failed to stabilize within '
                      '%(timeout)s seconds for node %(node)s') % {
            'timeout': timeout, 'node': node.uuid}
        if last_exc:
            error_msg += _(', last error: %(error)s') % {'error': last_exc}
        LOG.error(error_msg)
        raise exception.RedfishError(error=error_msg)

    def _report_step_error(self, task, error_msg, traceback=True):
        """Route a step error to the correct error handler.

        :param task: a TaskManager instance
        :param error_msg: the error message string
        :param traceback: whether to include traceback (default True)
        """
        if task.node.clean_step:
            manager_utils.cleaning_error_handler(
                task, error_msg, traceback=traceback)
        elif task.node.service_step:
            manager_utils.servicing_error_handler(
                task, error_msg, traceback=traceback)
        elif task.node.deploy_step:
            manager_utils.deploying_error_handler(
                task, error_msg, traceback=traceback)
        else:
            LOG.error('No step type set on node %(node)s when attempting '
                      'to report firmware update error: %(error)s',
                      {'node': task.node.uuid, 'error': error_msg})
            node = task.node
            node.maintenance = True
            node.maintenance_reason = error_msg
            manager_utils.node_history_record(
                node, event=error_msg, error=True)
            node.save()

    def _resume_step(self, task):
        """Notify the conductor to resume the current step.

        :param task: a TaskManager instance
        """
        if task.node.clean_step:
            manager_utils.notify_conductor_resume_clean(task)
        elif task.node.service_step:
            manager_utils.notify_conductor_resume_service(task)
        elif task.node.deploy_step:
            manager_utils.notify_conductor_resume_deploy(task)

    def _continue_updates(self, task, update_service, settings):
        """Continues processing the firmware updates

        Called once the current firmware update has finished. Waits for
        its configured ``wait`` and reboots the node if the update still
        needs a reboot to take effect. A BMC firmware update can leave the
        BMC's web service flapping, so after one the resources are
        validated as stable before the node is rebooted, the next update is
        submitted or the step resumes; updates to other components leave
        the BMC running and need no such wait.

        Note that the caller must have an exclusive lock on the node.

        :param task: a TaskManager instance containing the node to act on.
        :param update_service: the sushy firmware update service
        :param settings: the remaining firmware updates to apply
        """
        node = task.node
        fw_upd = settings[0]

        wait_interval = fw_upd.get('wait')
        if wait_interval:
            time_now = str(timeutils.utcnow().isoformat())
            fw_upd['wait_start_time'] = time_now

            LOG.debug('Waiting at %(time)s for %(seconds)s seconds after '
                      '%(component)s firmware update %(url)s '
                      'on node %(node)s',
                      {'time': time_now,
                       'seconds': wait_interval,
                       'component': fw_upd['component'],
                       'url': fw_upd['url'],
                       'node': node.uuid})

            node.set_driver_internal_info('redfish_fw_updates', settings)
            node.save()
            return

        # A BMC firmware update can leave the BMC's web service flapping,
        # so the BMC is validated before going on. A BMC update that needed
        # a host reboot was validated before that reboot.
        if (redfish_utils.get_component_type(fw_upd['component'])
                == redfish_utils.BMC and VERIFY not in fw_upd
                and not self._validate_bmc_stability(task)):
            return

        # The node has already been rebooted to apply this update, and the
        # update has been verified since.
        rebooted = VERIFY in fw_upd

        if len(settings) == 1:
            # Last firmware update - check if reboot is needed
            reboot_requested = node.driver_internal_info.get(
                FIRMWARE_REBOOT_REQUESTED, False)

            # If reboot was requested (e.g., for BMC timeout or NIC
            # completion), trigger the reboot and verify that the firmware
            # has been applied before notifying conductor
            if reboot_requested and not rebooted:
                LOG.info('Rebooting node %(node)s to apply firmware updates',
                         {'node': node.uuid})
                self._reboot_to_apply(task, settings)
                return

            self._clear_updates(node)

            LOG.info('Firmware updates completed for node %(node)s',
                     {'node': node.uuid})

            try:
                self.cache_firmware_components(task)
            except Exception as e:
                LOG.warning('Failed to refresh firmware components for node '
                            '%(node)s after firmware update: %(error)s',
                            {'node': node.uuid, 'error': e})

            self._resume_step(task)

        else:
            # Only reboot if the component code requested it.
            if task.node.clean_step:
                reboot_field = async_steps.CLEANING_REBOOT
            elif task.node.deploy_step:
                reboot_field = async_steps.DEPLOYMENT_REBOOT
            elif task.node.service_step:
                reboot_field = async_steps.SERVICING_REBOOT
            else:
                reboot_field = None

            # Default to reboot=True for backwards compatibility.
            should_reboot = (node.driver_internal_info.get(reboot_field, True)
                             if reboot_field else True)

            # Apply this update, and verify it, before the next one starts.
            if should_reboot and not rebooted:
                LOG.info('Rebooting node %(node)s to apply %(component)s '
                         'firmware before continuing to the next component.',
                         {'node': node.uuid, 'component': fw_upd['component']})
                self._reboot_to_apply(task, settings)
                return

            settings.pop(0)
            self._record_version_before_update(task, settings[0])
            self._execute_firmware_update(node,
                                          update_service,
                                          settings)
            node.save()

    def _validate_bmc_stability(self, task):
        """Validate BMC resources after a BMC firmware update.

        Failing validation fails the step.

        :param task: a TaskManager instance
        :returns: True if the BMC is stable, False if it is not and the
            step has been failed.
        """
        LOG.info('Validating BMC responsiveness after the BMC firmware '
                 'update of node %(node)s', {'node': task.node.uuid})
        try:
            self._validate_resources_stability(task.node)
        except exception.RedfishError as e:
            self._fail(task, str(e))
            return False
        return True

    def _clear_updates(self, node):
        """Clears firmware updates artifacts

        Clears firmware updates from driver_internal_info and any files
        that were staged.

        Note that the caller must have an exclusive lock on the node.

        :param node: the node to clear the firmware updates from
        """
        firmware_utils.cleanup(node)
        node.del_driver_internal_info('redfish_fw_updates')
        node.del_driver_internal_info('redfish_fw_update_start_time')
        node.del_driver_internal_info('firmware_cleanup')
        # Clean all temporary fields used during firmware update monitoring
        self._clean_temp_fields(node)
        node.save()

    @METRICS.timer('RedfishFirmware._query_update_failed')
    @periodics.node_periodic(
        purpose='checking if async update of firmware component failed',
        spacing=CONF.redfish.firmware_update_fail_interval,
        filters={'reserved': False, 'provision_state_in': [states.CLEANFAIL,
                 states.DEPLOYFAIL, states.SERVICEFAIL]},
        predicate_extra_fields=['driver_internal_info'],
        predicate=lambda n: n.driver_internal_info.get('redfish_fw_updates'),
    )
    def _query_update_failed(self, task, manager, context):

        """Periodic job to check for failed firmware updates."""
        # A firmware update failed, or the operation that started it
        # failed without clearing it, as a failed deployment does without
        # setting maintenance. Discard any remaining firmware updates so
        # that they do not continue when the node is used again.
        LOG.error('Update firmware failed for node %(node)s. '
                  'Discarding remaining firmware updates.',
                  {'node': task.node.uuid})

        task.upgrade_lock()
        self._clear_updates(task.node)

    @METRICS.timer('RedfishFirmware._query_update_status')
    @periodics.node_periodic(
        purpose='checking async update of firmware component',
        spacing=CONF.redfish.firmware_update_status_interval,
        filters={'reserved': False, 'provision_state_in': [states.CLEANWAIT,
                 states.DEPLOYWAIT, states.SERVICEWAIT]},
        predicate_extra_fields=['driver_internal_info'],
        predicate=lambda n: n.driver_internal_info.get('redfish_fw_updates'),
    )
    def _query_update_status(self, task, manager, context):
        """Periodic job to check firmware update tasks."""
        self._check_node_redfish_firmware_update(task)

    def _handle_task_completion(self, task, sushy_task, messages,
                                update_service, settings, current_update):
        """Handle firmware update task completion.

        :param task: a TaskManager instance
        :param sushy_task: the sushy task object
        :param messages: list of task messages
        :param update_service: the sushy firmware update service
        :param settings: firmware update settings
        :param current_update: the current firmware update being processed
        """
        node = task.node

        if (sushy_task.task_state == sushy.TASK_STATE_COMPLETED
                and sushy_task.task_status in
                [sushy.HEALTH_OK, sushy.HEALTH_WARNING]):
            LOG.debug('Redfish task completed for node %(node)s, '
                      'firmware %(firmware_image)s: %(messages)s.',
                      {'node': node.uuid,
                       'firmware_image': current_update['url'],
                       'messages': ", ".join(messages)})

            # Component-specific post-update handling
            component = current_update.get('component', '')
            component_type = redfish_utils.get_component_type(component)

            if component_type == redfish_utils.BMC:
                # BMC: Start version checking instead of immediate reboot
                self._handle_bmc_update_completion(
                    task, update_service, settings, current_update)
            elif component_type == redfish_utils.NIC:
                # NIC: Handle completion with appropriate reboot behavior
                self._handle_nic_update_completion(
                    task, update_service, settings, current_update)
            elif component_type == redfish_utils.BIOS:
                # BIOS: Check if reboot was actually triggered
                # Some BMCs (e.g., HPE iLO) complete the BIOS firmware task
                # very quickly (staging the firmware) before Ironic can poll
                # and trigger the reboot. In this case, we need to trigger
                # the reboot now to actually apply the firmware.
                if not current_update.get(BIOS_REBOOT_TRIGGERED):
                    LOG.info('BIOS firmware update task completed for node '
                             '%(node)s but reboot was not triggered yet. '
                             'Triggering reboot now to apply staged firmware.',
                             {'node': node.uuid})
                    current_update[BIOS_REBOOT_TRIGGERED] = True
                    self._reboot_to_apply(task, settings)
                    return
                else:
                    # Reboot was already triggered when task started,
                    # just continue with next update
                    LOG.info('BIOS firmware update task completed for node '
                             '%(node)s. System was already rebooted. '
                             'Proceeding with continuation.',
                             {'node': node.uuid})
                    # Clean up the reboot trigger flag
                    current_update.pop(BIOS_REBOOT_TRIGGERED, None)
                    self._continue_updates(task, update_service, settings)
            else:
                # Default: continue as before
                self._continue_updates(task, update_service, settings)
        else:
            error_msg = (_('Firmware update failed for node %(node)s, '
                           'firmware %(firmware_image)s. '
                           'Error: %(errors)s') %
                         {'node': node.uuid,
                          'firmware_image': current_update['url'],
                          'errors': ",  ".join(messages)})

            self._clear_updates(node)
            self._report_step_error(task, error_msg)

    def _handle_nic_task_starting(self, task, task_monitor, settings,
                                  current_update):
        """Handle NIC firmware update task when it starts.

        NIC firmware behavior varies by hardware:
        - Some NICs need reboot to START applying (task stays at Starting)
        - Some NICs can start immediately but need reboot to APPLY (goes to
          Running, then needs reboot after completion)

        This method waits for the configured time
        (CONF.redfish.firmware_update_nic_starting_wait) to determine which
        type:
        - If still Starting after wait time → trigger reboot to start
        - If moves to Running → let it finish, reboot will happen after
          completion

        :param task: a TaskManager instance
        :param task_monitor: the sushy task monitor
        :param settings: firmware update settings
        :param current_update: the current firmware update being processed
        :returns: True if should stop polling, False to continue
        """
        # Upgrade lock at the start since we may modify driver_internal_info
        task.upgrade_lock()
        node = task.node

        try:
            sushy_task = task_monitor.get_task()
            task_state = sushy_task.task_state

            LOG.debug('NIC update task state for node %(node)s: %(state)s',
                      {'node': node.uuid, 'state': task_state})

            # If task is Running, mark that reboot will be needed after
            # completion and let it continue
            if task_state == sushy.TASK_STATE_RUNNING:
                LOG.debug('NIC update task for node %(node)s is running. '
                          'Will wait for completion then reboot.',
                          {'node': node.uuid})
                # Clear flags since we're past the starting phase
                current_update.pop(NIC_STARTING_TIMESTAMP, None)
                current_update.pop(NIC_REBOOT_TRIGGERED, None)
                # Mark that reboot will be needed after completion
                current_update[NIC_NEEDS_POST_COMPLETION_REBOOT] = True
                node.set_driver_internal_info('redfish_fw_updates', settings)
                node.save()
                return False  # Continue polling until completion

            # If task is in STARTING, check if we need to wait or reboot
            if task_state == sushy.TASK_STATE_STARTING:
                # Check if we already triggered a reboot
                if current_update.get(NIC_REBOOT_TRIGGERED):
                    LOG.debug('NIC firmware update for node %(node)s: '
                              'reboot already triggered, waiting for task '
                              'to progress.', {'node': node.uuid})
                    return False  # Continue polling

                starting_time = current_update.get(NIC_STARTING_TIMESTAMP)

                if not starting_time:
                    # First time seeing STARTING - record timestamp
                    current_update[NIC_STARTING_TIMESTAMP] = str(
                        timeutils.utcnow().isoformat())
                    node.set_driver_internal_info(
                        'redfish_fw_updates', settings)
                    node.save()
                    LOG.debug('NIC firmware update task for node %(node)s '
                              'is in STARTING state. Waiting to determine if '
                              'reboot is needed to start update.',
                              {'node': node.uuid})
                    return False  # Keep polling

                # Check if configured wait time has elapsed
                start_time = timeutils.parse_isotime(starting_time)
                elapsed = timeutils.utcnow(True) - start_time
                nic_starting_wait = (
                    CONF.redfish.firmware_update_nic_starting_wait)

                if elapsed.seconds < nic_starting_wait:
                    # Still within wait window, keep waiting
                    LOG.debug('NIC update for node %(node)s still in '
                              'STARTING after %(elapsed)s seconds. '
                              'Waiting...',
                              {'node': node.uuid,
                               'elapsed': elapsed.seconds})
                    return False  # Keep polling

                # Wait time elapsed and still STARTING - need reboot to start
                LOG.info('NIC firmware update task for node %(node)s '
                         'remained in STARTING state for %(wait)s+ seconds. '
                         'Hardware requires reboot to start update. '
                         'Triggering reboot.',
                         {'node': node.uuid, 'wait': nic_starting_wait})

                # Mark that we triggered a reboot to prevent repeat reboots
                current_update[NIC_REBOOT_TRIGGERED] = True
                # Clean up timestamp
                current_update.pop(NIC_STARTING_TIMESTAMP, None)

                # Trigger the reboot to start update
                self._reboot_to_apply(task, settings)

                LOG.info('Reboot initiated for node %(node)s to start '
                         'NIC firmware update', {'node': node.uuid})
                return True  # Stop polling, reboot triggered

        except Exception as e:
            LOG.warning('Unable to check NIC task state for node '
                        '%(node)s: %(error)s. Will retry.',
                        {'node': node.uuid, 'error': e})

        return False  # Continue polling on error

    def _handle_bios_task_starting(self, task, task_monitor, settings,
                                   current_update):
        """Handle BIOS firmware update task when it starts.

        BIOS updates require a reboot to apply the firmware, so we trigger
        the reboot as soon as the update task reaches STARTING state rather
        than waiting for task completion.

        :param task: a TaskManager instance
        :param task_monitor: the sushy task monitor
        :param settings: firmware update settings
        :param current_update: the current firmware update being processed
        :returns: True if reboot was triggered, False otherwise
        """
        if current_update.get(BIOS_REBOOT_TRIGGERED):
            # Already triggered, just keep polling
            return False

        # Upgrade lock at the start since we may modify driver_internal_info
        task.upgrade_lock()
        node = task.node

        try:
            sushy_task = task_monitor.get_task()
            LOG.debug('BIOS update task state for node %(node)s: '
                      '%(state)s',
                      {'node': node.uuid,
                       'state': sushy_task.task_state})

            # Check if task has started (STARTING state or beyond)
            # TaskState can be: New, Starting, Running, Suspended,
            # Interrupted, Pending, Stopping, Completed, Killed,
            # Exception, Service, Cancelling, Cancelled
            if sushy_task.task_state in [sushy.TASK_STATE_STARTING,
                                         sushy.TASK_STATE_RUNNING,
                                         sushy.TASK_STATE_PENDING]:
                LOG.info('BIOS firmware update task has started for '
                         'node %(node)s (state: %(state)s). '
                         'Triggering reboot to apply update.',
                         {'node': node.uuid,
                          'state': sushy_task.task_state})

                # Mark reboot as triggered to avoid repeated reboots
                current_update[BIOS_REBOOT_TRIGGERED] = True

                # Trigger the reboot
                self._reboot_to_apply(task, settings)

                LOG.info('Reboot initiated for node %(node)s to apply '
                         'BIOS firmware update',
                         {'node': node.uuid})
                return True
        except Exception as e:
            LOG.warning('Unable to check BIOS task state for node '
                        '%(node)s: %(error)s. Will retry.',
                        {'node': node.uuid, 'error': e})

        return False

    def _check_bmc_scheduled_firmware_update(self, task, current_update):
        """Check if the BMC has a scheduled job for this firmware update.

        Delegates to vendor-specific helpers when available.
        Currently only Dell iDRAC is supported via
        ``drac.firmware.check_scheduled_idrac_job``.

        :param task: a TaskManager instance
        :param current_update: the current firmware update being processed
        :returns: True if a matching scheduled job was found, False if
            no matching job exists, None if this check is not supported
        :raises: RedfishError or sushy.exceptions.SushyError if the BMC
            jobs cannot be read
        """
        vendor = task.node.properties.get('vendor', '')
        if vendor and 'Dell' in vendor.split():
            return drac_fw.check_scheduled_idrac_job(task, current_update)
        return None

    def _handle_bios_task_monitor_disappeared(self, task, node,
                                              current_update,
                                              update_service, settings):
        """Handle BIOS firmware update when the TaskMonitor has disappeared.

        When the Redfish TaskMonitor returns 404, the BMC has purged the
        task. This can mean either:

        1. Staging succeeded and a scheduled job is waiting for reboot
        2. The firmware download failed and the job was cleaned up

        Calls _check_bmc_scheduled_firmware_update to distinguish these
        cases. Vendor-specific subclasses can override that method to
        query the BMC job queue. When the check is not supported
        (returns None), falls back to triggering a reboot
        unconditionally. When the BMC jobs cannot be read, nothing is
        decided and the check is repeated on the next poll.

        :param task: a TaskManager instance
        :param node: an Ironic node object
        :param current_update: the current firmware update being processed
        :param update_service: the sushy firmware update service
        :param settings: firmware update settings
        """
        try:
            has_job = self._check_bmc_scheduled_firmware_update(
                task, current_update)
        except (exception.RedfishError, sushy.exceptions.SushyError) as e:
            LOG.warning('Unable to check the BMC for a scheduled firmware '
                        'job on node %(node)s: %(error)s. Will try again on '
                        'the next poll.', {'node': node.uuid, 'error': e})
            return
        task.upgrade_lock()

        if has_job is None:
            LOG.info('BIOS firmware update task disappeared for node '
                     '%(node)s. BMC scheduled job check not supported; '
                     'assuming staging succeeded and triggering reboot.',
                     {'node': node.uuid})
        elif not has_job:
            error_msg = (
                _('Firmware update failed for node %(node)s, '
                  'firmware %(firmware_image)s. The BMC task '
                  'disappeared and no pending Lifecycle Controller job '
                  'could be confirmed. The update outcome is unknown; '
                  'inspect the BMC before retrying.') %
                {'node': node.uuid,
                 'firmware_image': current_update['url']})
            self._clear_updates(node)
            if task.node.clean_step:
                manager_utils.cleaning_error_handler(task, error_msg)
            elif task.node.deploy_step:
                manager_utils.deploying_error_handler(task, error_msg)
            elif task.node.service_step:
                manager_utils.servicing_error_handler(task, error_msg)
            return
        else:
            LOG.info('BIOS firmware update task disappeared for node '
                     '%(node)s. Scheduled job confirmed, triggering '
                     'reboot to apply staged firmware.',
                     {'node': node.uuid})
        current_update[BIOS_REBOOT_TRIGGERED] = True
        self._reboot_to_apply(task, settings)

    def _handle_wait_completion(self, task, update_service, settings,
                                current_update):
        """Handle firmware update wait completion.

        :param task: a TaskManager instance
        :param update_service: the sushy firmware update service
        :param settings: firmware update settings
        :param current_update: the current firmware update being processed
        """
        # Upgrade lock at the start since we may modify driver_internal_info
        task.upgrade_lock()
        node = task.node

        # Check if this is BMC version checking
        if current_update.get('bmc_version_checking'):
            current_update.pop('bmc_version_checking', None)
            node.set_driver_internal_info(
                'redfish_fw_updates', settings)
            node.save()
            # Continue BMC version checking
            self._handle_bmc_update_completion(
                task, update_service, settings, current_update)
        elif current_update.get('component_type') == redfish_utils.BMC:
            # BMC update wait expired - check if task is still running
            # before transitioning to version checking
            task_still_running = False
            try:
                task_monitor = redfish_utils.get_task_monitor(
                    node, current_update['task_monitor'])
                if task_monitor.is_processing:
                    task_still_running = True
                    LOG.debug('BMC firmware update wait expired but task '
                              ' still processing for node %(node)s. '
                              'Continuing to monitor task completion.',
                              {'node': node.uuid})
            except exception.RedfishConnectionError as e:
                LOG.debug('Unable to communicate with task monitor for node '
                          '%(node)s during wait completion: %(error)s. '
                          'BMC may be resetting, will transition to version '
                          'checking.', {'node': node.uuid, 'error': e})
            except exception.RedfishError as e:
                LOG.debug('Task monitor unavailable for node %(node)s: '
                          '%(error)s. Task may have completed, transitioning '
                          'to version checking.',
                          {'node': node.uuid, 'error': e})

            if task_still_running:
                # Task is still running, continue to monitor task completion
                # Don't transition to version checking yet.
                node.set_driver_internal_info('redfish_fw_updates', settings)
                node.save()
                return

            # Task completed, deleted or BMC unavailable
            # Transition to version checking
            LOG.info('BMC firmware update wait expired for node %(node)s. '
                     'Task completed or unavailable. Transitioning to version '
                     'checking mode.',
                     {'node': node.uuid})
            self._handle_bmc_update_completion(
                task, update_service, settings, current_update)
        else:
            # Regular wait completion - mark reboot needed if this is the
            # last update. Note: BIOS components reboot immediately when
            # task starts, so they won't use this path.
            if len(settings) == 1:
                component = current_update.get('component', '')
                component_type = redfish_utils.get_component_type(component)
                # For default/unknown components, reboot may be needed
                if component_type is None:
                    self._request_reboot(node, current_update)
                    node.save()
            # Continue with updates
            self._continue_updates(task, update_service, settings)

    def _check_overall_timeout(self, task):
        """Check if firmware update has exceeded overall timeout.

        :param task: A TaskManager instance
        :returns: True if timeout exceeded and error was handled,
                  False otherwise
        """
        node = task.node
        overall_timeout = CONF.redfish.firmware_update_overall_timeout
        if overall_timeout <= 0:
            return False

        start_time_str = node.driver_internal_info.get(
            'redfish_fw_update_start_time')
        if not start_time_str:
            return False

        start_time = timeutils.parse_isotime(start_time_str)
        elapsed = timeutils.utcnow(True) - start_time
        if elapsed.total_seconds() < overall_timeout:
            return False

        msg = (_('Firmware update on node %(node)s has exceeded '
                 'the overall timeout of %(timeout)s seconds. '
                 'Elapsed time: %(elapsed)s seconds.')
               % {'node': node.uuid,
                  'timeout': overall_timeout,
                  'elapsed': int(elapsed.total_seconds())})
        LOG.error(msg)
        task.upgrade_lock()
        self._clear_updates(node)
        self._report_step_error(task, msg, traceback=False)
        return True

    def _task_succeeded(self, sushy_task):
        """Whether a terminal Redfish task finished successfully."""
        return (sushy_task.task_state == sushy.TASK_STATE_COMPLETED
                and sushy_task.task_status in [sushy.HEALTH_OK,
                                               sushy.HEALTH_WARNING])

    def _task_messages(self, sushy_task):
        """Collect the messages of a Redfish task.

        :param sushy_task: the sushy task object
        :returns: a list of message strings
        """
        # Only parse the messages if the BMC did not return parsed
        # messages
        messages = []
        if sushy_task.messages and not sushy_task.messages[0].message:
            sushy_task.parse_messages()

        if sushy_task.messages is not None:
            for m in sushy_task.messages:
                msg = m.message
                if not msg or msg.lower() in ['unknown', 'unknown error']:
                    msg = m.message_id
                if msg:
                    messages.append(msg)
        return messages

    def _fail(self, task, error_msg):
        """Fail the step and discard the remaining firmware updates.

        :param task: a TaskManager instance
        :param error_msg: the error message
        """
        LOG.error(error_msg)
        self._report_step_error(task, error_msg, traceback=False)
        self._clear_updates(task.node)

    def _save_updates(self, node, settings):
        """Persist the firmware updates of a node.

        :param node: the Ironic node object.
        :param settings: firmware update settings.
        """
        node.set_driver_internal_info('redfish_fw_updates', settings)
        node.save()

    def _observe_boot(self, node):
        """Read the markers that show whether the node's host has reset.

        :param node: the Ironic node object.
        :returns: an observation from
            :func:`redfish_utils.get_boot_observation`, or None if the
            System cannot be read.
        """
        try:
            system = redfish_utils.get_system(node)
            return redfish_utils.get_boot_observation(system)
        except (exception.RedfishError, sushy.exceptions.SushyError) as e:
            LOG.warning('Could not read the boot state of node %(node)s '
                        'before rebooting it to apply firmware: %(error)s',
                        {'node': node.uuid, 'error': e})
            return None

    def _reboot_to_apply(self, task, settings):
        """Reboot the node to apply a firmware update, then verify it.

        Every reboot that applies firmware goes through here, so that the
        update is verified before the next one starts or the step resumes;
        see :meth:`_poll_verify`. ``VERIFY`` is recorded before the reboot
        is requested, so that a conductor restart in between never requests
        it a second time. It holds when the reboot was requested, and the
        boot markers read before it. On Dell, the Lifecycle Controller job
        of the update joins those the reboot must wait for; see
        ``FIRMWARE_LC_JIDS``.

        It upgrades the lock to exclusive, since it updates the node and
        reboots it. Callers should already hold an exclusive lock, so that
        ``settings`` is not read from a node that is reloaded here.

        :param task: a TaskManager instance
        :param settings: firmware update settings; the first entry is the
            update applied by this reboot.
        """
        task.upgrade_lock()
        node = task.node
        fw_upd = settings[0]
        self._record_lc_job(node, fw_upd)
        before = self._observe_boot(node)
        fw_upd[VERIFY] = {
            VERIFY_REBOOT_TIME: timeutils.utcnow().isoformat(),
            VERIFY_BEFORE: before,
            VERIFY_NEW_BOOT: False,
            VERIFY_BOOT_PASSED: False,
        }
        if not (before or {}).get('state'):
            # Nothing will show when POST is over, but a firmware version
            # other than the one before the update will show that the
            # firmware has been applied.
            fw_upd[VERIFY][VERIFY_VERSION_BEFORE] = fw_upd.get(
                VERSION_BEFORE_UPDATE)
        # The reboot carries out the request.
        node.del_driver_internal_info(FIRMWARE_REBOOT_REQUESTED)
        self._save_updates(node, settings)

        try:
            manager_utils.node_power_action(task, states.REBOOT,
                                            fw_upd.get('power_timeout'))
        except exception.IronicException as e:
            self._fail(task, _(
                'Failed to reboot node %(node)s to apply %(component)s '
                'firmware: %(error)s. Inspect the node and its BMC before '
                'retrying.') % {'node': node.uuid,
                                'component': fw_upd['component'],
                                'error': e})
            return

        # The boot wait runs from the reboot itself.
        fw_upd[VERIFY][VERIFY_REBOOT_TIME] = timeutils.utcnow().isoformat()
        self._save_updates(node, settings)

    def _poll_verify(self, task, settings, fw_upd):
        """Poll a firmware update the node was rebooted to apply.

        A finished Redfish task does not prove that the firmware has been
        applied: firmware staged for the reboot is flashed during POST, and
        a node powered off or a step resumed then can interrupt it. So the
        update is only verified once its task has finished and every check
        the platform offers has passed:

        * Dell: the Lifecycle Controller jobs applying it have finished.
        * BootProgress shows the node booted past POST since the reboot,
          to OSRunning while servicing. If that is not seen within
          ``[redfish]firmware_update_post_reboot_wait``, the update continues
          with a warning, since not every BMC shows it. A node that
          reports no BootProgress waits that long, unless the firmware
          version read since the reboot differs from the one before the
          update.

        A task or Lifecycle Controller job still in progress is only
        bounded by ``[redfish]firmware_update_overall_timeout``.

        :param task: a TaskManager instance
        :param settings: firmware update settings
        :param fw_upd: the firmware update being applied, ``settings[0]``
        :returns: True if the update has been verified, False if it is still
            awaited or has failed the step.
        """
        node = task.node
        verify = fw_upd[VERIFY]
        try:
            waiting = self._verify_applied(task, fw_upd, verify)
        except exception.IronicException as e:
            self._fail(task, str(e))
            return False
        if waiting is not None:
            LOG.debug('Firmware update of %(component)s on node %(node)s is '
                      'not verified yet: %(reason)s.',
                      {'component': fw_upd['component'], 'node': node.uuid,
                       'reason': waiting})
            self._save_updates(node, settings)
            return False

        LOG.info('%(component)s firmware update applied on node %(node)s.',
                 {'component': fw_upd['component'], 'node': node.uuid})
        self._save_updates(node, settings)
        return True

    def _since_reboot(self, verify):
        """Seconds since the reboot applying the update."""
        return (timeutils.utcnow(True) - timeutils.parse_isotime(
            verify[VERIFY_REBOOT_TIME])).total_seconds()

    def _read_task(self, node, fw_upd):
        """Read the Redfish task of a firmware update.

        :param node: an Ironic node object
        :param fw_upd: the firmware update whose task to read
        :returns: the sushy task, or None if it cannot be read now and
            should be read again on the next poll.
        :raises: RedfishResourceNotFound if the BMC no longer has the task.
        """
        try:
            task_monitor = redfish_utils.get_task_monitor(
                node, fw_upd['task_monitor'])
        except exception.RedfishResourceNotFound:
            raise
        except exception.RedfishError as e:
            LOG.warning('Unable to communicate with task monitor service '
                        'on node %(node)s. Will try again on the next poll. '
                        'Error: %(error)s',
                        {'node': node.uuid, 'error': e})
            return None

        try:
            # The last response does not necessarily contain a Task,
            # so get it
            return task_monitor.get_task()
        except sushy.exceptions.ResourceNotFoundError as e:
            raise exception.RedfishResourceNotFound(error=e)
        except Exception as e:
            LOG.warning('Unable to get task for node %(node)s: %(error)s. '
                        'Will retry on next poll.',
                        {'node': node.uuid, 'error': e})
            return None

    def _verify_applied(self, task, fw_upd, verify):
        """Check whether a rebooted update has been applied.

        Updates ``verify`` with what this poll has seen.

        :param task: a TaskManager instance
        :param fw_upd: the firmware update being applied
        :param verify: its ``VERIFY`` state
        :returns: None if the update has been applied, otherwise what is
            still awaited.
        :raises: IronicException if the update has failed.
        """
        node = task.node
        # Read once per poll, so that the reset check and the boot check
        # see the same BootProgress.
        try:
            system = redfish_utils.get_system(node)
        except (exception.RedfishError, sushy.exceptions.SushyError) as e:
            LOG.warning('Unable to read the boot state of node %(node)s: '
                        '%(error)s. Checking the update task now, and the '
                        'boot state again on the next poll.',
                        {'node': node.uuid, 'error': e})
            system = None
        if system is not None:
            # On every poll, even while the update task is still running:
            # the reset only shows in BootProgress early in POST, and the
            # task may finish long after it.
            self._detect_reset(node, system, verify)

        # 1. The update task has finished.
        try:
            sushy_task = self._read_task(node, fw_upd)
        except exception.RedfishResourceNotFound:
            LOG.warning('The %(component)s firmware update task is gone from '
                        'node %(node)s after the reboot to apply it, so its '
                        'outcome is unknown. Verifying the update with the '
                        'remaining checks.',
                        {'component': fw_upd['component'], 'node': node.uuid})
        else:
            if sushy_task is None:
                return _('its task could not be read')
            if sushy_task.task_state in _TASK_IN_PROGRESS:
                return _('its task is still %s') % _name(
                    sushy_task.task_state)
            if not self._task_succeeded(sushy_task):
                raise exception.IronicException(_(
                    'Firmware update failed for node %(node)s, firmware '
                    '%(firmware_image)s. Error: %(errors)s') % {
                        'node': node.uuid,
                        'firmware_image': fw_upd['url'],
                        'errors': ',  '.join(
                            self._task_messages(sushy_task))})

        # 2. The node has booted past POST. Kept once passed, as
        # BootProgress can change again afterwards; earlier versions did not
        # record it.
        waiting = None
        if not verify.get(VERIFY_BOOT_PASSED):
            if system is None:
                waiting = _('its System could not be read')
            elif self._version_changed(task, system, fw_upd, verify):
                verify[VERIFY_BOOT_PASSED] = True
            else:
                waiting = self._check_boot(node, system, verify)
                verify[VERIFY_BOOT_PASSED] = waiting is None

        # 3. Dell: the Lifecycle Controller jobs have finished. Checked on
        # every poll, whether or not the boot check has passed yet, so that
        # a failed job fails the update without waiting for the boot. Their
        # list is removed once they have finished or cannot be checked.
        jids = node.driver_internal_info.get(FIRMWARE_LC_JIDS)
        if jids:
            try:
                status, detail = drac_fw.check_lc_jobs(task, jids)
            except (exception.RedfishError,
                    sushy.exceptions.SushyError) as e:
                return _('its Lifecycle Controller jobs could not be '
                         'read: %s') % e
            if status == drac_fw.LCJobStatus.ERROR:
                raise exception.IronicException(_(
                    'Firmware update of %(component)s on node %(node)s '
                    'failed: the Dell Lifecycle Controller did not apply '
                    'the firmware: %(detail)s') % {
                        'component': fw_upd['component'],
                        'node': node.uuid, 'detail': detail})
            if status == drac_fw.LCJobStatus.RUNNING:
                return _('Lifecycle Controller jobs %s are still '
                         'running') % detail
            if status == drac_fw.LCJobStatus.DONE:
                LOG.debug('Dell Lifecycle Controller jobs %(jids)s '
                          'finished on node %(node)s.',
                          {'jids': ', '.join(jids), 'node': node.uuid})
            elif status == drac_fw.LCJobStatus.UNAVAILABLE:
                # No Dell job collection to check them in, and
                # check_lc_jobs() has warned: the other checks decide.
                LOG.debug('Dell Lifecycle Controller jobs %(jids)s of node '
                          '%(node)s cannot be checked. Verifying the update '
                          'with the remaining checks.',
                          {'jids': ', '.join(jids), 'node': node.uuid})
            node.del_driver_internal_info(FIRMWARE_LC_JIDS)

        return waiting

    def _read_firmware_version(self, task, component, system=None):
        """Read the firmware version of a BIOS or NIC component.

        :param task: a TaskManager instance
        :param component: the component, as given in the settings
        :param system: the sushy System, if already read
        :returns: the version, or None if it cannot be read, or the
            component is neither the BIOS nor a NIC.
        """
        component_type = redfish_utils.get_component_type(component)
        if component_type not in (redfish_utils.BIOS, redfish_utils.NIC):
            return None
        try:
            components = self._read_firmware_components(
                task, system, types=(component_type,))
        except (exception.RedfishError, sushy.exceptions.SushyError) as e:
            LOG.debug('Unable to read the %(component)s firmware version of '
                      'node %(node)s: %(error)s',
                      {'component': component, 'node': task.node.uuid,
                       'error': e})
            return None
        for fw in components:
            if fw['component'] == component:
                return fw['current_version']
        return None

    def _record_version_before_update(self, task, fw_upd):
        """Record the firmware version of a component before updating it.

        It is read before the update is submitted, as some BMCs report the
        new version as soon as the update task completes, before the
        reboot that applies it.

        :param task: a TaskManager instance
        :param fw_upd: the firmware update about to be submitted, updated
            in place.
        """
        fw_upd[VERSION_BEFORE_UPDATE] = self._read_firmware_version(
            task, fw_upd['component'])

    def _version_changed(self, task, system, fw_upd, verify):
        """Check whether the firmware version has changed since the update.

        Only read where the node reports no BootProgress, so that nothing
        else can show that the firmware has been applied. The version is
        compared with the one read before the update was submitted. A BMC
        that reports the new version before the reboot, as sushy-tools
        does, ends the hold on the first poll after the reboot.

        :param task: a TaskManager instance
        :param system: the sushy System read in this poll.
        :param fw_upd: the firmware update being applied.
        :param verify: its ``VERIFY`` state.
        :returns: True if a different version than before the update is
            read now.
        """
        before = verify.get(VERIFY_VERSION_BEFORE)
        if before is None:
            return False
        now = self._read_firmware_version(task, fw_upd['component'], system)
        if now is None or now == before:
            return False
        LOG.debug('The %(component)s firmware version of node %(node)s has '
                  'changed from %(old)s to %(new)s since the update.',
                  {'component': fw_upd['component'],
                   'node': task.node.uuid, 'old': before, 'new': now})
        return True

    def _detect_reset(self, node, system, verify):
        """Check whether the host has reset since the reboot.

        :param node: an Ironic node object.
        :param system: the sushy System read in this poll.
        :param verify: the ``VERIFY`` state, updated in place once the
            host is seen to have reset since the reboot was requested.
        """
        if verify[VERIFY_NEW_BOOT]:
            return
        try:
            observation = redfish_utils.get_boot_observation(system)
        except sushy.exceptions.SushyError as e:
            LOG.warning('Unable to read the boot state of node %(node)s: '
                        '%(error)s. Will check again on the next poll.',
                        {'node': node.uuid, 'error': e})
            return
        if redfish_utils.boot_changed_since(verify[VERIFY_BEFORE],
                                            observation):
            LOG.debug('Node %(node)s has reset since it was rebooted to '
                      'apply firmware: %(before)s, now %(now)s.',
                      {'node': node.uuid, 'before': verify[VERIFY_BEFORE],
                       'now': observation})
            verify[VERIFY_NEW_BOOT] = True

    def _check_boot(self, node, system, verify):
        """Check that the node has booted past POST since the reboot.

        A target state only counts once the node has been seen to reset
        since the reboot, as until then BootProgress may still describe
        the boot before it. If that is not seen within
        ``[redfish]firmware_update_post_reboot_wait`` of the reboot, the gate
        passes with a warning: not every BMC shows it. A node that
        reports no BootProgress is held for that long.

        :param node: an Ironic node object.
        :param system: the sushy System read in this poll.
        :param verify: the ``VERIFY`` state.
        :returns: None if the boot gate has passed, otherwise what is
            still awaited.
        """
        targets = redfish_utils.get_boot_progress_targets(node)
        unsupported = False
        try:
            status, last_state = redfish_utils.check_boot_progress(
                node, system, targets)
        except sushy.exceptions.SushyError as e:
            status = None
            waiting = _('its BootProgress could not be read: %s') % e

        if status == redfish_utils.BootProgressStatus.PASSED:
            if verify[VERIFY_NEW_BOOT]:
                LOG.debug('Node %(node)s reached BootProgress %(state)s '
                          'after the reboot to apply firmware.',
                          {'node': node.uuid, 'state': _name(last_state)})
                return None
            # Until the host is seen to reset, a target state may still
            # describe the boot before the reboot.
            waiting = _(
                'BootProgress is %s, but the node has not been seen to '
                'reset since the reboot') % _name(last_state)
        elif status == redfish_utils.BootProgressStatus.WAITING:
            waiting = _('BootProgress is %s') % _name(last_state)
        elif status == redfish_utils.BootProgressStatus.UNAVAILABLE:
            if (verify[VERIFY_BEFORE] or {}).get('state') is None:
                # Nothing says when POST, and any firmware flashed during
                # it, is over, so only the wait protects it.
                unsupported = True
                waiting = _('the node reports no BootProgress')
            else:
                # It was reported before the reboot, so this is a gap.
                waiting = _('BootProgress is not reported')

        wait = CONF.redfish.firmware_update_post_reboot_wait
        if self._since_reboot(verify) < wait:
            return waiting
        if unsupported:
            LOG.warning('Node %(node)s reports no BootProgress, so its boot '
                        'after the reboot to apply firmware cannot be '
                        'confirmed within %(wait)s seconds. Continuing the '
                        'firmware update step without boot confirmation.',
                        {'node': node.uuid, 'wait': wait})
        else:
            LOG.warning('Node %(node)s did not show that it booted past '
                        'POST within %(wait)s seconds of the reboot to '
                        'apply firmware: %(reason)s. Not every BMC shows '
                        'this. Continuing the firmware update step without '
                        'boot confirmation.',
                        {'node': node.uuid, 'wait': wait,
                         'reason': waiting})
        return None

    def _handle_firmware_update_task(self, task, node, current_update,
                                     update_service, settings):
        """Handle the firmware update task monitoring and completion.

        :param task: a TaskManager instance
        :param node: an Ironic node object
        :param current_update: the current firmware update being processed
        :param update_service: the sushy firmware update service
        :param settings: firmware update settings
        """
        try:
            task_monitor = redfish_utils.get_task_monitor(
                node, current_update['task_monitor'])
        except exception.RedfishConnectionError as e:
            # If the BMC firmware is being updated, the BMC will be
            # unavailable for some amount of time.
            LOG.warning('Unable to communicate with task monitor service '
                        'on node %(node)s. Will try again on the next poll. '
                        'Error: %(error)s',
                        {'node': node.uuid, 'error': e})
            return
        except exception.RedfishError:
            # The BMC deleted the Task before we could query it
            LOG.warning('Firmware update completed for node %(node)s, '
                        'firmware %(firmware_image)s, but success of the '
                        'update is unknown.  Assuming update was successful.',
                        {'node': node.uuid,
                         'firmware_image': current_update['url']})
            component = current_update.get('component', '')
            component_type = redfish_utils.get_component_type(component)
            if (component_type == redfish_utils.BIOS
                    and not current_update.get(BIOS_REBOOT_TRIGGERED)):
                self._handle_bios_task_monitor_disappeared(
                    task, node, current_update, update_service, settings)
                return
            self._continue_updates(task, update_service, settings)
            return

        try:
            # The last response does not necessarily contain a Task,
            # so get it
            sushy_task = task_monitor.get_task()
            task_state = sushy_task.task_state
        except Exception as e:
            LOG.warning('Unable to get task for node %(node)s: %(error)s. '
                        'Will retry on next poll.',
                        {'node': node.uuid, 'error': e})
            return

        # Check if task is in a terminal state (completed, failed, etc.)
        # If so, proceed directly to completion handling
        if task_state not in [sushy.TASK_STATE_NEW,
                              sushy.TASK_STATE_RUNNING,
                              sushy.TASK_STATE_STARTING,
                              sushy.TASK_STATE_PENDING]:
            # Task is done (COMPLETED, EXCEPTION, KILLED, CANCELLED, etc.)
            # Parse messages and handle completion
            LOG.debug('Firmware update task in terminal state %(state)s '
                      'for node %(node)s',
                      {'state': task_state, 'node': node.uuid})

            self._handle_task_completion(task, sushy_task,
                                         self._task_messages(sushy_task),
                                         update_service, settings,
                                         current_update)
            return

        # Task is still in progress (NEW, RUNNING, STARTING, or PENDING)
        # Special handling for BIOS and NIC updates
        component = current_update.get('component', '')
        component_type = redfish_utils.get_component_type(component)

        if component_type == redfish_utils.BIOS:
            # For BIOS, check if task has reached STARTING state
            # and trigger reboot immediately
            if self._handle_bios_task_starting(task, task_monitor, settings,
                                               current_update):
                return  # Reboot triggered, done
            # Task is still processing, keep polling
            return

        if component_type == redfish_utils.NIC:
            # For NIC, wait 30s to see if hardware needs reboot
            if self._handle_nic_task_starting(task, task_monitor, settings,
                                              current_update):
                return  # Reboot triggered, done
            # Task is still processing (or waiting), keep polling
            return

        # For other component types, just log and keep polling
        LOG.debug('Firmware update in progress for node %(node)s, '
                  'firmware %(firmware_image)s.',
                  {'node': node.uuid,
                   'firmware_image': current_update['url']})

    @METRICS.timer('RedfishFirmware._check_node_redfish_firmware_update')
    def _check_node_redfish_firmware_update(self, task):
        """Check the progress of running firmware update on a node."""
        # Upgrade the lock to ensure we are using the latest info from
        # the node.
        task.upgrade_lock()
        node = task.node

        # The updates may have been left by an operation that ended
        # without clearing them, while the node now waits in another step.
        step = node.clean_step or node.service_step or node.deploy_step
        step_id = manager_utils.step_id(step) if step else None
        if step_id != 'firmware.update':
            LOG.warning('Discarding the firmware updates recorded for node '
                        '%(node)s, as its current step %(step)s is not the '
                        'firmware update that recorded them.',
                        {'node': node.uuid, 'step': step_id})
            self._clear_updates(node)
            return

        # Check overall timeout for firmware update operation
        if self._check_overall_timeout(task):
            return

        settings = node.driver_internal_info['redfish_fw_updates']
        current_update = settings[0]

        try:
            update_service = redfish_utils.get_update_service(node)
        except exception.RedfishConnectionError as e:
            # If the BMC firmware is being updated, the BMC will be
            # unavailable for some amount of time.
            LOG.warning('Unable to communicate with firmware update service '
                        'on node %(node)s. Will try again on the next poll. '
                        'Error: %(error)s',
                        {'node': node.uuid, 'error': e})
            return

        # Check if BMC update just completed and node rebooted
        # If so, continue with next component update
        if current_update.get(BMC_UPDATE_COMPLETED):
            LOG.info('BMC firmware update completed and node %(node)s has '
                     'rebooted. Continuing with next component.',
                     {'node': node.uuid})
            current_update.pop(BMC_UPDATE_COMPLETED, None)
            node.set_driver_internal_info('redfish_fw_updates', settings)
            node.save()

            self._continue_updates(task, update_service, settings)
            return

        # Touch provisioning to indicate progress is being monitored.
        # This prevents heartbeat timeout from triggering for steps that
        # don't require the ramdisk agent (requires_ramdisk=False).
        # Note: Only touch after successful BMC communication to ensure
        # the process eventually times out if the BMC is unresponsive.
        node.touch_provisioning()

        wait_start_time = current_update.get('wait_start_time')
        if wait_start_time:
            wait_start = timeutils.parse_isotime(wait_start_time)

            elapsed_time = timeutils.utcnow(True) - wait_start
            if elapsed_time.seconds >= current_update['wait']:
                LOG.debug('Finished waiting after firmware update '
                          '%(firmware_image)s on node %(node)s. '
                          'Elapsed time: %(seconds)s seconds',
                          {'firmware_image': current_update['url'],
                           'node': node.uuid,
                           'seconds': elapsed_time.seconds})
                current_update.pop('wait', None)
                current_update.pop('wait_start_time', None)

                # Handle wait completion
                self._handle_wait_completion(
                    task, update_service, settings, current_update)
            else:
                LOG.debug('Continuing to wait after firmware update '
                          '%(firmware_image)s on node %(node)s. '
                          'Elapsed time: %(seconds)s seconds',
                          {'firmware_image': current_update['url'],
                           'node': node.uuid,
                           'seconds': elapsed_time.seconds})

            return

        # The node was rebooted to apply the update: do not continue until
        # the update is verified. A verified update has either moved on, or
        # waits for its 'wait', handled above: the wait only starts once the
        # update is verified.
        if VERIFY in current_update:
            if self._poll_verify(task, settings, current_update):
                self._continue_updates(task, update_service, settings)
            return

        # Handle firmware update task monitoring
        self._handle_firmware_update_task(
            task, node, current_update, update_service, settings)

    def _stage_firmware_file(self, node, component_update):

        try:
            url = component_update['url']
            name = component_update['component']
            parsed_url = urlparse(url)
            scheme = parsed_url.scheme.lower()
            source = (CONF.redfish.firmware_source).lower()

            # Keep it simple, in further processing TLS does not matter
            if scheme == 'https':
                scheme = 'http'

            # If source and scheme is HTTP, then no staging,
            # returning original location
            if scheme == 'http' and source == scheme:
                LOG.debug('For node %(node)s serving firmware for '
                          '%(component)s from original location %(url)s',
                          {'node': node.uuid, 'component': name, 'url': url})
                return url, None

            # If source and scheme is Swift, then not moving, but
            # returning Swift temp URL
            if scheme == 'swift' and source == scheme:
                temp_url = firmware_utils.get_swift_temp_url(parsed_url)
                LOG.debug('For node %(node)s serving original firmware at '
                          'for %(component)s at %(url)s via Swift temporary '
                          'url %(temp_url)s',
                          {'node': node.uuid, 'component': name, 'url': url,
                           'temp_url': temp_url})
                return temp_url, None

            # For remaining, download the image to temporary location
            temp_file = firmware_utils.download_to_temp(node, url)

            return firmware_utils.stage(node, source, temp_file)

        except exception.IronicException:
            firmware_utils.cleanup(node)
            raise
