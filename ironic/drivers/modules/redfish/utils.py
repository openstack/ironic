# Copyright 2017 Red Hat, Inc.
# All Rights Reserved.
# Copyright (c) 2020-2021 Dell Inc. or its subsidiaries.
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

import collections
import contextlib
import enum
import hashlib
import os
from urllib import parse as urlparse

from oslo_log import log
from oslo_utils import netutils
from oslo_utils import strutils
import rfc3986
import sushy
import tenacity

from ironic.common import exception
from ironic.common.i18n import _
from ironic.common import redfish as async_redfish
from ironic.common import utils as common_utils
from ironic.conf import CONF
from ironic.drivers import utils as driver_utils

LOG = log.getLogger(__name__)

REQUIRED_PROPERTIES = {
    'redfish_address': _('The URL address to the Redfish controller. It '
                         'must include the authority portion of the URL. '
                         'If the scheme is missing, https is assumed. '
                         'For example: https://mgmt.vendor.com. '
                         'If a path is added, it will be used as the API '
                         'endpoint root_prefix. Required'),
}

OPTIONAL_PROPERTIES = {
    'redfish_system_id': _('The canonical path to the ComputerSystem '
                           'resource that the driver will interact with. '
                           'It should include the root service, version and '
                           'the unique resource path to a ComputerSystem '
                           'within the same authority as the redfish_address '
                           'property. For example: /redfish/v1/Systems/1. '
                           'This property is only required if target BMC '
                           'manages more than one ComputerSystem. Otherwise '
                           'ironic will pick the only available '
                           'ComputerSystem automatically.'),
    'redfish_username': _('User account with admin/server-profile access '
                          'privilege. Although this property is not '
                          'mandatory it\'s highly recommended to set a '
                          'username. Optional'),
    'redfish_password': _('User account password. Although this property is '
                          'not mandatory, it\'s highly recommended to set a '
                          'password. Optional'),
    'redfish_verify_ca': _('Either a Boolean value, a path to a CA_BUNDLE '
                           'file or directory with certificates of trusted '
                           'CAs. If set to True the driver will verify the '
                           'host certificates; if False the driver will '
                           'ignore verifying the SSL certificate. If it\'s '
                           'a path the driver will use the specified '
                           'certificate or one of the certificates in the '
                           'directory. Defaults to True. Optional'),
    'redfish_auth_type': _('Redfish HTTP client authentication method. Can be '
                           '"basic", "session" or "auto". If not set, the '
                           'default value is taken from Ironic '
                           'configuration as ``[redfish]auth_type`` option.'),
    'firmware_update_unresponsive_bmc_wait': _(
        'Number of seconds to wait to avoid the BMC becoming unresponsive '
        'during firmware updates. If not set, the default value is taken from '
        'the Ironic configuration ``firmware_update_wait_unresponsive_bmc`` '
        'in the ``[redfish]`` section.'),
    'redfish_tls_minimum_version': _(
        'Minimum TLS protocol version for connections to the '
        'Redfish BMC. Can be "1.1", "1.2", or "1.3". If not '
        'set, the default value is taken from Ironic '
        'configuration as ``[redfish]tls_minimum_version`` '
        'option.'),
    'redfish_tls_ciphers': _(
        'OpenSSL cipher list to use for connections to the '
        'Redfish BMC. If not set, the default value is taken '
        'from Ironic configuration as '
        '``[redfish]tls_ciphers`` option.'),
}

COMMON_PROPERTIES = REQUIRED_PROPERTIES.copy()
COMMON_PROPERTIES.update(OPTIONAL_PROPERTIES)


# All available FIRMWARE COMPONENTS
BIOS = 'bios'
"BIOS Firmware Component"

BMC = 'bmc'
"BMC Firmware Component"

NIC_COMPONENT_PREFIX = "nic:"
"Prefix for NIC Firmware Components"

NIC = "nic"
"NIC Firmware Component type"

FIRMWARE_COMPONENTS = [BIOS, BMC]
"""Firmware Components available to update"""


class BootProgressStatus(enum.Enum):
    """Outcome of checking a node's BootProgress against target states."""

    PASSED = 'passed'
    """The node has booted far enough for the current step."""

    WAITING = 'waiting'
    """The node has not been seen to boot far enough yet."""

    UNAVAILABLE = 'unavailable'
    """The node does not report BootProgress."""


# Servicing waits for OS_RUNNING, the last state, as the firmware
# versions are read once the step resumes. Some BMCs report it once the
# BIOS hands over to a boot option, whether or not an OS starts (Dell
# iDRAC does at a PXE attempt), so it shows POST is over rather than an
# OS is up. Whether a BMC reports it at all is platform-specific.
BOOT_PROGRESS_SERVICE_TARGETS = frozenset({
    sushy.BootProgressStates.OS_RUNNING,
})

# States reported once POST has finished. Reporting past this point is
# platform-specific: some BMCs report the full ladder up to OS_RUNNING,
# while others stop at HARDWARE_COMPLETE for the life of the boot. Some
# report HARDWARE_COMPLETE briefly before POST is over (Dell iDRAC on a
# warm reset), so it is a weaker signal than the later states.
BOOT_PROGRESS_POST_COMPLETE = frozenset({
    sushy.BootProgressStates.HARDWARE_COMPLETE,
    sushy.BootProgressStates.OS_BOOT_STARTED,
    sushy.BootProgressStates.OS_RUNNING,
})

# Cleaning and deployment need no OS to boot, so the end of POST is enough.
BOOT_PROGRESS_CLEAN_TARGETS = BOOT_PROGRESS_POST_COMPLETE

# States reported only while the host is down or early in POST. Reading
# one after a reboot was requested shows the boot before the reboot has
# ended. OEM is left out: its meaning is vendor-defined, and some BMCs
# report it after POST too (Dell iDRAC when no boot device is found), so
# it only counts after a boot that had reached the OS; see
# boot_changed_since().
BOOT_PROGRESS_RESET_STATES = frozenset({
    sushy.BootProgressStates.NONE,
    sushy.BootProgressStates.PRIMARY_PROCESSOR,
    sushy.BootProgressStates.BUS,
    sushy.BootProgressStates.MEMORY,
    sushy.BootProgressStates.SECONDARY_PROCESSOR,
    sushy.BootProgressStates.PCI_RESOURCE_CONFIG,
    sushy.BootProgressStates.SETUP,
})

_RESET_STATE_VALUES = frozenset(
    state.value for state in BOOT_PROGRESS_RESET_STATES)


def get_component_type(component):
    """Determine the type of firmware component.

    Note: This helper exists primarily to handle NIC components which use
    a prefix pattern (e.g., 'nic:BCM57414', 'nic:adapter1') rather than
    exact string matches. This centralizes the component type detection
    logic that is used in multiple places (update initiation, task
    monitoring, completion handling) and provides a single source of truth
    for component type classification.

    :param component: The component name from settings
    :returns: One of 'bios', 'bmc', 'nic', or None
    """
    if component == BIOS:
        return BIOS
    elif component == BMC:
        return BMC
    elif component.startswith(NIC_COMPONENT_PREFIX):
        return NIC
    return None


def _parse_tls_settings(node_uuid, driver_info):
    """Parse TLS hardening settings from driver_info with config fallback.

    :param node_uuid: UUID of the node, for error messages.
    :param driver_info: the node's driver_info dict
    :returns: dictionary of TLS-related sushy parameters
    :raises: InvalidParameterValue on invalid tls_minimum_version
    """
    tls_min = driver_info.get(
        'redfish_tls_minimum_version',
        CONF.redfish.tls_minimum_version)
    if tls_min and tls_min not in ('1.1', '1.2', '1.3'):
        raise exception.InvalidParameterValue(
            _('Invalid value "%(value)s" set in '
              'driver_info/redfish_tls_minimum_version on node '
              '%(node)s. The value should be one of '
              '"1.1", "1.2", or "1.3".') %
            {'value': tls_min, 'node': node_uuid})

    tls_ciphers = driver_info.get(
        'redfish_tls_ciphers',
        CONF.redfish.tls_ciphers)

    params = {}
    if tls_min:
        params['tls_min_version'] = tls_min
    if tls_ciphers:
        params['tls_ciphers'] = tls_ciphers
    return params


def parse_driver_info(node):
    """Parse the information required for Ironic to connect to Redfish.

    :param node: an Ironic node object, or its dict representation as
        returned by ``Node.as_dict()``. Asynchronous callers have to pass
        the dict, since ORM objects are not safe to touch from an event
        loop.
    :returns: dictionary of parameters
    :raises: InvalidParameterValue on malformed parameter(s)
    :raises: MissingParameterValue on missing parameter(s)
    """
    if not isinstance(node, dict):
        node = node.as_dict()

    node_uuid = node.get('uuid')
    driver_info = node.get('driver_info') or {}
    missing_info = [key for key in REQUIRED_PROPERTIES
                    if not driver_info.get(key)]
    if missing_info:
        raise exception.MissingParameterValue(_(
            'Missing the following Redfish properties in node '
            '%(node)s driver_info: %(info)s') % {'node': node_uuid,
                                                 'info': missing_info})

    # Validate the Redfish address
    address = driver_info['redfish_address']

    if isinstance(address, str):
        address = netutils.escape_ipv6(address)

    try:
        parsed = rfc3986.uri_reference(address)
    except TypeError:
        raise exception.InvalidParameterValue(
            _('Invalid Redfish address %(address)s set in '
              'driver_info/redfish_address on node %(node)s') %
            {'address': address, 'node': node_uuid})

    if not parsed.scheme or not parsed.authority:
        address = 'https://%s' % address
        parsed = rfc3986.uri_reference(address)
    validator = rfc3986.validators.Validator().require_presence_of(
        'scheme', 'host',
    ).check_validity_of(
        'scheme', 'userinfo', 'host', 'path', 'query', 'fragment',
    )
    try:
        validator.validate(parsed)
    except rfc3986.exceptions.RFC3986Exception:
        raise exception.InvalidParameterValue(
            _('Invalid Redfish address %(address)s set in '
              'driver_info/redfish_address on node %(node)s') %
            {'address': address, 'node': node_uuid})
    address = '{}://{}'.format(parsed.scheme, parsed.authority)

    # Obtain the Redfish root prefix from the address path
    # If not specified, default to '/redfish/v1/'
    root_prefix = parsed.path

    redfish_system_id = driver_info.get('redfish_system_id')
    if redfish_system_id is not None:
        try:
            redfish_system_id = urlparse.quote(redfish_system_id)
        except (TypeError, AttributeError):
            raise exception.InvalidParameterValue(
                _('Invalid value "%(value)s" set in '
                  'driver_info/redfish_system_id on node %(node)s. '
                  'The value should be a path (string) to the resource '
                  'that the driver will interact with. For example: '
                  '/redfish/v1/Systems/1') %
                {'value': driver_info['redfish_system_id'], 'node': node_uuid})

    # Check if verify_ca is a Boolean or a file/directory in the file-system
    verify_ca = driver_utils.get_verify_ca(
        node, driver_info.get('redfish_verify_ca', True))
    if isinstance(verify_ca, str):
        if os.path.isdir(verify_ca) or os.path.isfile(verify_ca):
            pass
        else:
            try:
                verify_ca = strutils.bool_from_string(verify_ca, strict=True)
            except ValueError:
                raise exception.InvalidParameterValue(
                    _('Invalid value type set in driver_info/'
                      'redfish_verify_ca on node %(node)s. '
                      'The value should be a Boolean or the path '
                      'to a file/directory, not "%(value)s"'
                      ) % {'value': verify_ca, 'node': node_uuid})
    elif isinstance(verify_ca, bool):
        # If it's a boolean it's grand, we don't need to do anything
        pass
    else:
        raise exception.InvalidParameterValue(
            _('Invalid value type set in driver_info/redfish_verify_ca '
              'on node %(node)s. The value should be a Boolean or the path '
              'to a file/directory, not "%(value)s"') % {'value': verify_ca,
                                                         'node': node_uuid})

    auth_type = driver_info.get('redfish_auth_type', CONF.redfish.auth_type)
    if auth_type not in ('basic', 'session', 'auto'):
        raise exception.InvalidParameterValue(
            _('Invalid value "%(value)s" set in '
              'driver_info/redfish_auth_type on node %(node)s. '
              'The value should be one of "basic", "session" or "auto".') %
            {'value': auth_type, 'node': node_uuid})

    sushy_params = {'address': address,
                    'system_id': redfish_system_id,
                    'username': driver_info.get('redfish_username'),
                    'password': driver_info.get('redfish_password'),
                    'verify_ca': verify_ca,
                    'auth_type': auth_type,
                    'node_uuid': node_uuid}
    if root_prefix:
        sushy_params['root_prefix'] = root_prefix
    sushy_params.update(_parse_tls_settings(node_uuid, driver_info))

    unres_bmc_wait = driver_info.get('firmware_update_unresponsive_bmc_wait')
    if unres_bmc_wait:
        sushy_params['firmware_update_unresponsive_bmc_wait'] = unres_bmc_wait

    return sushy_params


class SessionCache(object):
    """Cache of HTTP sessions credentials"""

    AUTH_CLASSES = dict(
        basic=sushy.auth.BasicAuth,
        session=sushy.auth.SessionAuth,
        auto=sushy.auth.SessionOrBasicAuth
    )

    _sessions: collections.OrderedDict[
        tuple[str, str | None, str | bool, str], sushy.Sushy
    ] = collections.OrderedDict()

    def __init__(self, driver_info):
        # Hash the password in the data structure, so we can
        # include it in the session key.
        # NOTE(TheJulia): Multiplying the address by 4, to ensure
        # we meet a minimum of 16 bytes for salt.
        # NOTE(frickler): password may be None, make sure we have a str
        password = driver_info.get('password')
        if not password:
            password = ''
        pw_hash = hashlib.pbkdf2_hmac(
            'sha512',
            password.encode('utf-8'),
            str(driver_info.get('address') * 4).encode('utf-8'), 600000)
        self._driver_info = driver_info
        # Assemble the session key and append the hashed password to it,
        # which forces new sessions to be established when the saved password
        # is changed, just like the username, or address.
        self._session_key = tuple(
            self._driver_info.get(key)
            for key in ('address', 'username', 'verify_ca')
        ) + (pw_hash.hex(),)

    def __enter__(self):
        try:
            return self.__class__._sessions[self._session_key]
        except KeyError:
            LOG.debug('A cached redfish session for Redfish endpoint '
                      '%(endpoint)s was not detected, initiating a session.',
                      {'endpoint': self._driver_info['address']})

        auth_type = self._driver_info['auth_type']

        auth_class = self.AUTH_CLASSES[auth_type]

        authenticator = auth_class(
            username=self._driver_info['username'],
            password=self._driver_info['password']
        )

        sushy_params = {'verify': self._driver_info['verify_ca'],
                        'auth': authenticator}
        if 'root_prefix' in self._driver_info:
            sushy_params['root_prefix'] = self._driver_info['root_prefix']
        if 'tls_min_version' in self._driver_info:
            sushy_params['tls_min_version'] = (
                self._driver_info['tls_min_version'])
        if 'tls_ciphers' in self._driver_info:
            sushy_params['tls_ciphers'] = (
                self._driver_info['tls_ciphers'])
        sushy_params['connect_timeout'] = CONF.redfish.connect_timeout
        sushy_params['read_timeout'] = CONF.redfish.read_timeout
        conn = sushy.Sushy(
            self._driver_info['address'],
            **sushy_params
        )

        if CONF.redfish.connection_cache_size:
            self.__class__._sessions[self._session_key] = conn
            # Save a secure hash of the password into memory, so if we
            # observe it change, we can detect the session is no longer valid.

            if (len(self.__class__._sessions)
                    > CONF.redfish.connection_cache_size):
                self._expire_oldest_session()

        return conn

    def __exit__(self, exc_type, exc_val, exc_tb):
        # NOTE(etingof): perhaps this session token is no good
        if isinstance(exc_val, sushy.exceptions.ConnectionError):
            self.__class__._sessions.pop(self._session_key, None)
        # NOTE(TheJulia): A hard access error has surfaced, we
        # likely need to eliminate the session.
        if isinstance(exc_val, sushy.exceptions.AccessError):
            self.__class__._sessions.pop(self._session_key, None)
        # NOTE(TheJulia): Something very bad has happened, such
        # as the session is out of date, and refresh of the SessionService
        # failed resulting in an AttributeError surfacing.
        # https://storyboard.openstack.org/#!/story/2009719
        if isinstance(exc_val, AttributeError):
            self.__class__._sessions.pop(self._session_key, None)

    @classmethod
    def _expire_oldest_session(cls):
        """Expire oldest session"""
        session_keys = list(cls._sessions)
        session_key = next(iter(session_keys))
        # NOTE(etingof): GC should cause sushy to HTTP DELETE session
        # at BMC. Trouble is that contemporary sushy (1.6.0) does
        # does not do that.
        cls._sessions.pop(session_key, None)


@contextlib.asynccontextmanager
async def async_session(driver_info):
    """Yield an async Redfish client, closing it when the block ends.

    Each call opens its own session on the BMC and releases it on the
    way out with an HTTP DELETE. Nothing is cached between calls.

    Caching these clients is not as simple as keeping them in a dict.
    The sensor collection periodic task drives them from a fresh
    ``asyncio.run()`` on every tick, and an ``httpx.AsyncClient`` binds
    its pooled connections to the loop that opened them, so a client
    held across ticks fails with "Event loop is closed" as soon as a
    kept-alive connection is reused. Reinstating a cache means solving
    that first, which is deliberately left to a later change rather
    than carried here half-done.

    Not caching costs a session setup and teardown per node per call.
    Callers that collect from many nodes should bound how many run at
    once, since BMCs cap the number of sessions open at a time.

    :param driver_info: dict with Redfish connection parameters as
        returned by ``parse_driver_info``.
    :returns: an async context manager yielding an initialized
        ``AsyncRedfishClient``.
    """
    LOG.debug('Opening async Redfish session for %(endpoint)s',
              {'endpoint': driver_info.get('address')})

    client = async_redfish.AsyncRedfishClient(
        base_url=driver_info['address'],
        username=driver_info.get('username'),
        password=driver_info.get('password'),
        verify=driver_info.get('verify_ca', True),
        auth_type=driver_info.get('auth_type', 'auto'),
        root_prefix=driver_info.get('root_prefix'),
        # Only present when the node or [redfish] asks for them, and
        # None leaves the negotiation to the system crypto policy. A
        # node that pins a minimum version or a cipher list has to get
        # the same treatment here as it does from sushy, otherwise
        # moving a driver onto the async path quietly relaxes the TLS
        # settings an operator configured.
        tls_min_version=driver_info.get('tls_min_version'),
        tls_ciphers=driver_info.get('tls_ciphers'),
        # The two timeouts are kept apart, as they are for sushy. Folding
        # them into one with max() meant a BMC that drops packets was
        # given the whole read timeout to answer a connection on every
        # attempt of the retry chain, and quietly discarded whatever
        # [redfish]connect_timeout the operator had set.
        default_request_timeout=CONF.redfish.read_timeout,
        connect_timeout=CONF.redfish.connect_timeout,
        # Honour the retry settings the operator already has, rather
        # than leaving the async path on the connector's own defaults
        # and giving up on an unreachable BMC sooner than the sushy
        # path does. Minus one because the two count differently:
        # connection_attempts is a number of attempts, where the
        # connector takes a number of retries to make after the first
        # one. oslo.config keeps connection_attempts at 1 or more, so
        # this cannot go negative.
        #
        # Note this is wider here than it is for sushy: the async
        # connector retries server-side errors on the same count,
        # where [redfish]connection_attempts covers only failures to
        # connect.
        server_side_retries=CONF.redfish.connection_attempts - 1,
        server_side_retries_delay=CONF.redfish.connection_retry_interval,
    )

    # __aenter__ closes the client itself if it fails part-way through,
    # so only a successful entry leaves something to clean up here.
    await client.__aenter__()
    try:
        yield client
    finally:
        try:
            await client.close()
        except Exception as exc:
            # Releasing the BMC session is best effort. Letting this out
            # would replace whatever the caller's block raised with a
            # teardown error, hiding the failure that actually matters.
            LOG.warning('Failed to close the async Redfish session for '
                        '%(endpoint)s: %(error)s',
                        {'endpoint': driver_info.get('address'),
                         'error': exc})


def get_update_service(node):
    """Get a node's update service.

    :param node: an Ironic node object
    :raises: RedfishConnectionError when it fails to connect to Redfish
    :raises: RedfishError when the UpdateService is not registered in Redfish
    """

    try:
        return _get_connection(node, lambda conn: conn.get_update_service())
    except sushy.exceptions.MissingAttributeError as e:
        LOG.error('The Redfish UpdateService was not found for '
                  'node %(node)s. Error %(error)s',
                  {'node': node.uuid, 'error': e})
        raise exception.RedfishError(error=e)


def get_event_service(node):
    """Get a node's event service.

    :param node: an Ironic node object.
    :raises: RedfishConnectionError when it fails to connect to Redfish
    :raises: RedfishError when the EventService is not registered in Redfish
    """

    try:
        return _get_connection(node, lambda conn: conn.get_event_service())
    except sushy.exceptions.MissingAttributeError as e:
        LOG.error('The Redfish EventService was not found for '
                  'node %(node)s. Error %(error)s',
                  {'node': node.uuid, 'error': e})
        raise exception.RedfishError(error=e)


def get_first_controller(storage):
    """Get the first storage controller from a storage object.

    :param storage: a storage object
    :returns: the first storage controller or None
    """
    try:
        controllers = storage.controllers
        if not controllers:
            raise sushy.exceptions.MissingAttributeError
        members = controllers.get_members()
        return members[0] if members else None
    except sushy.exceptions.MissingAttributeError:
        controllers = getattr(storage, 'storage_controllers', None)
        return controllers[0] if controllers else None


def get_system(node):
    """Get a Redfish System that represents a node.

    :param node: an Ironic node object
    :raises: RedfishConnectionError when it fails to connect to Redfish
    :raises: RedfishError if the System is not registered in Redfish
    """
    driver_info = parse_driver_info(node)
    system_id = driver_info['system_id']

    try:
        return _get_connection(
            node,
            lambda conn, system_id: conn.get_system(system_id),
            system_id)
    except sushy.exceptions.ResourceNotFoundError as e:
        LOG.error('The Redfish System "%(system)s" was not found for '
                  'node %(node)s. Error %(error)s',
                  {'system': system_id or '<default>',
                   'node': node.uuid, 'error': e})
        raise exception.RedfishError(error=e)


def get_root_vendor(node):
    """Get the BMC vendor from the Redfish Service Root.

    :param node: an Ironic node object
    :returns: The Vendor string from the ServiceRoot, or None
    """
    try:
        return _get_connection(node, lambda conn: conn.json.get('Vendor'))
    except Exception as e:
        LOG.debug('Failed to get vendor from the Redfish Service Root '
                  'for node %(node)s. Error %(error)s',
                  {'node': node.uuid, 'error': e})
        return None


def get_system_collection(node):
    """Get a Redfish System Collection that includes the node

    :param node: an Ironic node object
    :raises: RedfishConnectionError when it fails to connect to Redfish
    :raises: RedfishResourceNotFound if the Systems collection is not
        available in Redfish
    """
    driver_info = parse_driver_info(node)
    system_id = driver_info['system_id']

    try:
        return _get_connection(
            node,
            lambda conn, system_id: conn.get_system_collection(),
            system_id)
    except sushy.exceptions.ResourceNotFoundError as e:
        LOG.error('The Redfish Systems Collection "%(system)s" was not found'
                  ' for node %(node)s. Error %(error)s',
                  {'system': system_id or '<default>',
                   'node': node.uuid, 'error': e})
        raise exception.RedfishResourceNotFound(error=e)


def get_task_monitor(node, uri):
    """Get a TaskMonitor for a node.

    :param node: an Ironic node object
    :param uri: the URI of a TaskMonitor
    :raises: RedfishConnectionError when it fails to connect to Redfish
    :raises: RedfishResourceNotFound when the TaskMonitor is not available
        in Redfish
    :raises: RedfishError on other Redfish errors
    """

    try:
        return _get_connection(node, lambda conn: conn.get_task_monitor(uri))
    except sushy.exceptions.ResourceNotFoundError as e:
        LOG.error('The Redfish TaskMonitor "%(uri)s" was not found for '
                  'node %(node)s. Error %(error)s',
                  {'uri': uri, 'node': node.uuid, 'error': e})
        raise exception.RedfishResourceNotFound(error=e)


def _get_connection(node, lambda_fun, *args):
    """Get a Redfish connection to a node.

    This method gets a Redfish connection to a node by calling the passed
    lambda function, and returns the sushy object returned by the function.

    :param node: an Ironic node object
    :param lambda_fun: the function to call to retrieve the desired sushy
                       object
    :param args: the arguments to pass to the function
    :returns: the sushy object returned by the lambda function
    :raises: RedfishConnectionError when it fails to connect to Redfish
    """
    driver_info = parse_driver_info(node)

    @tenacity.retry(
        retry=tenacity.retry_if_exception_type(
            exception.RedfishConnectionError),
        stop=tenacity.stop_after_attempt(CONF.redfish.connection_attempts),
        wait=tenacity.wait_fixed(CONF.redfish.connection_retry_interval),
        reraise=True)
    def _get_cached_connection(lambda_fun, *args):
        try:
            with SessionCache(driver_info) as conn:
                return lambda_fun(conn, *args)

        # TODO(lucasagomes): We should look at other types of
        # ConnectionError such as AuthenticationError or SSLError and stop
        # retrying on them
        except sushy.exceptions.ConnectionError as e:
            LOG.warning('For node %(node)s, got a connection error from '
                        'Redfish at address "%(address)s" using auth type '
                        '"%(auth_type)s". Error: %(error)s',
                        {'address': driver_info['address'],
                         'auth_type': driver_info['auth_type'],
                         'node': node.uuid, 'error': e})
            raise exception.RedfishConnectionError(node=node.uuid, error=e)
        except sushy.exceptions.AccessError as e:
            LOG.warning('For node %(node)s, we received an authentication '
                        'access error from address %(address)s with auth_type '
                        '%(auth_type)s. The client will not be reused upon '
                        'the next re-attempt. Please ensure your using the '
                        'correct credentials. Error: %(error)s',
                        {'address': driver_info['address'],
                         'auth_type': driver_info['auth_type'],
                         'node': node.uuid, 'error': e})
            raise exception.RedfishError(node=node.uuid, error=e)
        except AttributeError as e:
            LOG.warning('For node %(node)s, we received at AttributeError '
                        'when attempting to utilize the client. A new '
                        'client session shall be used upon the next attempt.'
                        'Attribute Error: %(error)s',
                        {'node': node.uuid, 'error': e})
            raise exception.RedfishError(node=node.uuid, error=e)

    try:
        return _get_cached_connection(lambda_fun, *args)
    except exception.RedfishConnectionError:
        LOG.exception('Failed to connect to Redfish at %(address)s for '
                      'node %(node)s.',
                      {'address': driver_info['address'],
                       'node': node.uuid})
        raise


def get_enabled_macs(task, system):
    """Get information on MAC addresses of enabled ports using Redfish.

    :param task: a TaskManager instance containing the node to act on.
    :param system: a Redfish System object
    :returns: a dictionary containing MAC addresses of enabled interfaces
        in a {'mac': <state>} format, where <state> is a sushy constant
    """

    enabled_macs = {}
    if (system.ethernet_interfaces
            and system.ethernet_interfaces.summary):
        macs = system.ethernet_interfaces.summary

        # Identify ports for the NICs being in 'enabled' state
        for nic_mac, nic_state in macs.items():
            if nic_state != sushy.STATE_ENABLED:
                continue
            elif not nic_mac:
                LOG.warning("Ignoring device for %(node)s as no MAC "
                            "reported", {'node': task.node.uuid})
                continue
            nic_mac = common_utils.normalize_mac(nic_mac)
            enabled_macs[nic_mac] = nic_state

    if not enabled_macs:
        LOG.debug("No ethernet interface information is available "
                  "for node %(node)s", {'node': task.node.uuid})
    return enabled_macs


def wait_until_get_system_ready(node):
    """Wait until Redfish system is ready.

    :param node: an Ironic node object
    :raises: RedfishConnectionError on time out.
    """
    @tenacity.retry(
        retry=tenacity.retry_if_exception_type(
            exception.RedfishConnectionError),
        stop=tenacity.stop_after_attempt(CONF.redfish.connection_attempts),
        wait=tenacity.wait_fixed(CONF.redfish.connection_retry_interval),
        reraise=True)
    def _get_system(driver_info, system_id):
        try:
            with SessionCache(driver_info) as conn:
                return conn.get_system(system_id)
        except sushy.exceptions.BadRequestError as e:
            err_msg = ("System is not ready for node %(node)s, with error"
                       "%(error)s, so retrying it",
                       {'node': node.uuid, 'error': e})
            LOG.warning(err_msg)
            raise exception.RedfishConnectionError(node=node.uuid, error=e)
    driver_info = parse_driver_info(node)
    system_id = driver_info['system_id']
    return _get_system(driver_info, system_id)


def get_manager(node, system, manager_id=None):
    """Get a node's manager.

    :param system: a Sushy system object
    :param manager_id: the id of the manager
    :return: a sushy Manager
    :raises: RedfishError when the System doesn't have Managers associated
    """

    try:
        sushy_manager = None
        available_managers = system.managers
        if available_managers:
            if manager_id is None:
                sushy_manager = available_managers[0]
            else:
                for manager in available_managers:
                    if manager.identity == manager_id:
                        sushy_manager = manager
        if sushy_manager is None:
            raise Exception("Couldn't find any Sushy Manager")
        return sushy_manager
    except sushy.exceptions.MissingAttributeError as e:
        LOG.error('Redfish Managers for node %(node)s are not associated '
                  'with system %(system)s. Error %(error)s',
                  {'system': system.identity,
                   'node': node.uuid, 'error': e})
        raise exception.RedfishError(error=e)
    except Exception as exc:
        LOG.error('Redfish Manager was not found for '
                  'node %(node)s under system %(system)s. Error %(error)s',
                  {'system': system.identity,
                   'node': node.uuid, 'error': exc})
        raise exception.RedfishError(error=exc)


def get_chassis(node, system):
    """Get a Redfish Chassis associated with a System of a node

    :param node: an Ironic node object
    :param system: the Sushy System object
    :raises: RedfishConnectionError when it fails to connect to Redfish
    :raises: RedfishError if there is no Chassis registered
    """
    try:
        available_chassis = system.chassis
        if available_chassis:
            return available_chassis[0]
        else:
            raise exception.RedfishError(
                _('The Redfish Chassis was not found for node %(node)s.')
                % {'node': node.uuid})
    except sushy.exceptions.MissingAttributeError as e:
        LOG.error('No chassis associated with system %(system)s. '
                  'Error %(error)s',
                  {'system': system.identity, 'error': e})
        raise exception.RedfishError(error=e)


def get_boot_progress_targets(node):
    """Get the BootProgress target states for the node's current step.

    :param node: an ironic node object.
    :returns: a frozenset of ``sushy.BootProgressStates`` members that
        satisfy the BootProgress gate for the step currently running on
        the node.
    :raises: IronicException if no clean, deploy or service step is
        running on the node.
    """
    if node.service_step:
        return BOOT_PROGRESS_SERVICE_TARGETS
    if node.clean_step or node.deploy_step:
        return BOOT_PROGRESS_CLEAN_TARGETS
    raise exception.IronicException(
        _('No clean, deploy or service step is running on node %s, so '
          'there is no BootProgress target to check.') % node.uuid)


def _get_last_boot_state(system):
    """Get the BootProgress LastState of a system.

    :param system: an already-fetched sushy System object.
    :returns: a ``sushy.BootProgressStates`` member, or None if the system
        does not report it.
    """
    boot_progress = system.boot_progress
    return boot_progress.last_state if boot_progress is not None else None


def get_boot_observation(system):
    """Read the markers of a system that change when its host resets.

    ``LastResetTime`` is not used: Dell iDRAC, the only BMC known to
    report it on the System, recalculates it on every read, keeps the old
    value for some time after a reset and then reports values that are
    not valid date-times.

    :param system: an already-fetched sushy System object. Callers are
        responsible for fetching it; this function performs no I/O.
    :returns: a dict that can be stored in ``driver_internal_info``, with
        the key ``state`` (BootProgress ``LastState``) as a string, or
        None where the BMC does not report it.
    """
    state = _get_last_boot_state(system)
    return {'state': state.value if state is not None else None}


def boot_changed_since(before, current):
    """Check whether the host has reset since an earlier observation.

    A reboot request does not reset BootProgress: until the host actually
    resets, the BMC keeps reporting the state the previous boot reached.
    The host has reset if ``LastState`` has changed to one of
    :data:`BOOT_PROGRESS_RESET_STATES`, which are only reported while the
    host is down or early in POST, or from ``OSRunning`` to ``OEM``: a
    boot that has reached the OS cannot move on to ``OEM`` without a new
    boot, and Dell iDRAC may report ``OEM`` for most of the boot after a
    reboot. Any other change proves nothing, as the boot in progress
    before the reboot may simply have moved on, nor does a state missing
    from either observation.

    :param before: an observation from :func:`get_boot_observation` taken
        before the reboot was requested, or None if it could not be read.
    :param current: an observation taken since.
    :returns: True if the host has reset since ``before``, False if
        nothing shows that it has.
    """
    if not before:
        return False
    before_state = before.get('state')
    current_state = current.get('state')
    if before_state is None or current_state == before_state:
        # Nothing to compare with, or nothing has changed.
        return False

    if current_state in _RESET_STATE_VALUES:
        # Only reported while the host is down or early in POST.
        return True

    # A boot that had reached the OS cannot move on to OEM without a new
    # boot. After any other state, OEM may be how that boot ended.
    return (before_state == sushy.BootProgressStates.OS_RUNNING.value
            and current_state == sushy.BootProgressStates.OEM.value)


def check_boot_progress(node, system, target_states):
    """Check a node's Redfish BootProgress against the target states.

    A target state read after a reboot request may still describe the
    previous boot; callers decide whether to trust it, see
    :func:`boot_changed_since`.

    :param node: an ironic node object, used for logging only.
    :param system: an already-fetched sushy System object. Callers are
        responsible for fetching it; this function performs no I/O.
    :param target_states: an iterable of ``sushy.BootProgressStates``
        members that satisfy the gate.
    :returns: a tuple of (status, last_state) where status is a
        BootProgressStatus, and last_state is the
        ``sushy.BootProgressStates`` value observed, or None.
    :raises: sushy.exceptions.SushyError when the BootProgress resource
        cannot be read; callers should retry on the next poll.
    """
    last_state = _get_last_boot_state(system)
    if last_state is None:
        return BootProgressStatus.UNAVAILABLE, None

    if last_state not in target_states:
        LOG.debug('Node %(node)s boot progress: %(state)s, not a target '
                  'state.', {'node': node.uuid, 'state': last_state})
        return BootProgressStatus.WAITING, last_state

    return BootProgressStatus.PASSED, last_state
