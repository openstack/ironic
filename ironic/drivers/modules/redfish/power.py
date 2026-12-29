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

import time

from oslo_log import log
import sushy

from ironic.common import exception
from ironic.common.i18n import _
from ironic.common import states
from ironic.conductor import task_manager
from ironic.conductor import utils as cond_utils
from ironic.conf import CONF
from ironic.drivers import base
from ironic.drivers.modules.redfish import management as redfish_mgmt
from ironic.drivers.modules.redfish import utils as redfish_utils

LOG = log.getLogger(__name__)

GET_POWER_STATE_MAP = {
    sushy.SYSTEM_POWER_STATE_ON: states.POWER_ON,
    sushy.SYSTEM_POWER_STATE_POWERING_ON: states.POWER_ON,
    sushy.SYSTEM_POWER_STATE_OFF: states.POWER_OFF,
    # NOTE(poojaawasthi): In Redfish, PoweringOff means the system is still
    # powered on while shutting down. Map it to POWER_ON so power-off and
    # reboot operations wait until the BMC reports Off.
    sushy.SYSTEM_POWER_STATE_POWERING_OFF: states.POWER_ON
}

SET_POWER_STATE_MAP = {
    states.POWER_ON: sushy.RESET_ON,
    states.POWER_OFF: sushy.RESET_FORCE_OFF,
    states.REBOOT: sushy.RESET_FORCE_RESTART,
    states.SOFT_REBOOT: sushy.RESET_GRACEFUL_RESTART,
    states.SOFT_POWER_OFF: sushy.RESET_GRACEFUL_SHUTDOWN
}

TARGET_STATE_MAP = {
    states.REBOOT: states.POWER_ON,
    states.SOFT_REBOOT: states.POWER_ON,
    states.SOFT_POWER_OFF: states.POWER_OFF,
}

ILO7_POWER_ON_TIMEOUT = 150


def _get_power_on_timeout(task, system):
    """Allow additional power-on time for HPE iLO 7 BMCs."""
    timeout = CONF.conductor.power_state_change_timeout
    if (timeout >= ILO7_POWER_ON_TIMEOUT
            or (system.manufacturer or '').strip().lower() != 'hpe'):
        return timeout

    try:
        is_ilo7 = any(
            manager.manager_type == sushy.MANAGER_TYPE_BMC
            and (manager.model or '').strip().lower() == 'ilo 7'
            for manager in system.managers or [])
    except sushy.exceptions.SushyError as exc:
        # Manager information is optional for normal power operations. Do not
        # turn a failure to identify the BMC into a power operation failure.
        LOG.warning('Unable to identify the BMC model for node %(node)s; '
                    'using the configured power-on timeout: %(error)s',
                    {'node': task.node.uuid, 'error': exc})
        return timeout

    if is_ilo7:
        # iLO 7 firmware integrity checks can delay reporting power on. Allow
        # enough backoff retries without increasing other BMCs' timeouts.
        LOG.debug('Using a %(timeout)s second power-on timeout for iLO 7 '
                  'node %(node)s',
                  {'timeout': ILO7_POWER_ON_TIMEOUT, 'node': task.node.uuid})
        return ILO7_POWER_ON_TIMEOUT
    return timeout


def _set_power_state(task, system, power_state, timeout=None):
    """An internal helper to set a power state on the system.

    :param task: a TaskManager instance containing the node to act on.
    :param system: a Redfish System object.
    :param power_state: Any power state from :mod:`ironic.common.states`.
    :param timeout: Time to wait for the node to reach the requested state.
    :raises: MissingParameterValue if a required parameter is missing.
    :raises: RedfishConnectionError when it fails to connect to Redfish
    :raises: RedfishError on an error from the Sushy library
    """
    target_state = TARGET_STATE_MAP.get(power_state, power_state)
    if timeout is None and target_state == states.POWER_ON:
        timeout = _get_power_on_timeout(task, system)
    reset_type = SET_POWER_STATE_MAP.get(power_state)
    # NOTE(jayjahns): Some BMCs (e.g. Dell iDRAC10) transiently reject the
    # "On" reset type with an HTTP 409 ActionParameterValueConflict for a
    # short window after a power-off, until the BMC settles. The value is
    # correct (the same "On" is accepted once settled) and such BMCs may not
    # implement "ForceOn", so retry the power-on until the BMC accepts it or
    # the configured attempts are exhausted.
    max_retries = CONF.redfish.power_on_conflict_retry_attempts
    for attempt in range(max_retries + 1):
        try:
            system.reset_system(reset_type)
            break
        except sushy.exceptions.HTTPError as e:
            if (power_state == states.POWER_ON
                    and e.status_code == 409
                    and 'ActionParameterValueConflict' in str(e)
                    and attempt < max_retries):
                LOG.warning('Node %(node)s: BMC rejected power-on with 409 '
                            '(ActionParameterValueConflict); retry %(n)d of '
                            '%(max)d after the BMC settles.',
                            {'node': task.node.uuid, 'n': attempt + 1,
                             'max': max_retries})
                time.sleep(CONF.redfish.power_on_conflict_retry_interval)
                continue
            raise
    if power_state == states.REBOOT:
        LOG.debug('Waiting 15 seconds to give the node %s a chance to power '
                  'off before checking its power state', task.node.uuid)
        time.sleep(15)
    cond_utils.node_wait_for_power_state(task, target_state,
                                         timeout=timeout)


class RedfishPower(base.PowerInterface):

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

    def get_power_state(self, task):
        """Get the current power state of the task's node.

        :param task: a TaskManager instance containing the node to act on.
        :returns: a power state. One of :mod:`ironic.common.states`.
        :raises: InvalidParameterValue on malformed parameter(s)
        :raises: MissingParameterValue on missing parameter(s)
        :raises: RedfishConnectionError when it fails to connect to Redfish
        :raises: RedfishError on an error from the Sushy library
        """
        system = redfish_utils.get_system(task.node)
        return GET_POWER_STATE_MAP.get(system.power_state)

    @task_manager.require_exclusive_lock
    def set_power_state(self, task, power_state, timeout=None):
        """Set the power state of the task's node.

        :param task: a TaskManager instance containing the node to act on.
        :param power_state: Any power state from :mod:`ironic.common.states`.
        :param timeout: Time to wait for the node to reach the requested state.
        :raises: MissingParameterValue if a required parameter is missing.
        :raises: RedfishConnectionError when it fails to connect to Redfish
        :raises: RedfishError on an error from the Sushy library
        """
        system = redfish_utils.get_system(task.node)

        if (power_state in (states.POWER_ON, states.SOFT_REBOOT, states.REBOOT)
                and isinstance(task.driver.management,
                               redfish_mgmt.RedfishManagement)):
            task.driver.management.restore_boot_device(task, system)

        try:
            _set_power_state(task, system, power_state, timeout=timeout)
        except sushy.exceptions.HTTPError as e:
            # Handle HTTP 400 (BadRequest) and 409 (Conflict) errors where
            # the BMC indicates the node is already in the desired state
            # A reboot is an action, not a target power state. A system that
            # remains powered on does not prove that it rebooted.
            if (e.status_code in (400, 409)
                    and power_state not in (states.REBOOT,
                                            states.SOFT_REBOOT)):
                target_state = TARGET_STATE_MAP.get(power_state, power_state)

                # Refresh system state to get current power state from BMC
                # instead of using potentially stale cached data
                try:
                    system.refresh()
                except Exception as refresh_error:
                    LOG.warning('Failed to refresh system state for node '
                                '%(node)s: %(error)s',
                                {'node': task.node.uuid,
                                 'error': refresh_error})

                current_state = GET_POWER_STATE_MAP.get(system.power_state)

                # If current state is undetermined, check for hints in the
                # error message.
                if current_state is None:
                    error_msg = str(e).lower()
                    if (target_state == states.POWER_OFF
                        and ('host is powered off' in error_msg
                             or 'already powered off' in error_msg)):
                        current_state = states.POWER_OFF
                    elif (target_state == states.POWER_ON
                          and ('host is powered on' in error_msg
                               or 'already powered on' in error_msg)):
                        current_state = states.POWER_ON

                if current_state == target_state:
                    LOG.info('Node %(node)s power operation (%(requested)s) '
                             'failed with HTTP %(code)s, but node is already '
                             'in the expected final state (%(final)s). '
                             'Treating as successful. Error was: %(error)s',
                             {'node': task.node.uuid, 'requested': power_state,
                              'code': e.status_code, 'final': target_state,
                              'error': e})
                    return  # Success - already in desired final state
            raise
        except sushy.exceptions.SushyError as e:
            error_msg = (_('Setting power state to %(state)s failed for node '
                           '%(node)s. Error: %(error)s') %
                         {'node': task.node.uuid, 'state': power_state,
                          'error': e})
            LOG.error(error_msg)
            raise exception.RedfishError(error=error_msg)

    @task_manager.require_exclusive_lock
    def reboot(self, task, timeout=None):
        """Perform a hard reboot of the task's node.

        :param task: a TaskManager instance containing the node to act on.
        :param timeout: Time to wait for the node to become powered on.
        :raises: MissingParameterValue if a required parameter is missing.
        :raises: RedfishConnectionError when it fails to connect to Redfish
        :raises: RedfishError on an error from the Sushy library
        """
        system = redfish_utils.get_system(task.node)
        current_power_state = GET_POWER_STATE_MAP.get(system.power_state)

        try:
            if current_power_state == states.POWER_ON:
                if task.node.disable_power_off:
                    # Skip powering off, reboot after restoring the boot device
                    next_state = states.REBOOT
                else:
                    next_state = states.POWER_OFF
                    _set_power_state(task, system, next_state, timeout=timeout)
                    next_state = states.POWER_ON
            else:
                next_state = states.POWER_ON

            if isinstance(task.driver.management,
                          redfish_mgmt.RedfishManagement):
                task.driver.management.restore_boot_device(task, system)

            _set_power_state(task, system, next_state, timeout=timeout)
        except sushy.exceptions.SushyError as e:
            error_msg = (_('Reboot failed for node %(node)s when setting '
                           'power state to %(state)s. Error: %(error)s') %
                         {'node': task.node.uuid, 'state': next_state,
                          'error': e})
            LOG.error(error_msg)
            raise exception.RedfishError(error=error_msg)

    def get_supported_power_states(self, task):
        """Get a list of the supported power states.

        :param task: A TaskManager instance containing the node to act on.
            Not used by this driver at the moment.
        :returns: A list with the supported power states defined
                  in :mod:`ironic.common.states`.
        """
        return list(SET_POWER_STATE_MAP)
