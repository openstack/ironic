# Copyright 2016 Intel Corporation
# Copyright 2013 Hewlett-Packard Development Company, L.P.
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

from oslo_config import cfg
from oslo_config import types as cfg_types

from ironic.common import boot_modes
from ironic.common.i18n import _


class Octal(cfg_types.Integer):

    def __call__(self, value):
        if isinstance(value, int):
            return value
        else:
            return int(str(value), 8)


opts = [
    cfg.HostAddressOpt('host_ip',
                       default='0.0.0.0',
                       help=_('The IP address or hostname on which ironic-api '
                              'listens.')),
    cfg.PortOpt('port',
                default=6385,
                help=_('The TCP port on which ironic-api listens.')),
    cfg.StrOpt('unix_socket',
               help=_('Unix socket to listen on. Disables host_ip and port.')),
    cfg.Opt('unix_socket_mode', type=Octal(),
            help=_('File mode (an octal number) of the unix socket to '
                   'listen on. Ignored if unix_socket is not set.')),
    cfg.IntOpt('request_queue_size',
               default=128,
               min=1,
               help=_('The maximum number of pending connections the API '
                      'server allows to queue on its listening socket '
                      '(the listen() backlog) before new connections are '
                      'refused or dropped. The effective value may be '
                      'capped by the operating system, such as by '
                      'net.core.somaxconn on Linux.')),
    cfg.IntOpt('max_limit',
               default=1000,
               mutable=True,
               help=_('The maximum number of items returned in a single '
                      'response from a collection resource.')),
    cfg.StrOpt('public_endpoint',
               mutable=True,
               help=_("Public URL to use when building the links to the API "
                      "resources (for example, \"https://ironic.rocks:6384\")."
                      " If None the links will be built using the request's "
                      "host URL. If the API is operating behind a proxy, you "
                      "will want to change this to represent the proxy's URL. "
                      "Defaults to None. "
                      "Ignored when proxy headers parsing is enabled via "
                      "[oslo_middleware]enable_proxy_headers_parsing option.")
               ),
    cfg.IntOpt('api_workers',
               help=_('Number of workers for OpenStack Ironic API service. '
                      'The default is equal to the number of CPUs available, '
                      'but not more than 4. One worker is used if the CPU '
                      'number cannot be detected.')),
    cfg.BoolOpt('enable_ssl_api',
                default=False,
                help=_("Enable the integrated stand-alone API to service "
                       "requests via HTTPS instead of HTTP. If there is a "
                       "front-end service performing HTTPS offloading from "
                       "the service, this option should be False; note, you "
                       "will want to enable proxy headers parsing with "
                       "[oslo_middleware]enable_proxy_headers_parsing "
                       "option or configure [api]public_endpoint option "
                       "to set URLs in responses to the SSL terminated one.")),
    cfg.BoolOpt('enable_ramdisk_endpoints',
                default=True,
                mutable=True,
                help=_('Whether to enable the ramdisk agent API '
                       'endpoints (lookup, heartbeat, and '
                       'continue_inspection). Set this to False on '
                       'API instances that should not accept requests '
                       'from ramdisk agents, for example the '
                       'public-facing API in a split-horizon '
                       'deployment. When disabled, these endpoints '
                       'return HTTP 403.')),
    cfg.BoolOpt('restrict_lookup',
                default=True,
                mutable=True,
                help=_('Whether to restrict the lookup API to only nodes '
                       'in certain states. Setting this to False can be '
                       'insecure and is not advisable.')),
    cfg.IntOpt('ramdisk_heartbeat_timeout',
               default=300,
               mutable=True,
               help=_('Maximum interval (in seconds) for agent heartbeats.')),
    cfg.StrOpt(
        'network_data_schema',
        default='$pybasedir/api/controllers/v1/network-data-schema.json',
        help=_("Schema for network data used by this deployment.")),
    cfg.BoolOpt('project_admin_can_manage_own_nodes',
                default=True,
                mutable=True,
                help=_('If a project scoped administrative user is permitted '
                       'to create/delete baremetal nodes in their project.')),
    cfg.ListOpt('disallowed_enrollment_boot_modes',
                item_type=cfg_types.String(
                    choices=[
                        (boot_modes.UEFI, _('UEFI boot mode')),
                        (boot_modes.LEGACY_BIOS, _('Legacy BIOS boot mode'))],
                ),
                default=[],
                mutable=True,
                help=_("Specifies a list of boot modes that are not allowed "
                       "during enrollment. Eg: ['bios']")),
    cfg.StrOpt('cert_file',
               help="Certificate file to use when starting "
                    "the server securely."),
    cfg.StrOpt('key_file',
               help="Private key file to use when starting "
                    "the server securely."),
    cfg.StrOpt(
        'server_tls_minimum_version',
        deprecated_name='tls_minimum_version',
        default='1.3',
        choices=[
            ('1.2',
             _('Require TLS 1.2 as the minimum version.')),
            ('1.3',
             _('Require TLS 1.3 as the minimum version. '
               'Recommended for Post-Quantum Cryptography '
               'readiness as PQC key exchange is only '
               'available in TLS 1.3.')),
        ],
        help=_("Set the minimum TLS protocol version for "
               "the integrated API server when "
               "[api]enable_ssl_api is True. Defaults to "
               "TLS 1.3 since TLS 1.0 and 1.1 are "
               "deprecated (RFC 8996). This option has "
               "no effect when TLS is terminated by an "
               "external service such as a reverse proxy "
               "or a WSGI application container.")),
    cfg.StrOpt(
        'server_tls_ciphers',
        deprecated_name='tls_ciphers',
        help=_("Set the list of available ciphers for the "
               "integrated API server. The value should be "
               "a string in the OpenSSL cipher list format. "
               "Has no effect when [api]enable_ssl_api is "
               "False or when TLS is terminated by an "
               "external service.")),
    cfg.IntOpt('max_json_body_depth',
               default=25,
               min=8,
               mutable=True,
               help=_('Maximum JSON nesting depth allowed in API '
                      'request bodies. Requests exceeding this '
                      'depth are rejected with HTTP 400 to prevent '
                      'recursion-based crashes in the JSON parser. '
                      'The deepest known legitimate structure in '
                      'the Ironic API is approximately 7 levels '
                      '(configdrive network_data).')),
    cfg.IntOpt('max_json_body_size',
               default=1024,
               min=4,
               mutable=True,
               help=_('Maximum size of a JSON request body, '
                      'in KiB. Requests with a Content-Length '
                      'exceeding this value are rejected with '
                      'HTTP 413 before the body is read into '
                      'memory. The node provision and inspection '
                      'endpoints use the separate '
                      '[api]max_json_body_size_provision and '
                      '[api]max_json_body_size_inspection limits '
                      'respectively. Defaults to 1 MiB.')),
    cfg.IntOpt('max_json_body_size_provision',
               default=65536,
               min=4,
               mutable=True,
               help=_('Maximum size of a JSON request body '
                      'for the node provision state endpoint, '
                      'in KiB. This endpoint may carry '
                      'configdrive data and deploy steps. '
                      'Defaults to 64 MiB.')),
    cfg.IntOpt('max_json_body_size_inspection',
               default=16384,
               min=4,
               mutable=True,
               help=_('Maximum size of a JSON request body '
                      'for the continue_inspection endpoint, '
                      'in KiB. Inspection data from the '
                      'ramdisk may include system logs such '
                      'as the journal, making the payload '
                      'significantly larger than normal API '
                      'requests. Defaults to 16 MiB.')),
    cfg.ListOpt('middleware',
                default=[],
                help=_('Comma-separated list of WSGI middleware to load '
                       'from the ironic.api.middleware entry point namespace. '
                       'Middleware are applied in the order specified, '
                       'wrapping the API application. This allows operators '
                       'to add custom request processing (validation, '
                       'logging, '
                       'rate limiting, etc.) without modifying Ironic code. '
                       'External packages can register middleware by adding '
                       'entry points to the ironic.api.middleware namespace. '
                       'Each middleware must be a callable that accepts a '
                       'WSGI application and returns a wrapped application.')),
    cfg.ListOpt('disallow_deploy_steps',
                default=['vendor.send_raw'],
                mutable=True,
                help=_("List of steps not allowed across the deploy "
                       "workflow. Each entry should be in 'interface.step' "
                       "format, e.g. ['raid.apply_configuration']. "
                       "Applies to user-requested steps, deploy template "
                       "steps, and driver steps alike.")),
    cfg.ListOpt('disallow_service_steps',
                default=['vendor.send_raw'],
                mutable=True,
                help=_("List of steps not allowed across the service "
                       "workflow. Each entry should be in 'interface.step' "
                       "format, e.g. "
                       "['bios.factory_reset','bios.apply_configuration']. "
                       "Applies to user-requested steps and driver steps "
                       "alike.")),
    cfg.ListOpt('disallow_clean_steps',
                default=['vendor.send_raw'],
                mutable=True,
                help=_("List of steps not allowed across the clean "
                       "workflow. Each entry should be in 'interface.step' "
                       "format, e.g. "
                       "['bios.factory_reset','bios.apply_configuration']. "
                       "Applies to user-requested (manual) steps, "
                       "automated cleaning steps, and runbook steps "
                       "alike.")),
]


validation_opts = [
    cfg.StrOpt(
        'response_validation',
        choices=(
            (
                'error',
                'Raise a HTTP 500 (Server Error) for responses that fail '
                'response body schema validation',
            ),
            (
                'warn',
                'Log a warning for responses that fail response body schema '
                'validation',
            ),
            (
                'ignore',
                'Ignore response body schema validation failures',
            ),
        ),
        default='warn',
        help=_("""\
Configure validation of API responses.

``warn`` is the current recommendation for production environments and
``error`` should only be used in testing environments.

If you find it necessary to enable the ``ignore`` option, please report the
issues you are seeing to the Nova team so we can improve our schemas.
"""),
    ),
]


opt_group = cfg.OptGroup(name='api',
                         title='Options for the ironic-api service')


def register_opts(conf):
    conf.register_group(opt_group)
    conf.register_opts(opts, group=opt_group)
    conf.register_opts(validation_opts, group=opt_group)
