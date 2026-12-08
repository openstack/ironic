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

"""Shared TLS utilities for Ironic.

This module consolidates TLS-related constants, adapters, and helpers
that were previously duplicated across image_service, agent_client,
and wsgi_service.
"""

import os
import ssl

from requests import adapters as req_adapters

from ironic.common.i18n import _


TLS_VERSION_MAP = {
    '1.2': ssl.TLSVersion.TLSv1_2,
    '1.3': ssl.TLSVersion.TLSv1_3,
}

# Redfish BMCs are allowed to negotiate TLS 1.1, which the map above
# deliberately omits for Ironic's own services. sushy accepts '1.1',
# '1.2' and '1.3' for ``tls_min_version``, and the async Redfish client
# has to accept the same set so that a node configured for the
# synchronous driver keeps working when it is handled asynchronously.
REDFISH_TLS_VERSION_MAP = dict(TLS_VERSION_MAP,
                               **{'1.1': ssl.TLSVersion.TLSv1_1})


def check_tls_version_supported(version_str):
    """Validate that the requested TLS version is available.

    Checks both compile-time flags and runtime crypto policy
    to ensure the configured TLS version can actually be used.
    Raises RuntimeError with a clear message at startup rather
    than letting the service fail later with an opaque SSL
    error.
    """
    version = TLS_VERSION_MAP[version_str]

    if not getattr(ssl, f'HAS_{version.name}', False):
        raise RuntimeError(
            _("TLS %(ver)s is not supported by the "
              "installed version of OpenSSL "
              "(ssl.HAS_%(attr)s is not set).")
            % {'ver': version_str, 'attr': version.name}
        )

    ctx = ssl.create_default_context()
    max_ver = ctx.maximum_version
    if (max_ver != ssl.TLSVersion.MAXIMUM_SUPPORTED
            and version > max_ver):
        raise RuntimeError(
            _("TLS %(ver)s exceeds the maximum TLS "
              "version allowed by the system crypto "
              "policy.")
            % {'ver': version_str}
        )


class TLSHTTPAdapter(req_adapters.HTTPAdapter):
    """HTTPS adapter with configurable TLS settings."""

    def __init__(self, ssl_context=None, **kwargs):
        self._ssl_context = ssl_context
        super().__init__(**kwargs)

    def init_poolmanager(self, *args, **kwargs):
        if self._ssl_context:
            kwargs['ssl_context'] = self._ssl_context
        super().init_poolmanager(*args, **kwargs)


def build_ssl_context(tls_minimum_version=None, tls_ciphers=None):
    """Create an ssl.SSLContext with the given TLS constraints.

    :param tls_minimum_version: Minimum TLS version string
        (e.g. '1.2', '1.3') or None.
    :param tls_ciphers: OpenSSL cipher string or None.
    :returns: A configured ssl.SSLContext, or None if both
        params are falsy.
    """
    if not tls_minimum_version and not tls_ciphers:
        return None

    ctx = ssl.create_default_context()
    # Verification is handled separately via the requests
    # verify parameter; default to permissive here so that
    # the caller's verify setting remains the single source
    # of truth.
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    if tls_minimum_version:
        ctx.minimum_version = TLS_VERSION_MAP[tls_minimum_version]

    if tls_ciphers:
        ctx.set_ciphers(tls_ciphers)

    return ctx


def build_httpx_verify(verify=True, tls_min_version=None, tls_ciphers=None):
    """Build the ``verify`` argument for an httpx client.

    This is the httpx counterpart of :func:`build_ssl_context`, and it
    deliberately does not reuse it. ``build_ssl_context`` is written for
    requests, which keeps its own ``verify`` parameter as the source of
    truth and layers certificate verification on top of the context it is
    handed, so that context is built with verification switched off.

    httpx has no such layering: when an :class:`ssl.SSLContext` is passed
    as ``verify`` it *is* the whole verification configuration. Handing
    httpx the context from ``build_ssl_context`` would therefore silently
    disable certificate verification. So when a context is needed here,
    the trust settings implied by ``verify`` are applied to it.

    :param verify: ``True`` to verify against the system trust store,
        ``False`` to disable verification, or a path to a CA certificate
        file or directory.
    :param tls_min_version: Minimum TLS version, one of '1.1', '1.2' or
        '1.3', or None to leave it to the system crypto policy.
    :param tls_ciphers: OpenSSL cipher list string, or None for the
        system defaults.
    :returns: ``verify`` unchanged when no TLS constraints were asked
        for, otherwise an :class:`ssl.SSLContext` carrying both the
        constraints and the trust settings.
    :raises: ValueError if ``tls_min_version`` is not a recognised
        version or ``tls_ciphers`` is not a valid cipher list.
    """
    if not tls_min_version and not tls_ciphers:
        # Nothing to constrain, let httpx handle the simple cases so we
        # do not take over trust store handling for no reason.
        return verify

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    if tls_min_version:
        try:
            ctx.minimum_version = REDFISH_TLS_VERSION_MAP[tls_min_version]
        except KeyError:
            raise ValueError(
                _("tls_min_version must be one of '1.1', '1.2' or '1.3', "
                  "got: %s") % tls_min_version)

    if tls_ciphers:
        try:
            ctx.set_ciphers(tls_ciphers)
        except ssl.SSLError as e:
            raise ValueError(
                _("Invalid cipher specification %(ciphers)s: %(error)s")
                % {'ciphers': tls_ciphers, 'error': e})

    if verify is False:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    elif isinstance(verify, str):
        # PROTOCOL_TLS_CLIENT already requires a verified certificate and
        # a matching hostname; only the trust anchors have to be added.
        if os.path.isdir(verify):
            ctx.load_verify_locations(capath=verify)
        else:
            ctx.load_verify_locations(cafile=verify)
    else:
        ctx.load_default_certs(ssl.Purpose.SERVER_AUTH)

    return ctx
