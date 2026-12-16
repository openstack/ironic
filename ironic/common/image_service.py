# Copyright 2010 OpenStack Foundation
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


import abc
import datetime
from http import client as http_client
from operator import itemgetter
import os
import shutil
from urllib import parse as urlparse

from oslo_log import log
from oslo_utils import strutils
from oslo_utils import uuidutils
import requests

from ironic.common import checksum_utils
from ironic.common import exception
from ironic.common.glance_service.image_service import GlanceImageService
from ironic.common.i18n import _
from ironic.common import oci_registry
from ironic.common import tls_utils
from ironic.common import utils
from ironic.conf import CONF

IMAGE_CHUNK_SIZE = 1024 * 1024  # 1mb

# Re-export so that existing references (including tests) continue
# to resolve via image_service.TLSHTTPAdapter.
TLSHTTPAdapter = tls_utils.TLSHTTPAdapter


def _build_webserver_session():
    """Build a requests Session with TLS settings from config.

    :returns: A requests.Session, optionally configured with
              TLS minimum version and cipher restrictions.
    """
    session = requests.Session()
    ctx = tls_utils.build_ssl_context(
        tls_minimum_version=CONF.webserver_tls_minimum_version,
        tls_ciphers=CONF.webserver_tls_ciphers)
    if ctx:
        adapter = TLSHTTPAdapter(ssl_context=ctx)
        session.mount('https://', adapter)
    return session

# NOTE(JayF): This is the check-of-last-resort; we also have an allowlist
# enabled by default. These represent paths that under no circumstances should
# we access for file:// URLs
BLOCKED_FILE_URL_PATHS = {'/dev', '/sys', '/proc', '/boot', '/etc', '/run'}

LOG = log.getLogger(__name__)


class BaseImageService(object, metaclass=abc.ABCMeta):
    """Provides retrieval of disk images."""

    @abc.abstractmethod
    def validate_href(self, image_href):
        """Validate image reference.

        :param image_href: Image reference.
        :raises: exception.ImageRefValidationFailed.
        :returns: Information needed to further operate with an image.
        """

    @abc.abstractmethod
    def download(self, image_href, image_file, checksum=None,
                 checksum_algo=None):
        """Downloads image to specified location.

        :param image_href: Image reference.
        :param image_file: File object to write data to.
        :param checksum: Expected checksum value for validation during
                         transfer.
        :param checksum_algo: Algorithm for checksum (e.g., 'md5',
                              'sha256').
        :raises: exception.ImageRefValidationFailed.
        :raises: exception.ImageDownloadFailed.
        """

    @abc.abstractmethod
    def show(self, image_href):
        """Get dictionary of image properties.

        :param image_href: Image reference.
        :raises: exception.ImageRefValidationFailed.
        :returns: dictionary of image properties. It has three of them: 'size',
            'updated_at' and 'properties'. 'updated_at' attribute is a naive
            UTC datetime object.
        """

    @property
    def is_auth_set_needed(self):
        """Property to notify the caller if it needs to set authentication."""
        return False

    @property
    def transfer_verified_checksum(self):
        """The transferred artifact checksum."""
        return None


def is_host_auth_permitted(image_href):
    """Check if credentials should be sent to the host in image_href.

    When ``[deploy]image_server_auth_hosts`` is configured, the image
    URL's hostname must match an entry in the list for credentials to
    be sent.

    When ``[deploy]image_server_auth_hosts`` is not configured, the
    behavior depends on
    ``[deploy]image_server_auth_permit_unknown_hosts``:

    * ``True``: credentials are sent to all hosts, preserving the
      prior backwards-compatible behavior.
    * ``False`` (default): credentials are not sent to any host unless
      it is listed in ``image_server_auth_hosts``.

    Schemes which do not transmit credentials to a remote host, such
    as ``file://`` and bare references without a scheme (e.g. a Glance
    image UUID), are always permitted. Remote schemes which may carry
    credentials, namely ``http``, ``https`` and ``oci``, are subject to
    host filtering.

    Entries in the list may be exact hostnames or domain suffixes
    prefixed with a dot. For example, ``.example.com`` matches
    ``images.example.com`` and ``backup.example.com`` but does
    not match the bare ``example.com``.

    :param image_href: URL of the image being accessed.
    :returns: True if credentials may be sent, False otherwise.
    """
    parsed = urlparse.urlparse(image_href)
    if parsed.scheme not in ('http', 'https', 'oci'):
        return True
    permitted_hosts = CONF.deploy.image_server_auth_hosts
    if not permitted_hosts:
        if CONF.deploy.image_server_auth_permit_unknown_hosts:
            return True
        LOG.debug(
            'Credentials will not be sent for image %s '
            'because image_server_auth_hosts is not '
            'configured and '
            'image_server_auth_permit_unknown_hosts '
            'is False.', image_href)
        return False
    # NOTE(TheJulia): Match on the hostname only; the port is
    # intentionally ignored so that an entry such as
    # ``images.example.com`` matches regardless of the port used
    # in the image URL. ``parsed.hostname`` excludes any port.
    hostname = parsed.hostname
    if not hostname:
        return False
    for entry in permitted_hosts:
        if entry.startswith('.'):
            if hostname.endswith(entry):
                return True
        elif hostname == entry:
            return True
    LOG.debug(
        'Credentials will not be sent for image %s '
        'because host %s is not in the permitted '
        'image_server_auth_hosts list.',
        image_href, hostname)
    return False


class HttpImageService(BaseImageService):
    """Provides retrieval of disk images using HTTP."""

    def __init__(self):
        self._transfer_verified_checksum = None
        self.session = _build_webserver_session()

    @property
    def transfer_verified_checksum(self):
        """The transferred artifact checksum."""
        return self._transfer_verified_checksum

    @staticmethod
    def gen_auth_from_conf_user_pass(image_href):
        """This function is used to pass the credentials to the chosen

           credential verifier and in case the verification is successful
           generate the compatible authentication object that will be used
           with the request(s). This function handles the authentication object
           generation for authentication strategies that are username+password
           based. Credentials are collected from the oslo.config framework.

        :param image_href: href of the image that is being acted upon

        :return: Authentication object used directly by the request library
        :rtype: requests.auth.HTTPBasicAuth
        """

        image_server_user = None
        image_server_password = None

        if CONF.deploy.image_server_auth_strategy == 'http_basic':
            if not is_host_auth_permitted(image_href):
                return None
            HttpImageService.verify_basic_auth_cred_format(
                CONF.deploy.image_server_user,
                CONF.deploy.image_server_password,
                image_href)
            image_server_user = CONF.deploy.image_server_user
            image_server_password = CONF.deploy.image_server_password
        else:
            return None

        return requests.auth.HTTPBasicAuth(image_server_user,
                                           image_server_password)

    @staticmethod
    def verify_basic_auth_cred_format(image_href, user=None, password=None):
        """Verify basic auth credentials used for image head request.

        :param user: auth username
        :param password: auth password
        :raises: exception.ImageRefValidationFailed if the credentials are not
            present
        """
        expected_creds = {'image_server_user': user,
                          'image_server_password': password}
        missing_creds = []
        for key, value in expected_creds.items():
            if not value:
                missing_creds.append(key)
        if missing_creds:
            raise exception.ImageRefValidationFailed(
                image_href=image_href,
                reason=_("Missing %s fields from HTTP(S) "
                         "basic auth config") % missing_creds
            )

    def validate_href(self, image_href, secret=False):
        """Validate HTTP image reference.

        :param image_href: Image reference.
        :param secret: Specify if image_href being validated should not be
            shown in exception message.
        :raises: exception.ImageRefValidationFailed if HEAD request failed or
            returned response code not equal to 200.
        :returns: Response to HEAD request.
        """
        output_url = 'secreturl' if secret else image_href

        try:
            verify = strutils.bool_from_string(CONF.webserver_verify_ca,
                                               strict=True)
        except ValueError:
            verify = CONF.webserver_verify_ca

        try:
            auth = HttpImageService.gen_auth_from_conf_user_pass(image_href)
            # NOTE(TheJulia): Head requests do not work on things that are not
            # files, but they can be responded with redirects or a 200 OK....
            response = self.session.head(
                image_href, verify=verify,
                timeout=CONF.webserver_verify_timeout,
                auth=auth, allow_redirects=True)

            if (response.status_code == http_client.FORBIDDEN
                    and str(image_href).endswith('/')):
                LOG.warning('Attempted to validate a URL %s, however we '
                            'received an HTTP Forbidden response and the '
                            'url ends with trailing slash (/), suggesting '
                            'non-image deploy may be in progress with '
                            'a webserver which is not permitting an index '
                            'to be generated. We will treat this as valid, '
                            'but return the response.', image_href)
                return response

            # NOTE(TheJulia): Any file list reply will proceed past here just
            # fine as they are conveyed as an HTTP 200 OK response with a
            # server rendered HTML document payload.
            if response.status_code != http_client.OK:
                raise exception.ImageRefValidationFailed(
                    image_href=output_url,
                    reason=_("Got HTTP code %s instead of 200 in response "
                             "to HEAD request.") % response.status_code)

        except (OSError, requests.ConnectionError,
                requests.RequestException) as e:
            raise exception.ImageRefValidationFailed(image_href=output_url,
                                                     reason=str(e))
        return response

    def download(self, image_href, image_file, checksum=None,
                 checksum_algo=None):
        """Downloads image to specified location.

        :param image_href: Image reference.
        :param image_file: File object to write data to.
        :param checksum: Expected checksum value for validation during
                         transfer.
        :param checksum_algo: Algorithm for checksum (e.g., 'md5',
                              'sha256').
        :raises: exception.ImageRefValidationFailed if GET request returned
            response code not equal to 200.
        :raises: exception.ImageDownloadFailed if:
            * IOError happened during file write;
            * GET request failed.
        :raises: exception.ImageChecksumError if checksum validation fails.
        """
        # Reset transfer checksum for new download
        self._transfer_verified_checksum = None

        try:
            verify = strutils.bool_from_string(CONF.webserver_verify_ca,
                                               strict=True)
        except ValueError:
            verify = CONF.webserver_verify_ca

        try:
            auth = HttpImageService.gen_auth_from_conf_user_pass(image_href)
            response = self.session.get(
                image_href, stream=True, verify=verify,
                timeout=CONF.webserver_connection_timeout,
                auth=auth)
            if response.status_code != http_client.OK:
                raise exception.ImageRefValidationFailed(
                    image_href=image_href,
                    reason=_("Got HTTP code %s instead of 200 in response "
                             "to GET request.") % response.status_code)

            # If checksum validation is requested, use TransferHelper
            # to calculate checksum during download
            if checksum and checksum_algo:
                try:
                    download_helper = checksum_utils.TransferHelper(
                        response, checksum_algo, checksum,
                        chunk_size=IMAGE_CHUNK_SIZE)
                    for chunk in download_helper:
                        image_file.write(chunk)

                    # Verify checksum matches
                    if download_helper.checksum_matches:
                        # Store verified checksum in algo:value format
                        self._transfer_verified_checksum = (
                            f"{checksum_algo}:{checksum}")
                        LOG.debug("Verified checksum during download of image "
                                  "%(image)s: %(algo)s:%(checksum)s",
                                  {'image': image_href, 'algo': checksum_algo,
                                   'checksum': checksum})
                    else:
                        raise exception.ImageChecksumError()
                except (exception.ImageChecksumAlgorithmFailure, ValueError):
                    # Fall back to download without checksumming
                    LOG.warning("Checksum algorithm %(algo)s not available, "
                                "downloading without incremental checksum for "
                                "image %(image)s",
                                {'algo': checksum_algo, 'image': image_href})
                    # NOTE(JayF): Must use iter_content with explicit chunk
                    # size. See IMAGE_CHUNK_SIZE definition for details.
                    for chunk in response.iter_content(
                            chunk_size=IMAGE_CHUNK_SIZE):
                        image_file.write(chunk)
            else:
                # No checksum requested, just stream and write.
                # NOTE(JayF): Must use iter_content with explicit chunk
                # size. See IMAGE_CHUNK_SIZE definition for details.
                for chunk in response.iter_content(
                        chunk_size=IMAGE_CHUNK_SIZE):
                    image_file.write(chunk)

        except (OSError, requests.ConnectionError, requests.RequestException,
                IOError) as e:
            raise exception.ImageDownloadFailed(image_href=image_href,
                                                reason=str(e))

    def show(self, image_href):
        """Get dictionary of image properties.

        :param image_href: Image reference.
        :raises: exception.ImageRefValidationFailed if:
            * HEAD request failed;
            * HEAD request returned response code not equal to 200;
            * Content-Length header not found in response to HEAD request.
        :returns: dictionary of image properties. It has three of them: 'size',
            'updated_at' and 'properties'. 'updated_at' attribute is a naive
            UTC datetime object.
        """
        response = self.validate_href(image_href)
        image_size = response.headers.get('Content-Length')
        if image_size is None:
            raise exception.ImageRefValidationFailed(
                image_href=image_href,
                reason=_("Cannot determine image size as there is no "
                         "Content-Length header specified in response "
                         "to HEAD request."))

        # Parse last-modified header to return naive datetime object
        str_date = response.headers.get('Last-Modified')
        date = None
        if str_date:
            http_date_format_strings = [
                '%a, %d %b %Y %H:%M:%S GMT',  # RFC 822
                '%A, %d-%b-%y %H:%M:%S GMT',  # RFC 850
                '%a %b %d %H:%M:%S %Y'        # ANSI C
            ]
            for fmt in http_date_format_strings:
                try:
                    date = datetime.datetime.strptime(str_date, fmt)
                    break
                except ValueError:
                    continue

        no_cache = 'no-store' in response.headers.get('Cache-Control', '')

        return {
            'size': int(image_size),
            'updated_at': date,
            'properties': {},
            'no_cache': no_cache,
        }

    @staticmethod
    def get(image_href, max_request_size=None):
        """Downloads content and returns the response text.

        :param image_href: Image reference.
        :param max_request_size: Optional maximum size, in bytes, of the
            response body. When set to a value greater than zero, the response
            is read incrementally and an exception is raised if the content
            exceeds this size. A value of ``None`` or ``0`` disables the limit.
        :raises: exception.ImageRefValidationFailed if GET request returned
            response code not equal to 200.
        :raises: exception.ImageDownloadFailed if:
            * IOError happened during file write;
            * GET request failed;
            * the response exceeds ``max_request_size``.
        """

        try:

            verify = strutils.bool_from_string(CONF.webserver_verify_ca,
                                               strict=True)
        except ValueError:
            verify = CONF.webserver_verify_ca

        try:
            auth = HttpImageService.gen_auth_from_conf_user_pass(image_href)
            session = _build_webserver_session()
            response = session.get(
                image_href, stream=bool(max_request_size), verify=verify,
                timeout=CONF.webserver_connection_timeout,
                auth=auth)
            if response.status_code != http_client.OK:
                raise exception.ImageRefValidationFailed(
                    image_href=image_href,
                    reason=_("Got HTTP code %s instead of 200 in response "
                             "to GET request.") % response.status_code)

            if max_request_size:
                content = bytearray()
                for chunk in response.iter_content(chunk_size=8192):
                    content.extend(chunk)
                    if len(content) > max_request_size:
                        response.close()
                        raise exception.ImageDownloadFailed(
                            image_href=image_href,
                            reason=_("Response exceeds the maximum permitted "
                                     "size of %s bytes.") % max_request_size)
                encoding = response.encoding or 'utf-8'
                return content.decode(encoding, errors='replace')

            return response.text

        except (OSError, requests.ConnectionError, requests.RequestException,
                IOError) as e:
            raise exception.ImageDownloadFailed(image_href=image_href,
                                                reason=str(e))


class OciImageService(BaseImageService):
    """Image Service class for accessing an OCI Container Registry."""

    # Holding place on the instantiated class for the image processing
    # request to house authentication data, because we have to support
    # varying authentication to backend services.
    _user_auth_data = None

    # Field to house the verified checksum of the last downloaded content
    # by the running class.
    _verified_checksum = None

    _client = None

    def __init__(self):
        verify = (CONF.webserver_verify_ca if CONF.oci.verify_ca is None
                  else CONF.oci.verify_ca)
        try:
            verify = strutils.bool_from_string(verify, strict=True)
        except ValueError:
            pass  # Assume a path to a CA bundle

        # Creates a client which we can use for actions.
        # Note, this is not yet authenticated!
        self._client = oci_registry.OciClient(verify=verify)

    def _validate_url_is_specific(self, image_href):
        """Identifies if the supplied image_href is a manifest pointer.

        Identifies if the image_href value is specific, and performs basic
        data validation on the digest value to ensure it is as expected.
        As a note, this does *not* consider a URL with a tag value as
        specific enough, because that is a starting point in the data
        structure view which can have multiple artifacts nested within
        that view.

        :param image_href: The user supplied image_href value to evaluate
                           if the URL is specific to to a specific manifest,
                           or is otherwise generalized and needs to be
                           identified.
        :raises: OciImageNotSpecific if the supplied image_href lacks a
                 required manifest digest value, or if the digest value
                 is not understood.
        :raises: ImageRefValidationFailed if the supplied image_href
                 appears to be malformed and lacking a digest value,
                 or if the supplied data and values are the incorrect
                 length and thus invalid.
        """
        href = urlparse.urlparse(image_href)
        # Identify if we have an @ character denoting manifest
        # reference in the path.
        split_path = str(href.path).split('@')
        if len(split_path) < 2:
            # Lacks a manifest digest pointer being referenced.
            raise exception.OciImageNotSpecific(image_ref=image_href)
        # Extract the digest for evaluation.
        hash_array = split_path[1].split(':')
        if len(hash_array) < 2:
            # We cannot parse something we don't understand. Specifically the
            # supplied data appaears to be invalid.
            raise exception.ImageRefValidationFailed(
                image_href=image_href,
                reason='Lacking required digest value')
        algo = hash_array[0].lower()
        value = hash_array[1].lower()

        # Sanity check the checksum hash lengths to match types we expect.
        # NOTE(TheJulia): Generally everything is sha256 with container
        # registries, however there are open patches to also embrace sha512
        # in the upstream registry code base.
        if 'sha256' == algo:
            if 64 != len(value):
                raise exception.ImageRefValidationFailed(
                    image_href=image_href,
                    reason='Manifest digest length incorrect and does not '
                           'match the expected lenngth of the algorithm.')
        elif 'sha512' == algo:
            # While sha256 seems to be the convention, the go libraries and
            # even the transport reference don't seem to explicitly set an
            # expectation of what type. This is likely some future proofing
            # more than anything else.
            if 128 != len(value):
                raise exception.ImageRefValidationFailed(
                    image_href=image_href,
                    reason='Manifest digest length incorrect and does not '
                           'match the expected lenngth of the algorithm.')
        else:
            LOG.error('Failed to parse %(image_href)s, unknown digest '
                      'algorithm %(algo)s.',
                      {'image_href': image_href,
                       'algo': algo})
            raise exception.OciImageNotSpecific(image_ref=image_href)

    def validate_href(self, image_href, secret=None):
        """Validate OCI image reference.

        This method is an alias of the ``show`` method on this class, which
        exists only for API compatibility reasons. Ultimately, the show
        method performs all of the same validation required.

        :param image_href: Image reference.
        :param secret: Unused setting.
        :raises: exception.ImageRefValidationFailed
        :raises: exception.OciImageNotSpecific
        :returns: Identical output to the ``show`` method on this class
                  as this method is an alias of the ``show``.
        """

        return self.show(image_href)

    def download(self, image_href, image_file, checksum=None,
                 checksum_algo=None):
        """Downloads image to specified location.

        :param image_href: Image reference.
        :param image_file: File object to write data to.
        :param checksum: Expected checksum value for validation during
                         transfer. (Currently unused, OCI validates via
                         manifest digest.)
        :param checksum_algo: Algorithm for checksum (e.g., 'md5',
                              'sha256'). (Currently unused, OCI validates
                              via manifest digest.)
        :raises: exception.ImageRefValidationFailed.
        :raises: exception.ImageDownloadFailed.
        :raises: exception.OciImageNotSpecific.
        """
        # Call not permitted until we have a specific image_source.
        self._validate_url_is_specific(image_href)
        csum = self._client.download_blob_from_manifest(image_href,
                                                        image_file)
        self._verified_checksum = csum

    def show(self, image_href):
        """Get dictionary of image properties.

        :param image_href: Image reference.
        :raises: exception.ImageRefValidationFailed.
        :raises: exception.OciImageNotSpecific.
        :returns: dictionary of image properties. It has three of them: 'size',
            'checksum', and 'digest'
        """
        self._validate_url_is_specific(image_href)
        manifest = self._client.get_manifest(image_href)
        if self.is_oci_artifact_image(manifest):
            image_type = 'artifact'
            layers = manifest.get('layers', [{}])
            size = layers[0].get('size', 0)
            digest = layers[0].get('digest')
        else:
            # Assume this conventional container image is a bootc image
            image_type = 'bootc'
            config = manifest.get('config', {})
            # Infer the size from the sum of the layers
            size = config.get('size', 0)
            for layer in manifest.get('layers', [{}]):
                size += layer.get('size', 0)

            # The most meaningful digest is in a digest based URL
            href = urlparse.urlparse(image_href)
            if href.path and '@' in href.path:
                digest = str(href.path).split('@')[1]
            else:
                # Use the config digest as a unique-enough fallback
                digest = config.get('digest')

        checksum = None
        if digest and ':' in digest:
            # This should always be the case, but just being
            # defensive given array interaction.
            checksum = digest.split(':')[1]
        # Return values to the caller so size handling can be
        # navigated with the image cache, checksum saved to make
        # everyone happy, and the original digest value to help
        # generate a blob url path to enable download.
        return {'size': size,
                'checksum': checksum,
                'digest': digest,
                'image_type': image_type}

    @property
    def is_auth_set_needed(self):
        """Property to notify the caller if it needs to set authentication."""
        return True

    @property
    def transfer_verified_checksum(self):
        """Property to notify the caller if it needs to set authentication."""
        return self._verified_checksum

    def set_image_auth(self, image_url, auth_data):
        """Sets the supplied auth_data dictionary on the class for use later.

        Provides a mechanism to inform the image service of specific
        credentials without wiring this in as a first class citizen in
        all image service interfaces.

        :param auth_data: The authentication data dictionary holding username,
                          password, or other authentication data which may
                          be used by this client class.
        :returns: None
        :raises: AssertionError should this method be called twice
                 in the same workflow.
        """
        if self._user_auth_data:
            raise AssertionError("BUG: _user_auth_data should only be set"
                                 "once in a overall workflow.")
        if not auth_data and not CONF.oci.authentication_config:
            # We have no data, and no settings, we should just quietly
            # return, there is nothing to do.
            return
        if auth_data:
            # Set a username and password. Bearer auth expects
            # no valid user name in the code path of the oci client.
            # The important as the passwords with bearer auth are
            # full tokens.
            self._user_auth_data = auth_data
            username = auth_data.get('username')
            password = auth_data.get('password')
        else:
            # Set username and password to None so the OCI client loads
            # auth data from configuration.
            username = None
            password = None
        self._client.authenticate(image_url, username, password)

    def _filter_manifests(self, manifests, image_download_source=None,
                          cpu_arch=None):
        # Determine our preferences for matching
        if image_download_source == 'local':
            # When the image is served from the conductor, it makes sense to
            # download the smaller variant (i.e. qcow2) and convert locally.
            # Raw images are used when compressed ones are unavailable.
            disk_format_priority = {'qcow2': 1,
                                    'qemu': 2,
                                    'raw': 3,
                                    'applehv': 4}
        else:
            # When IPA downloads the image directly, it is preferred to let it
            # download a raw image because it enables direct streaming to the
            # target block device. Compressed images are also possible.
            # Note: applehv appears to be a raw image.
            disk_format_priority = {'qcow2': 3,
                                    'qemu': 4,
                                    'raw': 1,
                                    'applehv': 2}

        # First thing to do, filter by disk types
        # and assign a selection priority... since Ironic can handle
        # several different formats without issue.
        new_manifests = []
        for manifest in manifests:
            # First evaluate the architecture because ironic can operated in
            # an architecture agnostic mode... and we *can* match on it, but
            # it is one of the most constraining factors.
            if cpu_arch:
                # NOTE(TheJulia): amd64 is the noted standard format in the
                # API for x86_64. One thing, at least observing quay.io hosted
                # artifacts is that there is heavy use of x86_64 as instead
                # of amd64 as expected by the specification. This same sort
                # of pattern extends to arm64/aarch64.
                if cpu_arch in ['x86_64', 'amd64']:
                    possible_cpu_arch = ['x86_64', 'amd64']
                elif cpu_arch in ['arm64', 'aarch64']:
                    possible_cpu_arch = ['aarch64', 'arm64']
                else:
                    possible_cpu_arch = [cpu_arch]
                # Extract what the architecture is noted for the image, from
                # the platform field.
                architecture = manifest.get('platform', {}).get('architecture')
                if architecture and architecture not in possible_cpu_arch:
                    # skip onward, we don't have a localized match
                    continue

            disktype = manifest.get('annotations', {}).get('disktype')
            if disktype in disk_format_priority:
                manifest['_priority'] = disk_format_priority[disktype]
            elif not disktype:
                manifest['_priority'] = 100
            else:
                continue

            # Normalize and cache the disk type for further processing
            if disktype == 'applehv':
                disktype = 'raw'
            elif disktype and disktype != 'raw':
                disktype = 'qcow2'

            manifest['_disktype'] = disktype
            new_manifests.append(manifest)

        return sorted(new_manifests, key=itemgetter('_priority'))

    def is_oci_artifact_image(self, manifest):
        """Detect if the container image has an OCI Artifact

        :param image_href: The manifest to detect from
        :returns: True if the manifest config is empty or the manifest
                  artifactType is set to an actual value
        """

        # Check if artifactType is set (OCI 1.1+ artifact format)
        if manifest.get('artifactType'):
            return True

        # Check if config has empty mediaType (ORAS artifact format)
        config = manifest.get('config', {})
        config_media_type = config.get('mediaType')
        return config_media_type == 'application/vnd.oci.empty.v1+json'

    def identify_specific_image(self, image_href, image_download_source=None,
                                cpu_arch=None):
        """Identify a specific OCI Registry Artifact.

        This method supports the caller, but is located in the image service
        code to provide it access to the Container Registry client code which
        holds the lower level methods.

        The purpose of this method is to take the user requested image_href
        and identify the best matching artifact attached to a container
        registry's entry. This is because the container registry can
        contain many artifacts which can be distributed and allocated
        by different types. To achieve this goal, this method utilizes
        the image_download_source to weight the preference of type of
        file to look for, and the CPU architecture to enable support
        for mutli-arch container registries.

        In order to inform the caller about the url, as well as related
        data, such as the manifest which points to the artifact, artifact
        digest, known original filename of the artifact, this method
        returns a dictionary with several fields which may be useful
        to aid in understanding of what artifact was chosen.

        :param image_href: The image URL as supplied by the Ironic user.
        :param image_download_source: The Ironic image_download_source
            value, defaults to None. When a value of 'local' is provided,
            this method prefers selection of qcow images over raw images.
            Otherwise, raw images are the preference.
        :param cpu_arch: The Bare Metal node's defined CPU architecture,
            if any. Defaults to None. When used, a direct match is sought
            in the remote container registry. If 'x86_64' or 'amd64' is used,
            the code searches for the values in the remote registry
            interchangeably due to OCI data model standardizing on `amd64` as
            the default value for 64bit x86 Architectures.
        :returns: A dictionary with multiple values to the caller to aid
            in returning the required HTTP URL, but also metadata about the
            selected artifact including size, filename, blob digest, related
            manifest digest, the remote recorded mediaType value, if the file
            appears compressed, if the file appears to be a raw disk image,
            any HTTP Authorization secret, if applicable, and the OCI
            image manifest URL. As needs could be different based upon
            different selection algorithms and evolving standards/approaches
            in use of OCI registries, the dictionary can also be empty, or
            contain different values and any caller should defensively use
            information as needed. If a record is *not* found, a empty
            dictionary is the result set. Under normal circumstances, the
            result looks something like this example.
            {
            'image_url': 'https://fqdn/path',
            'image_size': 1234567,
            'image_filename': 'filename.raw.zstd',
            'image_checksum': 'f00f...',
            'image_container_blob_digest': 'sha256:f00f...',
            'image_media_type': 'application/zstd,
            'image_compression_type': 'zstd',
            'image_disk_format': 'raw',
            'image_request_authorization_secret': None,
            'oci_image_manifest_url': 'https://fqdn/path@sha256:123f...',
            }
        """
        # TODO(TheJulia): Ideally we should call the referrers endpoint
        # in the remote API, however, it is *very* new only having been
        # approved in Mid-2024, is not widely available. It would allow
        # the overall query sequence to take more of streamlined flow
        # as opposed to the existing code which gets the index and then
        # looks into manifest data.
        # See
        # https://github.com/opencontainers/image-spec/pull/934
        # https://github.com/opencontainers/distribution-spec/pull/335

        # An image_url tells us if we've found something matching what
        # we're looking for.
        image_url = None

        requested_image = urlparse.urlparse(image_href)
        if requested_image.path and '@' in requested_image.path:
            LOG.debug('We have been given a specific URL, as such we are '
                      'skipping specific artifact detection.')

            # We have a specific URL, we don't need to do anything else.
            # FIXME(TheJulia): We need to improve this. Essentially we
            # need to go get the image url
            manifest = self.show(image_href)
            cached_auth = self._client.get_cached_auth()

            # Detect if this is a manifest for an artifact or a bootc image
            if manifest.get('image_type', 'artifact') == 'artifact':
                # Identify the blob URL from the defining manifest for IPA.
                image_url = self._client.get_blob_url(image_href,
                                                      manifest['digest'])
                # NOTE(TheJulia) With the OCI data model, there is *no*
                # way for us to know what the disk image format is.
                # We can't look up, we're pointed at a manifest URL
                # with limited information.
                disktype = 'unknown'
            else:
                # The bootc image is the container image
                image_url = image_href
                # NOTE(stevebaker) The disktype is used to
                # designate whether the image URL is a bootc image
                # stored in a container registry
                disktype = 'bootc'
            return {
                # Return an OCI url in case Ironic is doing the download
                'oci_image_manifest_url': image_href,
                # Return a checksum, so we don't make the checksum code
                # angry!
                'image_checksum': manifest['checksum'],
                'image_url': image_url,
                'image_disk_format': disktype,
                'image_request_authorization_secret': cached_auth,
            }

        # Query the remote API for a list index list of manifests
        artifact_index = self._client.get_artifact_index(image_href)
        manifests = artifact_index.get('manifests', [])
        if len(manifests) < 1:
            mediaType = artifact_index.get('mediaType') or 'unknown'
            if mediaType == oci_registry.MEDIA_OCI_MANIFEST_V1:
                LOG.debug('The artifact index for image %s is a single '
                          'manifest, using its layers', image_href)
                manifests = [artifact_index]
            else:
                LOG.error('Cannot use image %s: the artifact index of type %s '
                          'does not contain a list of manifests: %s',
                          image_href, mediaType, artifact_index)
                # This is likely not going to happen, but we have nothing
                # to identify and deploy based upon, so nothing found
                # for user consistency.
                raise exception.InvalidImageRef(image_href=image_href)

        if image_download_source == 'swift':
            raise exception.InvalidParameterValue(
                err="An image_download_source of swift is incompatible with "
                    "retrieval of artifacts from an OCI container registry.")

        sorted_manifests = self._filter_manifests(
            manifests, image_download_source, cpu_arch)
        LOG.debug('Using manifests %s for image %s',
                  sorted_manifests, image_href)

        # Iterate through the entries of manifests and evaluate them
        # one by one to identify a likely item.
        for manifest in sorted_manifests:
            disktype = manifest['_disktype']
            if not disktype and not self.is_oci_artifact_image(manifest):
                disktype = 'bootc'

            identified_manifest_digest = (
                manifest.get('digest') or manifest.get('dockerContentDigest'))
            layers = manifest.get('layers')
            if not layers:
                blob_manifest = self._client.get_manifest(
                    image_href, identified_manifest_digest)
                layers = blob_manifest.get('layers', [])
            if len(layers) != 1 and disktype != 'bootc':
                # This is a *multilayer* artifact, meaning a container
                # construction, not a blob artifact in the OCI
                # container registry. Odds are we're at the end of
                # the references for what the user has requested
                # consideration of as well, so it is good to log here.
                LOG.info('Skipping consideration of container '
                         'registry manifest %s for image %s as it has '
                         'multiple layers',
                         identified_manifest_digest, image_href)
                continue

            if disktype == 'bootc':
                LOG.info('Image %s does not have a suitable disk type set '
                         'on any of its manifests. Will use the first '
                         'manifest without a disk type, which is assumed '
                         'to be a bootc image', image_href)
                image_url = image_href
                image_checksum = identified_manifest_digest.split(':')[1]
                config = manifest.get('config', {})
                # Infer the size from the sum of the layers
                image_size = config.get('size', 0)
                for layer in layers:
                    image_size += layer.get('size', 0)
                # Bootc images don't have filename or specific media type
                chosen_original_filename = None
                media_type = None
                manifest_digest = (manifest.get('digest')
                                   or manifest.get('dockerContentDigest'))
            else:
                # NOTE(TheJulia): The resulting layer contents, has a
                # mandatory mediaType value, which may be something like
                # application/zstd or application/octet-stream and the
                # an optional org.opencontainers.image.title annotation
                # which would contain the filename the file was stored
                # with in alignment with OARS annotations. Furthermore,
                # there is an optional artifactType value with OCI
                # distribution spec 1.1 (mid-2024) which could have
                # been stored when the artifact was uploaded,
                # but is optional. In any event, this is only available
                # on the manifest contents, not further up unless we have
                # the newer referrers API available. As of late 2024,
                # quay.io did not offer the referrers API.
                chosen_layer = layers[0]
                blob_digest = chosen_layer.get('digest')
                image_checksum = blob_digest.split(':')[1]

                # Use the client helper to assemble a blob url, so we
                # have consistency with what we expect and what we parse.
                image_url = self._client.get_blob_url(image_href, blob_digest)
                image_size = chosen_layer.get('size')
                chosen_original_filename = chosen_layer.get(
                    'annotations', {}).get(
                        'org.opencontainers.image.title')
                manifest_digest = (manifest.get('digest')
                                   or manifest.get('dockerContentDigest'))
                media_type = chosen_layer.get('mediaType')
            break

        if image_url:
            # NOTE(TheJulia): Doing the final return dict generation as a
            # last step in order to leave the door open to handling other
            # types and structures for matches which don't use an annotation.

            # TODO(TheJulia): We likely ought to check artifacttype,
            # as well for any marker of the item being compressed.
            # Also, shorthanded for +string format catching which is
            # also a valid storage format.
            if media_type and media_type.endswith('zstd'):
                compression_type = 'zstd'
            elif media_type and media_type.endswith('gzip'):
                compression_type = 'gzip'
            else:
                compression_type = None
            cached_auth = self._client.get_cached_auth()
            # Generate new URL to reset the image_source to
            # so download calls can use the OCI interface
            # and code path moving forward.
            url = urlparse.urlparse(image_href)
            # Drop any trailing content indicating a tag
            image_path = url.path.split(':')[0]
            if manifest_digest:
                manifest = f'{url.scheme}://{url.netloc}{image_path}@{manifest_digest}'  # noqa
            else:
                manifest = None
            return {
                'image_url': image_url,
                'image_size': image_size,
                'image_filename': chosen_original_filename,
                'image_checksum': image_checksum,
                'image_container_manifest_digest': manifest_digest,
                'image_media_type': media_type,
                'image_compression_type': compression_type,
                'image_disk_format': disktype,
                'image_request_authorization_secret': cached_auth,
                'oci_image_manifest_url': manifest,
            }
        else:
            # NOTE(TheJulia): This is likely future proofing, suggesting a
            # future case where we're looking at the container, and we're not
            # finding disk images, but it does look like a legitimate
            # container. As such, here we're just returning an empty dict,
            # and we can sort out the rest of the details once we get there.
            return {}


class FileImageService(BaseImageService):
    """Provides retrieval of disk images available locally on the conductor."""

    def validate_href(self, image_href):
        """Validate local image reference.

        :param image_href: Image reference.
        :raises: exception.ImageRefValidationFailed if source image file
            doesn't exist, is in a blocked path, or is not in an allowed path.
        :returns: Path to image file if it exists and is allowed.
        """
        # TODO(TheJulia): Validate there are *THREE* slashes in the file path
        # URL, otherwise urlparse doesn't split it properly.
        image_path = urlparse.urlparse(image_href).path
        # Check if the path is in the blocklist
        rpath = os.path.abspath(image_path)
        for bad in BLOCKED_FILE_URL_PATHS:
            if rpath == bad or rpath.startswith(bad + os.sep):
                raise exception.ImageRefValidationFailed(
                    image_href=image_href,
                    reason=_("Security: The path %s is not permitted in file "
                             "URLs" % bad)
                )

        # Check if the path is in the allowlist
        for allowed in CONF.conductor.file_url_allowed_paths:
            if rpath == allowed or rpath.startswith(allowed + os.sep):
                break
        else:
            raise exception.ImageRefValidationFailed(
                image_href=image_href,
                reason=_(
                    "Security: Path %s is not allowed for image source "
                    "file URLs" % image_path)
            )

        # Check if the file exists
        if not os.path.isfile(image_path):
            raise exception.ImageRefValidationFailed(
                image_href=image_href,
                reason=_("Specified image file not found."))

        return image_path

    def download(self, image_href, image_file, checksum=None,
                 checksum_algo=None):
        """Downloads image to specified location.

        :param image_href: Image reference.
        :param image_file: File object to write data to.
        :param checksum: Expected checksum value for validation during
                         transfer. (Currently unused, for API compatibility.)
        :param checksum_algo: Algorithm for checksum (e.g., 'md5',
                              'sha256'). (Currently unused, for API
                              compatibility.)
        :raises: exception.ImageRefValidationFailed if source image file
            doesn't exist.
        :raises: exception.ImageDownloadFailed if exceptions were raised while
            writing to file or creating hard link.
        """
        source_image_path = self.validate_href(image_href)
        dest_image_path = image_file.name
        try:
            image_file.close()
            os.remove(dest_image_path)

            # NOTE(dtantsur): os.link is supposed to follow symlinks, but it
            # does not: https://github.com/python/cpython/issues/81793
            real_image_path = os.path.realpath(source_image_path)
            try:
                os.link(real_image_path, dest_image_path)
            except OSError as exc:
                orig = (f' (real path {real_image_path})'
                        if real_image_path != source_image_path
                        else '')

                LOG.debug('Could not create a link from %(src)s%(orig)s to '
                          '%(dest)s, will copy the content instead. '
                          'Error: %(exc)s.',
                          {'src': source_image_path, 'dest': dest_image_path,
                           'orig': orig, 'exc': exc})
            else:
                return

            # NOTE(dtantsur): starting with Python 3.8, copyfile() uses
            # efficient copying (i.e. sendfile) under the hood.
            shutil.copyfile(source_image_path, dest_image_path)
        except Exception as e:
            raise exception.ImageDownloadFailed(image_href=image_href,
                                                reason=str(e))

    def show(self, image_href):
        """Get dictionary of image properties.

        :param image_href: Image reference.
        :raises: exception.ImageRefValidationFailed if image file specified
            doesn't exist.
        :returns: dictionary of image properties. It has three of them: 'size',
            'updated_at' and 'properties'. 'updated_at' attribute is a naive
            UTC datetime object.
        """
        source_image_path = self.validate_href(image_href)
        return {
            'size': os.path.getsize(source_image_path),
            'updated_at': utils.unix_file_modification_datetime(
                source_image_path),
            'properties': {},
            # No point in caching local file images
            'no_cache': True,
        }


class NfsImageService(BaseImageService):
    """Provides retrieval of disk images using NFS."""

    def validate_href(self, image_href, secret=False):
        """Validate NFS image reference.

        :param image_href: Image reference.
        :param secret: Specify if image_href being validated should not be
            shown in exception message.
        :raises: exception.ImageRefValidationFailed if NFS URL is malformed.
        :returns: None
        """
        output_url = 'secreturl' if secret else image_href

        try:
            parsed = urlparse.urlparse(image_href)
        except Exception:
            raise exception.ImageRefValidationFailed(
                image_href=image_href,
                reason=_('Invalid NFS URL format'))

        if parsed.scheme.lower() != 'nfs':
            raise exception.ImageRefValidationFailed(
                image_href=image_href,
                reason=_('URL scheme must be "nfs"'))

        if not parsed.netloc:
            raise exception.ImageRefValidationFailed(
                image_href=image_href,
                reason=_('NFS URL must include host'))

        if not parsed.path:
            raise exception.ImageRefValidationFailed(
                image_href=image_href,
                reason=_('NFS URL must include path'))

        LOG.debug("Validated NFS URL: %s", output_url)

    def download(self, image_href, image_file):
        """Download an image from NFS.

        :param image_href: NFS URL of the image.
        :param image_file: File object to write the image to.
        :raises: exception.ImageRefValidationFailed if NFS URL is invalid.
        :raises: NotImplementedError as the conductor does not download NFS
            files. The conductor builds ISO images locally, copies them to the
            mounted NFS share, and the BMC accesses files directly via NFS.
        """
        self.validate_href(image_href)
        raise NotImplementedError(
            _("NFS files are accessed directly by the BMC, not downloaded by "
              "the conductor."))

    def show(self, image_href):
        """Get image metadata from NFS URL.

        :param image_href: NFS URL of the image.
        :raises: exception.ImageRefValidationFailed if NFS URL is invalid.
        :returns: Dictionary with image metadata.
        """
        self.validate_href(image_href)

        # For NFS URLs, return minimal metadata since we can't access
        # the file directly from the conductor
        return {
            'id': image_href,
            'name': image_href,
            'properties': {},
        }


class CifsImageService(BaseImageService):
    """Provides validation of CIFS/SMB image URLs."""

    def validate_href(self, image_href, secret=False):
        """Validate CIFS image reference.

        :param image_href: Image reference.
        :param secret: Specify if image_href being validated should not be
            shown in exception message.
        :raises: exception.ImageRefValidationFailed if CIFS URL is malformed.
        :returns: None
        """
        output_url = 'secreturl' if secret else image_href

        try:
            parsed = urlparse.urlparse(image_href)
        except Exception:
            raise exception.ImageRefValidationFailed(
                image_href=image_href,
                reason=_('Invalid CIFS URL format'))

        if parsed.scheme.lower() not in ('cifs', 'smb'):
            raise exception.ImageRefValidationFailed(
                image_href=image_href,
                reason=_('URL scheme must be "cifs" or "smb"'))

        if not parsed.netloc:
            raise exception.ImageRefValidationFailed(
                image_href=image_href,
                reason=_('CIFS URL must include host'))

        if not parsed.path:
            raise exception.ImageRefValidationFailed(
                image_href=image_href,
                reason=_('CIFS URL must include path'))

        LOG.debug("Validated CIFS URL: %s", output_url)

    def download(self, image_href, image_file):
        """Download an image from CIFS.

        :param image_href: CIFS URL of the image.
        :param image_file: File object to write the image to.
        :raises: exception.ImageRefValidationFailed if CIFS URL is invalid.
        :raises: NotImplementedError as the conductor does not download CIFS
            files. The conductor builds ISO images locally, copies them to the
            mounted CIFS share, and the BMC accesses files directly via CIFS.
        """
        self.validate_href(image_href)
        raise NotImplementedError(
            _("CIFS files are accessed directly by the BMC, not downloaded by "
              "the conductor."))

    def show(self, image_href):
        """Get image metadata from CIFS URL.

        :param image_href: CIFS URL of the image.
        :raises: exception.ImageRefValidationFailed if CIFS URL is invalid.
        :returns: Dictionary with image metadata.
        """
        self.validate_href(image_href)

        # For CIFS URLs, return minimal metadata since we can't access
        # the file directly from the conductor
        return {
            'id': image_href,
            'name': image_href,
            'properties': {},
        }


protocol_mapping = {
    'http': HttpImageService,
    'https': HttpImageService,
    'file': FileImageService,
    'glance': GlanceImageService,
    'oci': OciImageService,
    'nfs': NfsImageService,
    'cifs': CifsImageService,
    'smb': CifsImageService,
}


def get_image_service(image_href, client=None, context=None):
    """Get image service instance to download the image.

    :param image_href: String containing href to get image service for.
    :param client: Glance client to be used for download, used only if
        image_href is Glance href.
    :param context: request context, used only if image_href is Glance href.
    :raises: exception.ImageRefValidationFailed if no image service can
        handle specified href.
    :returns: Instance of an image service class that is able to download
        specified image.
    """
    scheme = urlparse.urlparse(image_href).scheme.lower()

    if not scheme:
        if uuidutils.is_uuid_like(str(image_href)):
            cls = GlanceImageService
        else:
            # TODO(TheJulia): Consider looking for a attributes
            # which suggest a container registry reference...
            # because surely people will try.
            raise exception.ImageRefValidationFailed(
                image_href=image_href,
                reason=_('Scheme-less image href is not a UUID.'))
    else:
        cls = protocol_mapping.get(scheme)
        if not cls:
            raise exception.ImageRefValidationFailed(
                image_href=image_href,
                reason=_('Image download protocol %s is not supported.'
                         ) % scheme)

    if cls == GlanceImageService:
        return cls(client, context)
    return cls()


def get_image_service_auth_override(node, permit_user_auth=True,
                                    permit_driver_info_fallback=True):
    """Collect image service authentication overrides

    This method is intended to collect authentication credentials
    together for submission to remote image services which may have
    authentication requirements which are not presently available,
    or where specific authentication details are required.

    This method also explicitly prefers pull secrets and contents over
    ``image_server_user`` and ``image_server_password`` parameters.

    :param task: A Node object instance.
    :param permit_user_auth: Option to allow the caller to indicate if
                             user provided authentication should be permitted.
                             For example, downloads of agent ramdisks should
                             never be performed with user credentials, and
                             only the caller of this method knows if that
                             is the case.
    :param permit_driver_info_fallback: Option to allow the caller to
                             indicate if falling back to driver_info
                             credentials is permitted. The caller knows
                             if the image source may be user controlled,
                             in which case the
                             ``[oci]permit_driver_info_credential_usage``
                             option should be consulted.
    :returns: A dictionary with username and password keys containing
              credential to utilize or None if no value found.
    """
    # NOTE(TheJulia): This is largely necessary as in a pure OpenStack
    # operating context, we assume the caller is just a glance image UUID
    # and that Glance holds the secret. Ironic would then utilize it's static
    # authentication to interact with Glance.
    # TODO(TheJulia): It was not lost on me that the overall *general* idea
    # here could similarly be leveraged to *enable* private user image access.
    # While that wouldn't necessarily be right here in the code, it would
    # likely need to be able to be picked up for user based authentication.

    def __extract_secret(info):
        if "image_pull_secret" not in info:
            # No secret here, nothing to return.
            return None
        secret = info.get("image_pull_secret")
        if not secret:
            # There is no value present here, we can
            # return None to indicate nothing is present.
            return None

        if ":" not in secret:
            # Shortcut to just return the secret if it doesn't
            # look like delimited values.
            return {"username": "",
                    "password": secret}

        split_secret = secret.split(":", 1)
        if len(split_secret) == 2:
            # In this case, it appears that we have been handed creds
            # in the form of "user:pass", which is a valid style.
            return {"username": split_secret[0],
                    "password": split_secret[1]}

        if secret:
            # Fallback to any value in the field and return that as
            # the secret.
            return {"username": "",
                    "password": secret}
        # Otherwise, return none.
        return None

    possible_secret = None
    if permit_user_auth and "image_pull_secret" in node.instance_info:
        # If the user is permitted to provide authentication details,
        # attempt to extract it from the instance_info. The caller knows
        # if the user authentication is permitted or not, which is a pattern
        # we *really* should have taken with other image services previously.
        possible_secret = __extract_secret(node.instance_info)
        if possible_secret:
            LOG.debug(
                "Obtained OCI credential from node %s instance_info field.",
                node.uuid
            )
    if (not possible_secret and permit_driver_info_fallback
            and "image_pull_secret" in node.driver_info):
        # Otherwise it might be present as part of the driver_info.
        possible_secret = __extract_secret(node.driver_info)
        if possible_secret:
            LOG.debug(
                "Obtained OCI credential from node %s driver_info field.",
                node.uuid
            )
    # TODO(TheJulia): Allow users to supply per-node HTTP basic
    # auth credentials via instance_info, removing the need
    # for global credentials. See bug 2162816.
    if (not possible_secret
            and CONF.deploy.image_server_user
            and CONF.deploy.image_server_password
            and is_host_auth_permitted(
                node.instance_info.get('image_source', ''))):
        # Fallback to image_server_user and image_server_password
        # if configured on the deploy interface and the image
        # source host is permitted to receive credentials.
        possible_secret = {
            'username': CONF.deploy.image_server_user,
            'password': CONF.deploy.image_server_password,
        }
        if possible_secret:
            LOG.debug(
                "Obtained OCI credential for node %s from service "
                "configuration.",
                node.uuid
            )

    if possible_secret:
        return possible_secret
    else:
        LOG.debug(
            "No OCI credential information was identified for node %s.",
            node.uuid
        )
        return None


def is_container_registry_url(image_href):
    """Determine if the supplied reference string is an OCI registry URL.

    :param image_href: A string containing a url, sourced from the
                       original user request.
    :returns: True if the URL appears to be an OCI image registry
              URL. Otherwise, False.
    """
    if not isinstance(image_href, str):
        return False
    # Possible future idea: engage urlparse, and look at just the path
    # field, since shorthand style gets parsed out without a network
    # location, and parses the entire string as a path so we can detect
    # the shorthand url style without a protocol definition.
    return image_href.startswith('oci://')
