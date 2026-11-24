#    Copyright (C) 2025 Red Hat, Inc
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

import base64
import hashlib
import io
import json
import ssl
from unittest import mock
from urllib import parse

from oslo_config import cfg
import requests

from ironic.common import exception
from ironic.common import image_service
from ironic.common import oci_registry
from ironic.tests import base

CONF = cfg.CONF


ACCEPT_INDEX_OR_MANIFEST = (
    'application/vnd.oci.image.index.v1+json, '
    'application/vnd.oci.image.manifest.v1+json'
)


class OciClientTestCase(base.TestCase):

    def setUp(self):
        super().setUp()
        self.client = oci_registry.OciClient(verify=False)

    @mock.patch.object(oci_registry, 'MakeSession',
                       autospec=True)
    def test_client_init_make_session(self, mock_session):
        oci_registry.OciClient(verify=True)
        mock_session.assert_called_once_with(verify=True)
        mock_session.return_value.create.assert_called_once()

    def test__image_to_url(self):
        url = self.client._image_to_url('oci://host/path')
        self.assertEqual('host', url.netloc)
        self.assertEqual('/path', url.path)
        self.assertEqual('oci', url.scheme)

    def test__image_to_url_adds_oci(self):
        url = self.client._image_to_url('host/path')
        self.assertEqual('oci', url.scheme)
        self.assertEqual('host', url.netloc)
        self.assertEqual('/path', url.path)

    def test_image_tag_from_url(self):
        url = self.client._image_to_url('oci://host/path')
        img, tag = self.client._image_tag_from_url(url)
        self.assertEqual('/path', img)
        self.assertEqual('latest', tag)

    def test_image_tag_from_url_with_tag(self):
        url = self.client._image_to_url('oci://host/path:5.3')
        img, tag = self.client._image_tag_from_url(url)
        self.assertEqual('/path', img)
        self.assertEqual('5.3', tag)

    def test_image_tag_from_url_with_digest(self):
        url = self.client._image_to_url('oci://host/path@sha256:f00')
        img, tag = self.client._image_tag_from_url(url)
        self.assertEqual('/path', img)
        self.assertEqual('sha256:f00', tag)

    def test_get_blob_url(self):
        digest = ('sha256:' + 'a' * 64)
        image = 'oci://host/project/container'
        res = self.client.get_blob_url(image, digest)
        self.assertEqual(
            'https://host/v2/project/container/blobs/' + digest,
            res)


@mock.patch.object(requests.sessions.Session, 'get', autospec=True)
class OciClientRequestTestCase(base.TestCase):

    def setUp(self):
        super().setUp()
        self.client = oci_registry.OciClient(verify=True)

    def test_get_manifest_checksum_verifies(self, get_mock):
        fake_csum = 'f' * 64
        get_mock.return_value.status_code = 200
        get_mock.return_value.text = '{}'
        self.assertRaises(
            exception.ImageChecksumError,
            self.client.get_manifest,
            'oci://localhost/local@sha256:' + fake_csum)
        get_mock.return_value.assert_has_calls([
            mock.call.raise_for_status(),
            mock.call.encoding.__bool__()])
        get_mock.assert_called_once_with(
            mock.ANY,
            ('https://localhost/v2/local/manifests/sha256:ffffffffff'
             'ffffffffffffffffffffffffffffffffffffffffffffffffffffff'),
            headers={'Accept': 'application/vnd.oci.image.manifest.v1+json'},
            timeout=60)

    def test_get_manifest(self, get_mock):
        csum = ('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c0'
                '60f61caaff8a')
        get_mock.return_value.status_code = 200
        get_mock.return_value.text = '{}'
        get_mock.return_value.headers = {}
        res = self.client.get_manifest(
            'oci://localhost/local@sha256:' + csum)
        self.assertEqual({}, res)
        get_mock.return_value.assert_has_calls([
            mock.call.raise_for_status(),
            mock.call.encoding.__bool__()])
        get_mock.assert_called_once_with(
            mock.ANY,
            'https://localhost/v2/local/manifests/sha256:' + csum,
            headers={'Accept': 'application/vnd.oci.image.manifest.v1+json'},
            timeout=60)

    def test_get_manifest_with_content_digest(self, get_mock):
        csum = ('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c0'
                '60f61caaff8a')
        get_mock.return_value.status_code = 200
        get_mock.return_value.text = '{}'
        get_mock.return_value.headers = {'docker-content-digest': 'abcd'}
        res = self.client.get_manifest(
            'oci://localhost/local@sha256:' + csum)
        self.assertEqual({'dockerContentDigest': 'abcd'}, res)
        get_mock.return_value.assert_has_calls([
            mock.call.raise_for_status(),
            mock.call.encoding.__bool__()])
        get_mock.assert_called_once_with(
            mock.ANY,
            'https://localhost/v2/local/manifests/sha256:' + csum,
            headers={'Accept': 'application/vnd.oci.image.manifest.v1+json'},
            timeout=60)

    def test_get_manifest_auth_required(self, get_mock):
        fake_csum = 'f' * 64
        response = mock.Mock()
        response.status_code = 401
        exc = requests.exceptions.HTTPError(
            response=response)
        get_mock.side_effect = exc
        self.assertRaises(
            exception.ImageServiceAuthenticationRequired,
            self.client.get_manifest,
            'oci://localhost/local@sha256:' + fake_csum)
        call_mock = mock.call(
            mock.ANY,
            ('https://localhost/v2/local/manifests/sha256:ffffffffff'
             'ffffffffffffffffffffffffffffffffffffffffffffffffffffff'),
            headers={'Accept': 'application/vnd.oci.image.manifest.v1+json'},
            timeout=60)
        # Gets retried.
        get_mock.assert_has_calls([call_mock, call_mock])

    def test_get_manifest_image_access_denied(self, get_mock):
        fake_csum = 'f' * 64
        response = mock.Mock()
        response.status_code = 403
        exc = requests.exceptions.HTTPError(
            response=response)
        get_mock.side_effect = exc
        self.assertRaises(
            exception.ImageNotFound,
            self.client.get_manifest,
            'oci://localhost/local@sha256:' + fake_csum)
        call_mock = mock.call(
            mock.ANY,
            ('https://localhost/v2/local/manifests/sha256:ffffffffff'
             'ffffffffffffffffffffffffffffffffffffffffffffffffffffff'),
            headers={'Accept': 'application/vnd.oci.image.manifest.v1+json'},
            timeout=60)
        get_mock.assert_has_calls([call_mock])

    def test_get_manifest_image_not_found(self, get_mock):
        fake_csum = 'f' * 64
        response = mock.Mock()
        response.status_code = 404
        exc = requests.exceptions.HTTPError(
            response=response)
        get_mock.side_effect = exc
        self.assertRaises(
            exception.ImageNotFound,
            self.client.get_manifest,
            'oci://localhost/local@sha256:' + fake_csum)
        call_mock = mock.call(
            mock.ANY,
            ('https://localhost/v2/local/manifests/sha256:ffffffffff'
             'ffffffffffffffffffffffffffffffffffffffffffffffffffffff'),
            headers={'Accept': 'application/vnd.oci.image.manifest.v1+json'},
            timeout=60)
        get_mock.assert_has_calls([call_mock])

    def test_get_manifest_image_temporary_failure(self, get_mock):
        fake_csum = 'f' * 64
        response = mock.Mock()
        response.status_code = 500
        exc = requests.exceptions.HTTPError(
            response=response)
        get_mock.side_effect = exc
        self.assertRaises(
            exception.TemporaryFailure,
            self.client.get_manifest,
            'oci://localhost/local@sha256:' + fake_csum)
        call_mock = mock.call(
            mock.ANY,
            ('https://localhost/v2/local/manifests/sha256:ffffffffff'
             'ffffffffffffffffffffffffffffffffffffffffffffffffffffff'),
            headers={'Accept': 'application/vnd.oci.image.manifest.v1+json'},
            timeout=60)
        get_mock.assert_has_calls([call_mock])

    @mock.patch.object(oci_registry.OciClient, '_resolve_tag',
                       autospec=True)
    def test_get_artifact_index_with_tag(self, resolve_tag_mock, get_mock):
        resolve_tag_mock.return_value = {
            'image': '/local',
            'tag': 'tag'
        }
        get_mock.return_value.status_code = 200
        get_mock.return_value.text = '{}'
        get_mock.return_value.headers = {}
        res = self.client.get_artifact_index(
            'oci://localhost/local:tag')
        self.assertEqual({}, res)
        resolve_tag_mock.assert_called_once_with(
            mock.ANY,
            parse.urlparse('oci://localhost/local:tag'))
        get_mock.return_value.assert_has_calls([
            mock.call.raise_for_status(),
            mock.call.encoding.__bool__()])
        get_mock.assert_called_once_with(
            mock.ANY,
            'https://localhost/v2/local/manifests/tag',
            headers={'Accept': ACCEPT_INDEX_OR_MANIFEST},
            timeout=60)

    @mock.patch.object(oci_registry.OciClient, '_resolve_tag',
                       autospec=True)
    def test_get_artifact_index_not_found(self, resolve_tag_mock, get_mock):
        resolve_tag_mock.return_value = {
            'image': '/local',
            'tag': 'tag'
        }
        response = mock.Mock()
        response.status_code = 404
        exc = requests.exceptions.HTTPError(
            response=response)
        get_mock.side_effect = exc
        self.assertRaises(
            exception.ImageNotFound,
            self.client.get_artifact_index,
            'oci://localhost/local:tag')
        resolve_tag_mock.assert_called_once_with(
            mock.ANY,
            parse.urlparse('oci://localhost/local:tag'))
        call_mock = mock.call(
            mock.ANY,
            'https://localhost/v2/local/manifests/tag',
            headers={'Accept': ACCEPT_INDEX_OR_MANIFEST},
            timeout=60)
        get_mock.assert_has_calls([call_mock])

    @mock.patch.object(oci_registry.OciClient, '_resolve_tag',
                       autospec=True)
    def test_get_artifact_index_not_authorized(self, resolve_tag_mock,
                                               get_mock):
        resolve_tag_mock.return_value = {
            'image': '/local',
            'tag': 'tag'
        }
        response = mock.Mock()
        response.status_code = 401
        exc = requests.exceptions.HTTPError(
            response=response)
        get_mock.side_effect = exc
        self.assertRaises(
            exception.ImageServiceAuthenticationRequired,
            self.client.get_artifact_index,
            'oci://localhost/local:tag')
        resolve_tag_mock.assert_called_once_with(
            mock.ANY,
            parse.urlparse('oci://localhost/local:tag'))
        call_mock = mock.call(
            mock.ANY,
            'https://localhost/v2/local/manifests/tag',
            headers={'Accept': ACCEPT_INDEX_OR_MANIFEST},
            timeout=60)
        # Automatic retry to authenticate
        get_mock.assert_has_calls([call_mock, call_mock])

    @mock.patch.object(oci_registry.OciClient, '_resolve_tag',
                       autospec=True)
    def test_get_artifact_index_temporaryfailure(self, resolve_tag_mock,
                                                 get_mock):
        resolve_tag_mock.return_value = {
            'image': '/local',
            'tag': 'tag'
        }
        response = mock.Mock()
        response.status_code = 500
        exc = requests.exceptions.HTTPError(
            response=response)
        get_mock.side_effect = exc
        self.assertRaises(
            exception.TemporaryFailure,
            self.client.get_artifact_index,
            'oci://localhost/local:tag')
        resolve_tag_mock.assert_called_once_with(
            mock.ANY,
            parse.urlparse('oci://localhost/local:tag'))
        call_mock = mock.call(
            mock.ANY,
            'https://localhost/v2/local/manifests/tag',
            headers={'Accept': ACCEPT_INDEX_OR_MANIFEST},
            timeout=60)
        get_mock.assert_has_calls([call_mock])

    @mock.patch.object(oci_registry.OciClient, '_resolve_tag',
                       autospec=True)
    def test_get_artifact_index_access_denied(self, resolve_tag_mock,
                                              get_mock):
        resolve_tag_mock.return_value = {
            'image': '/local',
            'tag': 'tag'
        }
        response = mock.Mock()
        response.status_code = 403
        exc = requests.exceptions.HTTPError(
            response=response)
        get_mock.side_effect = exc
        self.assertRaises(
            exception.ImageNotFound,
            self.client.get_artifact_index,
            'oci://localhost/local:tag')
        resolve_tag_mock.assert_called_once_with(
            mock.ANY,
            parse.urlparse('oci://localhost/local:tag'))
        call_mock = mock.call(
            mock.ANY,
            'https://localhost/v2/local/manifests/tag',
            headers={'Accept': ACCEPT_INDEX_OR_MANIFEST},
            timeout=60)
        get_mock.assert_has_calls([call_mock])

    def test__resolve_tag(self, get_mock):
        response = mock.Mock()
        response.json.return_value = {'tags': ['latest', 'foo', 'bar']}
        response.status_code = 200
        response.links = {}
        get_mock.return_value = response
        res = self.client._resolve_tag(
            parse.urlparse('oci://localhost/local'))
        self.assertDictEqual({'image': '/local', 'tag': 'latest'}, res)
        call_mock = mock.call(
            mock.ANY,
            'https://localhost/v2/local/tags/list',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)
        get_mock.assert_has_calls([call_mock])

    def test__resolve_tag_if_not_found(self, get_mock):
        response = mock.Mock()
        response.json.return_value = {'tags': ['foo', 'bar']}
        response.status_code = 200
        response.links = {}
        get_mock.return_value = response
        self.assertRaises(
            exception.OciImageTagNotFound,
            self.client._resolve_tag,
            parse.urlparse('oci://localhost/local'))
        call_mock = mock.call(
            mock.ANY,
            'https://localhost/v2/local/tags/list',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)
        get_mock.assert_has_calls([call_mock])

    def test__resolve_tag_if_no_tags(self, get_mock):
        response = mock.Mock()
        response.json.return_value = {'tags': []}
        response.status_code = 200
        response.links = {}
        get_mock.return_value = response
        self.assertRaises(
            exception.InvalidImageRef,
            self.client._resolve_tag,
            parse.urlparse('oci://localhost/local'))
        call_mock = mock.call(
            mock.ANY,
            'https://localhost/v2/local/tags/list',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)
        get_mock.assert_has_calls([call_mock])

    def test__resolve_tag_follows_links(self, get_mock):
        response = mock.Mock()
        response.json.return_value = {'tags': ['foo', 'bar']}
        response.status_code = 200
        response.links = {'next': {'url': 'list2'}}
        response2 = mock.Mock()
        response2.json.return_value = {'tags': ['zoo']}
        response2.status_code = 200
        response2.links = {}
        get_mock.side_effect = iter([response, response2])
        res = self.client._resolve_tag(
            parse.urlparse('oci://localhost/local:zoo'))
        self.assertDictEqual({'image': '/local', 'tag': 'zoo'}, res)
        call_mock = mock.call(
            mock.ANY,
            'https://localhost/v2/local/tags/list',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)
        call_mock_2 = mock.call(
            mock.ANY,
            'https://localhost/v2/local/tags/list2',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)
        get_mock.assert_has_calls([call_mock, call_mock_2])

    def test__resolve_tag_follows_absolute_link(self, get_mock):
        # An absolute link which stays on the registry being queried
        # is legitimate and must be followed.
        response = mock.Mock()
        response.json.return_value = {'tags': ['foo', 'bar']}
        response.status_code = 200
        response.links = {
            'next': {'url': 'https://localhost/v2/local/tags/list2'}}
        response2 = mock.Mock()
        response2.json.return_value = {'tags': ['zoo']}
        response2.status_code = 200
        response2.links = {}
        get_mock.side_effect = iter([response, response2])
        res = self.client._resolve_tag(
            parse.urlparse('oci://localhost/local:zoo'))
        self.assertDictEqual({'image': '/local', 'tag': 'zoo'}, res)
        call_mock = mock.call(
            mock.ANY,
            'https://localhost/v2/local/tags/list',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)
        call_mock_2 = mock.call(
            mock.ANY,
            'https://localhost/v2/local/tags/list2',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)
        get_mock.assert_has_calls([call_mock, call_mock_2])

    def test__resolve_tag_follows_next_link_to_trusted_cdn(self, get_mock):
        # A pagination link to a configured trusted CDN host is
        # followed, and the session credential accompanies it.
        CONF.set_override('secure_cdn_registries', ['cdn.example.com'],
                          group='oci')
        self.client.session.headers['Authorization'] = 'Bearer zoo'
        response = mock.Mock()
        response.json.return_value = {'tags': ['foo', 'bar']}
        response.status_code = 200
        response.links = {
            'next': {'url': 'https://cdn.example.com/v2/local/tags/list2'}}
        response2 = mock.Mock()
        response2.json.return_value = {'tags': ['zoo']}
        response2.status_code = 200
        response2.links = {}
        get_mock.side_effect = iter([response, response2])
        res = self.client._resolve_tag(
            parse.urlparse('oci://localhost/local:zoo'))
        self.assertDictEqual({'image': '/local', 'tag': 'zoo'}, res)
        call_mock = mock.call(
            mock.ANY,
            'https://localhost/v2/local/tags/list',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)
        call_mock_2 = mock.call(
            mock.ANY,
            'https://cdn.example.com/v2/local/tags/list2',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)
        get_mock.assert_has_calls([call_mock, call_mock_2])
        self.assertEqual('Bearer zoo',
                         self.client.session.headers.get('Authorization'))

    def test__resolve_tag_rejects_next_link_to_foreign_host(self, get_mock):
        response = mock.Mock()
        response.json.return_value = {'tags': ['foo', 'bar']}
        response.status_code = 200
        response.links = {
            'next': {'url': 'https://evil.example.com/v2/local/tags/list2'}}
        get_mock.return_value = response
        self.assertRaises(
            exception.InvalidImageRef,
            self.client._resolve_tag,
            parse.urlparse('oci://localhost/local:zoo'))
        # Only the original tag list request was made; the foreign
        # host must never be contacted, with or without credentials.
        get_mock.assert_called_once()

    def test__resolve_tag_rejects_protocol_relative_next_link(
            self, get_mock):
        response = mock.Mock()
        response.json.return_value = {'tags': ['foo', 'bar']}
        response.status_code = 200
        response.links = {
            'next': {'url': '//evil.example.com/v2/local/tags/list2'}}
        get_mock.return_value = response
        self.assertRaises(
            exception.InvalidImageRef,
            self.client._resolve_tag,
            parse.urlparse('oci://localhost/local:zoo'))
        get_mock.assert_called_once()

    def test__resolve_tag_rejects_next_link_scheme_change(self, get_mock):
        # The trust check compares origins: a link which stays on the
        # registry host but changes the scheme is a different origin
        # and must not be followed. This pins the equality check so
        # the behavior cannot silently weaken to hostname matching.
        response = mock.Mock()
        response.json.return_value = {'tags': ['foo', 'bar']}
        response.status_code = 200
        response.links = {
            'next': {'url': 'http://localhost/v2/local/tags/list2'}}
        get_mock.return_value = response
        self.assertRaises(
            exception.InvalidImageRef,
            self.client._resolve_tag,
            parse.urlparse('oci://localhost/local:zoo'))
        get_mock.assert_called_once()

    def test__resolve_tag_rejects_next_link_port_change(self, get_mock):
        # A link which stays on the registry host but uses a different
        # port is likewise a different origin.
        response = mock.Mock()
        response.json.return_value = {'tags': ['foo', 'bar']}
        response.status_code = 200
        response.links = {
            'next': {'url': 'https://localhost:8443/v2/local/tags/list2'}}
        get_mock.return_value = response
        self.assertRaises(
            exception.InvalidImageRef,
            self.client._resolve_tag,
            parse.urlparse('oci://localhost/local:zoo'))
        get_mock.assert_called_once()

    def test__resolve_tag_auth_needed(self, get_mock):
        response = mock.Mock()
        response.json.return_value = {}
        response.status_code = 401
        response.text = 'Authorization Required'
        response.links = {}
        exc = requests.exceptions.HTTPError(
            response=response)
        get_mock.side_effect = exc
        self.assertRaises(
            exception.ImageServiceAuthenticationRequired,
            self.client._resolve_tag,
            parse.urlparse('oci://localhost/local'))
        call_mock = mock.call(
            mock.ANY,
            'https://localhost/v2/local/tags/list',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)
        get_mock.assert_has_calls([call_mock])

    def test__resolve_tag_temp_failure(self, get_mock):
        response = mock.Mock()
        response.json.return_value = {}
        response.status_code = 500
        response.text = 'Server on vacation'
        response.links = {}
        exc = requests.exceptions.HTTPError(
            response=response)
        get_mock.side_effect = exc
        self.assertRaises(
            exception.TemporaryFailure,
            self.client._resolve_tag,
            parse.urlparse('oci://localhost/local'))
        call_mock = mock.call(
            mock.ANY,
            'https://localhost/v2/local/tags/list',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)
        get_mock.assert_has_calls([call_mock])

    def test__resolve_tag_ssl_error_with_http_fallback_enabled(
            self, get_mock):
        """Test tag resolution falls back to HTTP on SSLError when enabled."""
        CONF.set_override('permit_fallback_to_http_transport', True,
                          group='oci')
        ssl_error = requests.exceptions.SSLError('SSL handshake failed')
        response_http = mock.Mock()
        response_http.json.return_value = {'tags': ['latest', 'foo']}
        response_http.status_code = 200
        response_http.links = {}
        get_mock.side_effect = iter([ssl_error, response_http])

        res = self.client._resolve_tag(
            parse.urlparse('oci://localhost/local'))

        self.assertDictEqual({'image': '/local', 'tag': 'latest'}, res)
        self.assertEqual(2, get_mock.call_count)
        # First call should be HTTPS
        get_mock.assert_any_call(
            mock.ANY,
            'https://localhost/v2/local/tags/list',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)
        # Second call should be HTTP
        get_mock.assert_any_call(
            mock.ANY,
            'http://localhost/v2/local/tags/list',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)

    def test__resolve_tag_ssl_error_with_http_fallback_disabled(
            self, get_mock):
        """Test SSLError is raised when tag resolution fallback disabled."""
        CONF.set_override('permit_fallback_to_http_transport', False,
                          group='oci')
        ssl_error = requests.exceptions.SSLError('SSL handshake failed')
        get_mock.side_effect = ssl_error

        self.assertRaises(
            requests.exceptions.SSLError,
            self.client._resolve_tag,
            parse.urlparse('oci://localhost/local'))

        # Only one HTTPS call should be made
        self.assertEqual(1, get_mock.call_count)
        get_mock.assert_called_once_with(
            mock.ANY,
            'https://localhost/v2/local/tags/list',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)

    def test__resolve_tag_follows_links_with_ssl_error_fallback(
            self, get_mock):
        """Test paginated tag list falls back to HTTP on SSLError."""
        CONF.set_override('permit_fallback_to_http_transport', True,
                          group='oci')
        # First request succeeds with HTTPS
        response1 = mock.Mock()
        response1.json.return_value = {'tags': ['foo', 'bar']}
        response1.status_code = 200
        response1.links = {'next': {'url': 'list2'}}

        # Second (paginated) request fails with SSL, then succeeds with HTTP
        ssl_error = requests.exceptions.SSLError('SSL handshake failed')
        response2 = mock.Mock()
        response2.json.return_value = {'tags': ['zoo']}
        response2.status_code = 200
        response2.links = {}

        get_mock.side_effect = iter([response1, ssl_error, response2])

        res = self.client._resolve_tag(
            parse.urlparse('oci://localhost/local:zoo'))

        self.assertDictEqual({'image': '/local', 'tag': 'zoo'}, res)
        self.assertEqual(3, get_mock.call_count)
        # First call for initial tag list
        get_mock.assert_any_call(
            mock.ANY,
            'https://localhost/v2/local/tags/list',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)
        # Second call for paginated list (HTTPS fails)
        get_mock.assert_any_call(
            mock.ANY,
            'https://localhost/v2/local/tags/list2',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)
        # Third call for paginated list (HTTP succeeds)
        get_mock.assert_any_call(
            mock.ANY,
            'http://localhost/v2/local/tags/list2',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)

    def test__resolve_tag_after_previous_http_fallback(self, get_mock):
        """Test tag resolution uses HTTP after override scheme is set."""
        # Simulate previous fallback
        self.client._override_protocol_scheme = 'http'
        response = mock.Mock()
        response.json.return_value = {'tags': ['latest', 'foo']}
        response.status_code = 200
        response.links = {}
        get_mock.return_value = response

        res = self.client._resolve_tag(
            parse.urlparse('oci://localhost/local'))

        self.assertDictEqual({'image': '/local', 'tag': 'latest'}, res)
        # Should use HTTP directly
        get_mock.assert_called_once_with(
            mock.ANY,
            'http://localhost/v2/local/tags/list',
            headers={'Accept': 'application/vnd.oci.image.index.v1+json'},
            timeout=60)

    def test_authenticate_noop(self, get_mock):
        """Test authentication when the remote endpoint doesn't require it."""
        response = mock.Mock()
        response.status_code = 200
        get_mock.return_value = response
        self.client.authenticate(
            'oci://localhost/foo/bar:meow',
            username='foo',
            password='bar')
        get_mock.assert_has_calls([
            mock.call(mock.ANY, 'https://localhost/v2/', timeout=60)])

    def test_authenticate_401_no_header(self, get_mock):
        """Test authentication when the remote endpoint doesn't require it."""
        response = mock.Mock()
        response.status_code = 401
        response.headers = {}
        get_mock.return_value = response
        self.assertRaisesRegex(
            AttributeError,
            'Unknown authentication method',
            self.client.authenticate,
            'oci://localhost/foo/bar:meow',
            username='foo',
            password='bar')
        get_mock.assert_has_calls([
            mock.call(mock.ANY, 'https://localhost/v2/', timeout=60)])

    def test_authenticate_401_bad_header(self, get_mock):
        """Test authentication when the remote endpoint doesn't require it."""
        response = mock.Mock()
        response.status_code = 401
        response.headers = {'www-authenticate': 'magic'}
        get_mock.return_value = response
        self.assertRaisesRegex(
            AttributeError,
            'Unknown www-authenticate value',
            self.client.authenticate,
            'oci://localhost/foo/bar:meow',
            username='foo',
            password='bar')
        get_mock.assert_has_calls([
            mock.call(mock.ANY, 'https://localhost/v2/', timeout=60)])

    def test_authenticate_401_bearer_auth(self, get_mock):
        self.assertIsNone(self.client._cached_auth)
        self.assertIsNone(self.client.session.headers.get('Authorization'))
        response = mock.Mock()
        response.status_code = 401
        response.json.return_value = {'token': 'me0w'}
        response.headers = {
            'www-authenticate': 'bearer realm="https://localhost/auth"'}
        response2 = mock.Mock()
        response2.status_code = 200
        response2.json.return_value = {'token': 'me0w'}
        get_mock.side_effect = iter([response, response2])
        self.client.authenticate(
            'oci://localhost/foo/bar:meow',
            username='',
            password='bar')
        get_mock.assert_has_calls([
            mock.call(mock.ANY, 'https://localhost/v2/', timeout=60),
            mock.call(mock.ANY, 'https://localhost/auth',
                      params={'scope': 'repository:foo/bar:pull'},
                      auth=mock.ANY, timeout=60)])
        self.assertIsNotNone(self.client._cached_auth)
        self.assertEqual('bearer me0w',
                         self.client.session.headers['Authorization'])

    def test_authenticate_401_bearer_no_realm(self, get_mock):
        """A bearer challenge with no realm fails with a clear error."""
        response = mock.Mock()
        response.status_code = 401
        response.headers = {'www-authenticate': 'bearer service="foo"'}
        get_mock.return_value = response
        self.assertRaisesRegex(
            AttributeError,
            'without a realm',
            self.client.authenticate,
            'oci://localhost/foo/bar:meow',
            username='foo',
            password='bar')
        get_mock.assert_has_calls([
            mock.call(mock.ANY, 'https://localhost/v2/', timeout=60)])

    def test_authenticate_401_bearer_realm_not_absolute_url(self, get_mock):
        """A realm conveyed without a scheme fails with a clear error."""
        response = mock.Mock()
        response.status_code = 401
        response.headers = {
            'www-authenticate': 'bearer realm="localhost/auth"'}
        get_mock.return_value = response
        self.assertRaisesRegex(
            AttributeError,
            'not an absolute URL',
            self.client.authenticate,
            'oci://localhost/foo/bar:meow',
            username='foo',
            password='bar')
        get_mock.assert_has_calls([
            mock.call(mock.ANY, 'https://localhost/v2/', timeout=60)])

    def test_authenticate_401_basic_auth_no_username(self, get_mock):
        self.assertIsNone(self.client._cached_auth)
        self.assertIsNone(self.client.session.headers.get('Authorization'))
        response = mock.Mock()
        response.status_code = 401
        response.headers = {'www-authenticate': 'basic service="foo"'}
        get_mock.return_value = response
        self.assertRaises(
            exception.ImageServiceAuthenticationRequired,
            self.client.authenticate,
            'oci://localhost/foo/bar:meow',
            username='',
            password='bar')
        get_mock.assert_has_calls([
            mock.call(mock.ANY, 'https://localhost/v2/', timeout=60)])

    def test_authenticate_401_basic_auth(self, get_mock):
        self.assertIsNone(self.client._cached_auth)
        self.assertIsNone(self.client.session.headers.get('Authorization'))
        response = mock.Mock()
        response.status_code = 401
        response.headers = {'www-authenticate': 'basic service="foo"'}
        response2 = mock.Mock()
        response2.status_code = 200
        get_mock.side_effect = iter([response, response2])
        self.client.authenticate(
            'oci://localhost/foo/bar:meow',
            username='user',
            password='bar')
        get_mock.assert_has_calls([
            mock.call(mock.ANY, 'https://localhost/v2/', timeout=60),
            mock.call(mock.ANY, 'https://localhost/v2/',
                      params={},
                      auth=mock.ANY, timeout=60)])
        self.assertIsNotNone(self.client._cached_auth)
        self.assertEqual('basic dXNlcjpiYXI=',
                         self.client.session.headers['Authorization'])

    @mock.patch.object(oci_registry.RegistrySessionHelper,
                       'get_token_from_config',
                       autospec=True)
    def test_authenticate_401_fallback_to_service_config(self, token_mock,
                                                         get_mock):
        self.assertIsNone(self.client._cached_auth)
        self.assertIsNone(self.client.session.headers.get('Authorization'))
        token_mock.return_value = 'localtoken'
        response = mock.Mock()
        response.status_code = 401
        response.headers = {
            'www-authenticate': 'bearer realm="https://localhost/bar"'}
        response2 = mock.Mock()
        response2.status_code = 200
        response2.json.return_value = {'token': 'me0w'}
        get_mock.side_effect = iter([response, response2])
        self.client.authenticate(
            'oci://localhost/foo/bar:meow',
            username=None,
            password=None)
        get_mock.assert_has_calls([
            mock.call(mock.ANY, 'https://localhost/v2/', timeout=60),
            mock.call(mock.ANY, 'https://localhost/bar',
                      params={'scope': 'repository:foo/bar:pull'},
                      auth=mock.ANY, timeout=60)])
        self.assertIsNotNone(self.client._cached_auth)
        self.assertEqual('bearer me0w',
                         self.client.session.headers['Authorization'])
        token_mock.assert_called_once_with('localhost')

    @mock.patch.object(oci_registry.RegistrySessionHelper,
                       'get_token_from_config',
                       autospec=True)
    def test_authenticate_401_bearer_realm_host_mismatch(self, token_mock,
                                                         get_mock):
        """A realm pointing away from the image host fails authentication."""
        self.assertIsNone(self.client._cached_auth)
        self.assertIsNone(self.client.session.headers.get('Authorization'))
        response = mock.Mock()
        response.status_code = 401
        response.headers = {
            'www-authenticate': 'bearer realm="https://meow.bar/token"'}
        get_mock.return_value = response
        exc = self.assertRaises(
            exception.ImageAuthenticationRealmHostMismatch,
            self.client.authenticate,
            'oci://foo.bar/foo/bar:meow',
            username=None,
            password=None)
        self.assertIn('meow.bar', str(exc))
        self.assertIn('foo.bar', str(exc))
        # Only the initial unauthenticated request was made; no
        # credential material was conveyed to the realm host.
        get_mock.assert_called_once_with(
            mock.ANY, 'https://foo.bar/v2/', timeout=60)
        token_mock.assert_not_called()
        self.assertIsNone(self.client._cached_auth)
        self.assertIsNone(self.client.session.headers.get('Authorization'))

    @mock.patch.object(oci_registry.RegistrySessionHelper,
                       'get_token_from_config',
                       autospec=True)
    def test_authenticate_401_bearer_trusted_registry(self, token_mock,
                                                      get_mock):
        """A trusted image source host has its challenge accepted."""
        CONF.set_override('secure_cdn_registries', ['docker.io'],
                          group='oci')
        token_mock.return_value = 'localtoken'
        response = mock.Mock()
        response.status_code = 401
        response.headers = {
            'www-authenticate': (
                'bearer realm="https://auth.docker.io/token", '
                'service="registry.docker.io"')}
        response2 = mock.Mock()
        response2.status_code = 200
        response2.json.return_value = {'token': 'me0w'}
        get_mock.side_effect = iter([response, response2])
        self.client.authenticate(
            'oci://registry-1.docker.io/foo/bar:meow',
            username=None,
            password=None)
        get_mock.assert_has_calls([
            mock.call(mock.ANY, 'https://registry-1.docker.io/v2/',
                      timeout=60),
            mock.call(mock.ANY, 'https://auth.docker.io/token',
                      params={'service': 'registry.docker.io',
                              'scope': 'repository:foo/bar:pull'},
                      auth=mock.ANY, timeout=60)])
        self.assertIsNotNone(self.client._cached_auth)
        self.assertEqual('bearer me0w',
                         self.client.session.headers['Authorization'])
        # Credentials are looked up by the image source host, not the
        # realm host.
        token_mock.assert_called_once_with('registry-1.docker.io')

    def test_authenticate_401_bearer_service_mismatch(self, get_mock):
        """An untrusted registry must convey a matching service."""
        response = mock.Mock()
        response.status_code = 401
        response.headers = {
            'www-authenticate': (
                'bearer realm="https://localhost/auth", '
                'service="harbor-registry"')}
        get_mock.return_value = response
        self.assertRaises(
            exception.ImageAuthenticationServiceMismatch,
            self.client.authenticate,
            'oci://localhost/foo/bar:meow',
            username='foo',
            password='bar')
        get_mock.assert_has_calls([
            mock.call(mock.ANY, 'https://localhost/v2/', timeout=60)])

    @mock.patch.object(hashlib, 'new', autospec=True)
    def test_download_blob_from_manifest(self, mock_hash, get_mock):
        CONF.set_override('secure_cdn_registries', ['localhost'], group='oci')
        self.client.session.headers = {'Authorization': 'bearer zoo'}
        mock_file = mock.MagicMock(spec=io.BytesIO)
        mock_hash.return_value.hexdigest.side_effect = iter([
            ('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f'
             '61caaff8a'),
            ('2c26b46b68ffc68ff99b453c1d30413413422d706483bfa0f98a5e8'
             '86266e7ae')
        ])
        csum = ('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c0'
                '60f61caaff8a')
        get_1 = mock.Mock()
        get_1.status_code = 200
        manifest = {
            'layers': [{
                'digest': ('sha256:2c26b46b68ffc68ff99b453c1d30413413422d706'
                           '483bfa0f98a5e886266e7ae')}]
        }
        get_1.text = json.dumps(manifest)
        get_2 = mock.Mock()
        get_2.status_code = 301
        get_2.headers = {'Location': 'https://localhost/foo/sha'}
        get_3 = mock.Mock()
        get_3.status_code = 200
        get_3.iter_content.return_value = ['some', 'content']
        get_mock.side_effect = iter([get_1, get_2, get_3])

        res = self.client.download_blob_from_manifest(
            'oci://localhost/foo/bar@sha256:' + csum,
            mock_file)

        mock_file.write.assert_has_calls([
            mock.call('some'),
            mock.call('content')])
        self.assertEqual(
            ('sha256:2c26b46b68ffc68ff99b453c1d30413413422d706483bfa0f98'
             'a5e886266e7ae'),
            res)
        get_mock.assert_has_calls([
            mock.call(
                mock.ANY,
                ('https://localhost/v2/foo/bar/manifests/sha256:44136fa355b'
                 '3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a'),
                headers={
                    'Accept': 'application/vnd.oci.image.manifest.v1+json'},
                timeout=60),
            mock.call(
                mock.ANY,
                ('https://localhost/v2/foo/bar/blobs/sha256:2c26b46b68ffc68f'
                 'f99b453c1d30413413422d706483bfa0f98a5e886266e7ae'),
                stream=True,
                timeout=60),
            mock.call(
                mock.ANY,
                'https://localhost/foo/sha',
                stream=True,
                timeout=60)
        ])

    @mock.patch.object(hashlib, 'new', autospec=True)
    def test_download_blob_from_manifest_code_check(self, mock_hash,
                                                    get_mock):
        mock_file = mock.MagicMock(spec=io.BytesIO)
        mock_hash.return_value.hexdigest.side_effect = iter([
            ('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f'
             '61caaff8a'),
            ('2c26b46b68ffc68ff99b453c1d30413413422d706483bfa0f98a5e8'
             '86266e7ae')
        ])
        csum = ('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c0'
                '60f61caaff8a')
        get_1 = mock.Mock()
        get_1.status_code = 200
        manifest = {
            'layers': [{
                'digest': ('sha256:2c26b46b68ffc68ff99b453c1d30413413422d706'
                           '483bfa0f98a5e886266e7ae')}]
        }
        get_1.text = json.dumps(manifest)
        get_2 = mock.Mock()
        get_2.status_code = 301
        get_2.headers = {'Location': 'https://localhost/foo/sha'}
        get_3 = mock.Mock()
        get_3.status_code = 204
        get_3.iter_content.return_value = ['some', 'content']
        get_mock.side_effect = iter([get_1, get_2, get_3])

        self.assertRaisesRegex(
            exception.ImageRefValidationFailed,
            'Got HTTP code 204',
            self.client.download_blob_from_manifest,
            'oci://localhost/foo/bar@sha256:' + csum,
            mock_file)

        mock_file.write.assert_not_called()
        get_mock.assert_has_calls([
            mock.call(
                mock.ANY,
                ('https://localhost/v2/foo/bar/manifests/sha256:44136fa355b'
                 '3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a'),
                headers={
                    'Accept': 'application/vnd.oci.image.manifest.v1+json'},
                timeout=60),
            mock.call(
                mock.ANY,
                ('https://localhost/v2/foo/bar/blobs/sha256:2c26b46b68ffc68f'
                 'f99b453c1d30413413422d706483bfa0f98a5e886266e7ae'),
                stream=True,
                timeout=60),
            mock.call(
                mock.ANY,
                'https://localhost/foo/sha',
                stream=True,
                timeout=60)
        ])

    @mock.patch.object(hashlib, 'new', autospec=True)
    def test_download_blob_from_manifest_code_401(self, mock_hash,
                                                  get_mock):
        self.client.session.headers = {'Authorization': 'bearer zoo'}
        mock_file = mock.MagicMock(spec=io.BytesIO)
        mock_hash.return_value.hexdigest.side_effect = iter([
            ('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f'
             '61caaff8a'),
            ('2c26b46b68ffc68ff99b453c1d30413413422d706483bfa0f98a5e8'
             '86266e7ae')
        ])
        csum = ('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c0'
                '60f61caaff8a')
        get_1 = mock.Mock()
        get_1.status_code = 200
        manifest = {
            'layers': [{
                'digest': ('sha256:2c26b46b68ffc68ff99b453c1d30413413422d706'
                           '483bfa0f98a5e886266e7ae')}]
        }
        get_1.text = json.dumps(manifest)
        get_2 = mock.Mock()
        get_2.status_code = 401
        get_2_exc = requests.exceptions.HTTPError(
            response=get_2)
        # Authentication is automatically retried, hence
        # needing to return exceptions twice.
        get_mock.side_effect = iter([get_1, get_2_exc, get_2_exc])

        self.assertRaises(
            exception.ImageServiceAuthenticationRequired,
            self.client.download_blob_from_manifest,
            'oci://localhost/foo/bar@sha256:' + csum,
            mock_file)

        mock_file.write.assert_not_called()
        get_mock.assert_has_calls([
            mock.call(
                mock.ANY,
                ('https://localhost/v2/foo/bar/manifests/sha256:44136fa355b'
                 '3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a'),
                headers={
                    'Accept': 'application/vnd.oci.image.manifest.v1+json'},
                timeout=60),
            mock.call(
                mock.ANY,
                ('https://localhost/v2/foo/bar/blobs/sha256:2c26b46b68ffc68f'
                 'f99b453c1d30413413422d706483bfa0f98a5e886266e7ae'),
                stream=True,
                timeout=60),
            mock.call(
                mock.ANY,
                ('https://localhost/v2/foo/bar/blobs/sha256:2c26b46b68ffc68f'
                 'f99b453c1d30413413422d706483bfa0f98a5e886266e7ae'),
                stream=True,
                timeout=60),
        ])

    @mock.patch.object(hashlib, 'new', autospec=True)
    def test_download_blob_from_manifest_code_404(self, mock_hash,
                                                  get_mock):
        mock_file = mock.MagicMock(spec=io.BytesIO)
        mock_hash.return_value.hexdigest.side_effect = iter([
            ('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f'
             '61caaff8a'),
            ('2c26b46b68ffc68ff99b453c1d30413413422d706483bfa0f98a5e8'
             '86266e7ae')
        ])
        csum = ('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c0'
                '60f61caaff8a')
        get_1 = mock.Mock()
        get_1.status_code = 200
        manifest = {
            'layers': [{
                'digest': ('sha256:2c26b46b68ffc68ff99b453c1d30413413422d706'
                           '483bfa0f98a5e886266e7ae')}]
        }
        get_1.text = json.dumps(manifest)
        get_2 = mock.Mock()
        get_2.status_code = 404
        get_2_exc = requests.exceptions.HTTPError(
            response=get_2)
        get_mock.side_effect = iter([get_1, get_2_exc])

        self.assertRaises(
            exception.ImageNotFound,
            self.client.download_blob_from_manifest,
            'oci://localhost/foo/bar@sha256:' + csum,
            mock_file)

        mock_file.write.assert_not_called()
        get_mock.assert_has_calls([
            mock.call(
                mock.ANY,
                ('https://localhost/v2/foo/bar/manifests/sha256:44136fa355b'
                 '3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a'),
                headers={
                    'Accept': 'application/vnd.oci.image.manifest.v1+json'},
                timeout=60),
            mock.call(
                mock.ANY,
                ('https://localhost/v2/foo/bar/blobs/sha256:2c26b46b68ffc68f'
                 'f99b453c1d30413413422d706483bfa0f98a5e886266e7ae'),
                stream=True,
                timeout=60),
        ])

    @mock.patch.object(hashlib, 'new', autospec=True)
    def test_download_blob_from_manifest_code_403(self, mock_hash,
                                                  get_mock):
        mock_file = mock.MagicMock(spec=io.BytesIO)
        mock_hash.return_value.hexdigest.side_effect = iter([
            ('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f'
             '61caaff8a'),
            ('2c26b46b68ffc68ff99b453c1d30413413422d706483bfa0f98a5e8'
             '86266e7ae')
        ])
        csum = ('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c0'
                '60f61caaff8a')
        get_1 = mock.Mock()
        get_1.status_code = 200
        manifest = {
            'layers': [{
                'digest': ('sha256:2c26b46b68ffc68ff99b453c1d30413413422d706'
                           '483bfa0f98a5e886266e7ae')}]
        }
        get_1.text = json.dumps(manifest)
        get_2 = mock.Mock()
        get_2.status_code = 403
        get_2_exc = requests.exceptions.HTTPError(
            response=get_2)
        get_mock.side_effect = iter([get_1, get_2_exc])

        self.assertRaises(
            exception.ImageNotFound,
            self.client.download_blob_from_manifest,
            'oci://localhost/foo/bar@sha256:' + csum,
            mock_file)
        mock_file.write.assert_not_called()
        self.assertEqual(2, get_mock.call_count)

    @mock.patch.object(hashlib, 'new', autospec=True)
    def test_download_blob_from_manifest_code_500(self, mock_hash,
                                                  get_mock):
        mock_file = mock.MagicMock(spec=io.BytesIO)
        mock_hash.return_value.hexdigest.side_effect = iter([
            ('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f'
             '61caaff8a'),
            ('2c26b46b68ffc68ff99b453c1d30413413422d706483bfa0f98a5e8'
             '86266e7ae')
        ])
        csum = ('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c0'
                '60f61caaff8a')
        get_1 = mock.Mock()
        get_1.status_code = 200
        manifest = {
            'layers': [{
                'digest': ('sha256:2c26b46b68ffc68ff99b453c1d30413413422d706'
                           '483bfa0f98a5e886266e7ae')}]
        }
        get_1.text = json.dumps(manifest)
        get_2 = mock.Mock()
        get_2.status_code = 500
        get_2_exc = requests.exceptions.HTTPError(
            response=get_2)
        get_mock.side_effect = iter([get_1, get_2_exc])

        self.assertRaises(
            exception.TemporaryFailure,
            self.client.download_blob_from_manifest,
            'oci://localhost/foo/bar@sha256:' + csum,
            mock_file)
        mock_file.write.assert_not_called()
        self.assertEqual(2, get_mock.call_count)

    def test_authenticate_ssl_error_with_http_fallback_enabled(
            self, get_mock):
        """Test authentication falls back to HTTP on SSLError when enabled."""
        CONF.set_override('permit_fallback_to_http_transport', True,
                          group='oci')
        response_https = mock.Mock()
        response_https.status_code = 200
        ssl_error = requests.exceptions.SSLError('SSL handshake failed')
        response_http = mock.Mock()
        response_http.status_code = 200
        get_mock.side_effect = iter([ssl_error, response_http])

        self.client.authenticate('oci://localhost/foo/bar:latest')

        self.assertEqual(2, get_mock.call_count)
        # First call should be HTTPS
        get_mock.assert_any_call(
            mock.ANY, 'https://localhost/v2/', timeout=60)
        # Second call should be HTTP
        get_mock.assert_any_call(
            mock.ANY, 'http://localhost/v2/', timeout=60)
        # Verify override scheme is set
        self.assertEqual('http', self.client._override_protocol_scheme)

    def test_authenticate_ssl_error_with_http_fallback_disabled(
            self, get_mock):
        """Test SSLError is raised when HTTP fallback is disabled."""
        CONF.set_override('permit_fallback_to_http_transport', False,
                          group='oci')
        ssl_error = requests.exceptions.SSLError('SSL handshake failed')
        get_mock.side_effect = ssl_error

        self.assertRaises(
            requests.exceptions.SSLError,
            self.client.authenticate,
            'oci://localhost/foo/bar:latest')

        # Only one HTTPS call should be made
        self.assertEqual(1, get_mock.call_count)
        get_mock.assert_called_once_with(
            mock.ANY, 'https://localhost/v2/', timeout=60)

    def test_authenticate_successful_https_no_fallback(self, get_mock):
        """Test normal authentication without needing fallback."""
        response = mock.Mock()
        response.status_code = 200
        get_mock.return_value = response

        self.client.authenticate('oci://localhost/foo/bar:latest')

        # Only HTTPS call should be made
        get_mock.assert_called_once_with(
            mock.ANY, 'https://localhost/v2/', timeout=60)
        # Override scheme should not be set
        self.assertIsNone(self.client._override_protocol_scheme)

    def test_get_manifest_ssl_error_with_http_fallback_enabled(
            self, get_mock):
        """Test manifest retrieval falls back to HTTP on SSLError."""
        CONF.set_override('permit_fallback_to_http_transport', True,
                          group='oci')
        csum = ('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c0'
                '60f61caaff8a')

        ssl_error = requests.exceptions.SSLError('SSL handshake failed')
        response_http = mock.Mock()
        response_http.status_code = 200
        response_http.text = '{}'
        response_http.headers = {}
        get_mock.side_effect = iter([ssl_error, response_http])

        res = self.client.get_manifest(
            'oci://localhost/local@sha256:' + csum)

        self.assertEqual({}, res)
        self.assertEqual(2, get_mock.call_count)
        # First call HTTPS
        get_mock.assert_any_call(
            mock.ANY,
            'https://localhost/v2/local/manifests/sha256:' + csum,
            headers={'Accept': 'application/vnd.oci.image.manifest.v1+json'},
            timeout=60)
        # Second call HTTP
        get_mock.assert_any_call(
            mock.ANY,
            'http://localhost/v2/local/manifests/sha256:' + csum,
            headers={'Accept': 'application/vnd.oci.image.manifest.v1+json'},
            timeout=60)

    def test_get_manifest_ssl_error_with_http_fallback_disabled(
            self, get_mock):
        """Test SSLError is raised when manifest fallback is disabled."""
        CONF.set_override('permit_fallback_to_http_transport', False,
                          group='oci')
        csum = ('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c0'
                '60f61caaff8a')

        ssl_error = requests.exceptions.SSLError('SSL handshake failed')
        get_mock.side_effect = ssl_error

        self.assertRaises(
            requests.exceptions.SSLError,
            self.client.get_manifest,
            'oci://localhost/local@sha256:' + csum)

        self.assertEqual(1, get_mock.call_count)

    def test_get_manifest_after_previous_http_fallback(self, get_mock):
        """Test manifest uses HTTP after override scheme is set."""
        # Simulate previous fallback
        self.client._override_protocol_scheme = 'http'
        csum = ('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c0'
                '60f61caaff8a')

        response = mock.Mock()
        response.status_code = 200
        response.text = '{}'
        response.headers = {}
        get_mock.return_value = response

        res = self.client.get_manifest(
            'oci://localhost/local@sha256:' + csum)

        self.assertEqual({}, res)
        # Should use HTTP directly
        get_mock.assert_called_once_with(
            mock.ANY,
            'http://localhost/v2/local/manifests/sha256:' + csum,
            headers={'Accept': 'application/vnd.oci.image.manifest.v1+json'},
            timeout=60)

    @mock.patch.object(oci_registry.OciClient, '_resolve_tag',
                       autospec=True)
    def test_get_artifact_index_ssl_error_with_http_fallback_enabled(
            self, resolve_tag_mock, get_mock):
        """Test index retrieval falls back to HTTP on SSLError."""
        CONF.set_override('permit_fallback_to_http_transport', True,
                          group='oci')
        resolve_tag_mock.return_value = {
            'image': '/local',
            'tag': 'tag'
        }

        ssl_error = requests.exceptions.SSLError('SSL handshake failed')
        response_http = mock.Mock()
        response_http.status_code = 200
        response_http.text = '{}'
        response_http.headers = {}
        get_mock.side_effect = iter([ssl_error, response_http])

        res = self.client.get_artifact_index('oci://localhost/local:tag')

        self.assertEqual({}, res)
        self.assertEqual(2, get_mock.call_count)
        # First call HTTPS
        get_mock.assert_any_call(
            mock.ANY,
            'https://localhost/v2/local/manifests/tag',
            headers={'Accept': ('application/vnd.oci.image.index.v1+json, '
                                'application/vnd.oci.image.manifest.v1+json')},
            timeout=60)
        # Second call HTTP
        get_mock.assert_any_call(
            mock.ANY,
            'http://localhost/v2/local/manifests/tag',
            headers={'Accept': ('application/vnd.oci.image.index.v1+json, '
                                'application/vnd.oci.image.manifest.v1+json')},
            timeout=60)

    @mock.patch.object(oci_registry.OciClient, '_resolve_tag',
                       autospec=True)
    def test_get_artifact_index_ssl_error_with_http_fallback_disabled(
            self, resolve_tag_mock, get_mock):
        """Test SSLError is raised when index fallback is disabled."""
        CONF.set_override('permit_fallback_to_http_transport', False,
                          group='oci')
        resolve_tag_mock.return_value = {
            'image': '/local',
            'tag': 'tag'
        }

        ssl_error = requests.exceptions.SSLError('SSL handshake failed')
        get_mock.side_effect = ssl_error

        self.assertRaises(
            requests.exceptions.SSLError,
            self.client.get_artifact_index,
            'oci://localhost/local:tag')

        self.assertEqual(1, get_mock.call_count)

    @mock.patch.object(oci_registry.OciClient, '_resolve_tag',
                       autospec=True)
    def test_get_artifact_index_after_previous_http_fallback(
            self, resolve_tag_mock, get_mock):
        """Test index uses HTTP after override scheme is set."""
        # Simulate previous fallback
        self.client._override_protocol_scheme = 'http'
        resolve_tag_mock.return_value = {
            'image': '/local',
            'tag': 'tag'
        }

        response = mock.Mock()
        response.status_code = 200
        response.text = '{}'
        response.headers = {}
        get_mock.return_value = response

        res = self.client.get_artifact_index('oci://localhost/local:tag')

        self.assertEqual({}, res)
        # Should use HTTP directly
        get_mock.assert_called_once_with(
            mock.ANY,
            'http://localhost/v2/local/manifests/tag',
            headers={'Accept': ('application/vnd.oci.image.index.v1+json, '
                                'application/vnd.oci.image.manifest.v1+json')},
            timeout=60)


class OciClientBuildUrlTestCase(base.TestCase):

    def setUp(self):
        super().setUp()
        # Create an instance for testing
        self.client = oci_registry.OciClient(verify=True)

    def test_build_url_default_https_scheme(self):
        """Test _build_url uses HTTPS by default."""
        url = parse.urlparse('oci://localhost/foo/bar')
        result = self.client._build_url(url, '/test')

        self.assertEqual('https://localhost/v2/test', result)
        self.assertIsNone(self.client._override_protocol_scheme)

    def test_build_url_with_http_scheme(self):
        """Test _build_url with HTTP scheme sets override."""
        url = parse.urlparse('oci://localhost/foo/bar')
        result = self.client._build_url(url, '/test', scheme='http')

        self.assertEqual('http://localhost/v2/test', result)
        self.assertEqual('http', self.client._override_protocol_scheme)

    def test_build_url_uses_cached_override_scheme(self):
        """Test _build_url uses cached override for subsequent calls."""
        self.client._override_protocol_scheme = 'http'
        url = parse.urlparse('oci://localhost/foo/bar')

        # Call with default scheme, should use cached http
        result = self.client._build_url(url, '/test')

        self.assertEqual('http://localhost/v2/test', result)
        self.assertEqual('http', self.client._override_protocol_scheme)

    def test_build_url_override_persists(self):
        """Test override scheme persists across multiple calls."""
        url = parse.urlparse('oci://localhost/foo/bar')

        # First call with http
        result1 = self.client._build_url(
            url, '/test1', scheme='http')
        self.assertEqual('http://localhost/v2/test1', result1)

        # Second call without specifying scheme
        result2 = self.client._build_url(url, '/test2')
        self.assertEqual('http://localhost/v2/test2', result2)

        # Third call explicitly with https, should still use http
        result3 = self.client._build_url(
            url, '/test3', scheme='https')
        self.assertEqual('http://localhost/v2/test3', result3)


class TestRegistrySessionHelper(base.TestCase):

    def test_get_token_from_config_default(self):
        self.assertIsNone(
            oci_registry.RegistrySessionHelper.get_token_from_config(
                'foo.bar'))

    def test_get_token_from_config(self):
        CONF.set_override('authentication_config', '/tmp/foo',
                          group='oci')
        read_data = """{"auths": {"foo.fqdn": {"auth": "secret"}}}"""
        with mock.patch('builtins.open', mock.mock_open(
                read_data=read_data)):
            res = oci_registry.RegistrySessionHelper.get_token_from_config(
                'foo.fqdn')
        self.assertEqual('secret', res)

    def test_get_token_from_config_no_match(self):
        CONF.set_override('authentication_config', '/tmp/foo',
                          group='oci')
        read_data = """{"auths": {"bar.fqdn": {}}}"""
        with mock.patch('builtins.open', mock.mock_open(
                read_data=read_data)):
            res = oci_registry.RegistrySessionHelper.get_token_from_config(
                'foo.fqdn')
        self.assertIsNone(res)

    def test_get_token_from_config_bad_file(self):
        CONF.set_override('authentication_config', '/tmp/foo',
                          group='oci')
        read_data = """{"auths":..."""
        with mock.patch('builtins.open', mock.mock_open(
                read_data=read_data)):
            res = oci_registry.RegistrySessionHelper.get_token_from_config(
                'foo.fqdn')
        self.assertIsNone(res)

    def test_preshared_cred_to_auth_base64_user_pass(self):
        # base64("user:pass") should be split into basic auth credentials.
        cred = base64.b64encode(b'user:pass').decode('ascii')
        auth = oci_registry.RegistrySessionHelper._preshared_cred_to_auth(
            cred)
        self.assertEqual(
            requests.auth.HTTPBasicAuth('user', 'pass'), auth)

    def test_preshared_cred_to_auth_base64_pass_with_colon(self):
        # The password portion is permitted to contain colons; only the
        # first colon delimits the username.
        cred = base64.b64encode(b'user:pa:ss').decode('ascii')
        auth = oci_registry.RegistrySessionHelper._preshared_cred_to_auth(
            cred)
        self.assertEqual(
            requests.auth.HTTPBasicAuth('user', 'pa:ss'), auth)

    def test_preshared_cred_to_auth_opaque_token_not_base64(self):
        # A JWT style bearer token contains characters outside the base64
        # alphabet and must be passed through as a bare password.
        cred = 'header.payload.signature'
        auth = oci_registry.RegistrySessionHelper._preshared_cred_to_auth(
            cred)
        self.assertEqual(requests.auth.HTTPBasicAuth('', cred), auth)

    def test_preshared_cred_to_auth_base64_no_colon(self):
        # A value which is valid base64 but does not decode to a
        # username:password pair is treated as an opaque token.
        cred = base64.b64encode(b'plaintoken').decode('ascii')
        auth = oci_registry.RegistrySessionHelper._preshared_cred_to_auth(
            cred)
        self.assertEqual(requests.auth.HTTPBasicAuth('', cred), auth)

    def test_preshared_cred_to_auth_base64_non_utf8(self):
        # Valid base64 which decodes to non-UTF-8 bytes is not a
        # username:password pair.
        cred = base64.b64encode(b'\xff\xfe').decode('ascii')
        auth = oci_registry.RegistrySessionHelper._preshared_cred_to_auth(
            cred)
        self.assertEqual(requests.auth.HTTPBasicAuth('', cred), auth)

    def test_preshared_cred_to_auth_non_canonical_base64(self):
        # A non-canonical base64 value was not an intentionally encoded
        # credential and is preserved as a bare password.
        cred = 'AB=='
        auth = oci_registry.RegistrySessionHelper._preshared_cred_to_auth(
            cred)
        self.assertEqual(requests.auth.HTTPBasicAuth('', cred), auth)

    def test_get_bearer_token_preshared_base64_basic(self):
        session = mock.Mock()
        resp = mock.Mock()
        resp.json.return_value = {'token': 'tok'}
        session.get.return_value = resp
        cred = base64.b64encode(b'user:pass').decode('ascii')
        token = oci_registry.RegistrySessionHelper.get_bearer_token(
            session, 'oci://foo/bar:latest', password=cred,
            realm='https://foo')
        self.assertEqual('tok', token)
        self.assertEqual(
            requests.auth.HTTPBasicAuth('user', 'pass'),
            session.get.call_args.kwargs['auth'])

    def test_get_bearer_token_preshared_opaque_token(self):
        session = mock.Mock()
        resp = mock.Mock()
        resp.json.return_value = {'token': 'tok'}
        session.get.return_value = resp
        cred = 'header.payload.signature'
        token = oci_registry.RegistrySessionHelper.get_bearer_token(
            session, 'oci://foo/bar:latest', password=cred,
            realm='https://foo')
        self.assertEqual('tok', token)
        self.assertEqual(
            requests.auth.HTTPBasicAuth('', cred),
            session.get.call_args.kwargs['auth'])

    def test_get_bearer_token_realm_host_mismatch(self):
        session = mock.Mock()
        self.assertRaises(
            exception.ImageAuthenticationRealmHostMismatch,
            oci_registry.RegistrySessionHelper.get_bearer_token,
            session,
            'oci://foo.bar/foo/bar:meow',
            realm='https://meow.bar/token')
        # No request may be made to the realm host.
        session.get.assert_not_called()

    def test_get_bearer_token_realm_host_mismatch_with_credentials(self):
        # The check runs before the credential branches, so explicit
        # credentials are equally protected from a spoofed realm.
        session = mock.Mock()
        self.assertRaises(
            exception.ImageAuthenticationRealmHostMismatch,
            oci_registry.RegistrySessionHelper.get_bearer_token,
            session,
            'oci://foo.bar/foo/bar:meow',
            username='user',
            password='pass',
            realm='https://meow.bar/token')
        session.get.assert_not_called()

    def test_get_bearer_token_realm_host_match(self):
        session = mock.Mock()
        resp = mock.Mock()
        resp.json.return_value = {'token': 'tok'}
        session.get.return_value = resp
        token = oci_registry.RegistrySessionHelper.get_bearer_token(
            session, 'oci://foo.bar/foo/bar:meow',
            realm='https://foo.bar/token')
        self.assertEqual('tok', token)
        session.get.assert_called_once_with(
            'https://foo.bar/token', params={}, auth=None, timeout=60)

    def test_get_bearer_token_service_match(self):
        session = mock.Mock()
        resp = mock.Mock()
        resp.json.return_value = {'token': 'tok'}
        session.get.return_value = resp
        token = oci_registry.RegistrySessionHelper.get_bearer_token(
            session, 'oci://localhost/foo/bar:meow',
            realm='https://localhost/auth',
            service='localhost')
        self.assertEqual('tok', token)
        session.get.assert_called_once_with(
            'https://localhost/auth', params={'service': 'localhost'},
            auth=None, timeout=60)

    def test_get_bearer_token_service_mismatch(self):
        # A realm which points back at the image source host is not
        # sufficient when a conveyed service names something else.
        session = mock.Mock()
        self.assertRaises(
            exception.ImageAuthenticationServiceMismatch,
            oci_registry.RegistrySessionHelper.get_bearer_token,
            session,
            'oci://localhost/foo/bar:meow',
            realm='https://localhost/auth',
            service='harbor-registry')
        session.get.assert_not_called()

    def test_get_bearer_token_trusted_image_host_accepts_conveyed_realm(self):
        # For a trusted image source host, the challenge is accepted as
        # conveyed, including a realm on a separate host and a service
        # which does not match the image source host.
        CONF.set_override('secure_cdn_registries', ['docker.io'],
                          group='oci')
        session = mock.Mock()
        resp = mock.Mock()
        resp.json.return_value = {'token': 'tok'}
        session.get.return_value = resp
        token = oci_registry.RegistrySessionHelper.get_bearer_token(
            session, 'oci://registry-1.docker.io/foo/bar:meow',
            realm='https://auth.docker.io/token',
            service='registry.docker.io')
        self.assertEqual('tok', token)
        session.get.assert_called_once_with(
            'https://auth.docker.io/token',
            params={'service': 'registry.docker.io'}, auth=None,
            timeout=60)

    def test_is_trusted_cdn_host_exact_match(self):
        CONF.set_override('secure_cdn_registries',
                          ['docker.io', 'quay.io'], group='oci')
        self.assertTrue(
            oci_registry.RegistrySessionHelper._is_trusted_cdn_host(
                'docker.io'))
        self.assertTrue(
            oci_registry.RegistrySessionHelper._is_trusted_cdn_host(
                'quay.io'))

    def test_is_trusted_cdn_host_subdomain(self):
        CONF.set_override('secure_cdn_registries', ['docker.io'],
                          group='oci')
        self.assertTrue(
            oci_registry.RegistrySessionHelper._is_trusted_cdn_host(
                'cdn.docker.io'))
        self.assertTrue(
            oci_registry.RegistrySessionHelper._is_trusted_cdn_host(
                'a.b.docker.io'))

    def test_is_trusted_cdn_host_lookalike(self):
        # Entries must not match a host which merely contains the
        # entry as a substring.
        CONF.set_override('secure_cdn_registries', ['docker.io'],
                          group='oci')
        self.assertFalse(
            oci_registry.RegistrySessionHelper._is_trusted_cdn_host(
                'docker.io.bad.example.com'))
        self.assertFalse(
            oci_registry.RegistrySessionHelper._is_trusted_cdn_host(
                'notdocker.io'))

    def test_is_trusted_cdn_host_unlisted(self):
        CONF.set_override('secure_cdn_registries', ['docker.io'],
                          group='oci')
        self.assertFalse(
            oci_registry.RegistrySessionHelper._is_trusted_cdn_host(
                'evil.example.com'))
        self.assertFalse(
            oci_registry.RegistrySessionHelper._is_trusted_cdn_host(''))
        self.assertFalse(
            oci_registry.RegistrySessionHelper._is_trusted_cdn_host(None))

    def test_is_trusted_cdn_host_case_insensitive(self):
        CONF.set_override('secure_cdn_registries', ['Docker.IO'],
                          group='oci')
        self.assertTrue(
            oci_registry.RegistrySessionHelper._is_trusted_cdn_host(
                'docker.io'))

    def test_check_redirect_trusted_not_a_redirect(self):
        session = mock.Mock()
        session.headers = {'Authorization': 'Bearer zoo'}
        response = mock.Mock()
        response.status_code = 200
        result = oci_registry.RegistrySessionHelper.check_redirect_trusted(
            response, session, stream=True, timeout=60)
        self.assertIs(response, result)
        session.get.assert_not_called()

    def test_check_redirect_trusted_follows_to_secure_cdn(self):
        CONF.set_override('secure_cdn_registries', ['docker.io'],
                          group='oci')
        session = mock.Mock()
        session.headers = {'Authorization': 'Bearer zoo'}
        redirect = mock.Mock()
        redirect.status_code = 302
        redirect.headers = {'Location': 'https://docker.io/v2/foo'}
        response = mock.Mock()
        response.status_code = 200
        session.get.return_value = response
        oci_registry.RegistrySessionHelper.check_redirect_trusted(
            redirect, session, stream=True, timeout=60)
        session.get.assert_called_once_with(
            'https://docker.io/v2/foo', stream=True, timeout=60)
        # The response from the redirect target is the one which gets
        # checked, and the credential stays on the session.
        response.raise_for_status.assert_called_once_with()
        self.assertEqual('utf-8', response.encoding)
        self.assertEqual('Bearer zoo',
                         session.headers.get('Authorization'))

    def test_check_redirect_trusted_lookalike_followed(self):
        # A look-alike of a configured CDN is not trusted. The request
        # is still made, but without the credential; the connection
        # error test below pins that handling.
        CONF.set_override('secure_cdn_registries', ['docker.io'],
                          group='oci')
        session = mock.Mock()
        session.headers = {'Authorization': 'Bearer zoo'}
        redirect = mock.Mock()
        redirect.status_code = 302
        redirect.headers = {
            'Location': 'https://docker.io.bad.example.com/v2/foo'}
        response = mock.Mock()
        response.status_code = 200
        session.get.return_value = response
        oci_registry.RegistrySessionHelper.check_redirect_trusted(
            redirect, session, stream=True, timeout=60)
        session.get.assert_called_once_with(
            'https://docker.io.bad.example.com/v2/foo',
            stream=True, timeout=60)
        response.raise_for_status.assert_called_once_with()
        # The credential is restored to the session afterwards.
        self.assertEqual('Bearer zoo',
                         session.headers.get('Authorization'))

    def test_check_redirect_trusted_lookalike_connection_error(self):
        # Fails safe: the credential is not left on the session when
        # the request to an untrusted host fails before it can be
        # restored, so a later request re-authenticates instead of the
        # credential ever being sent to the untrusted host.
        CONF.set_override('secure_cdn_registries', ['docker.io'],
                          group='oci')
        session = mock.Mock()
        session.headers = {'Authorization': 'Bearer zoo'}
        redirect = mock.Mock()
        redirect.status_code = 302
        redirect.headers = {
            'Location': 'https://docker.io.bad.example.com/v2/foo'}
        session.get.side_effect = requests.exceptions.ConnectionError(
            'no route to host')
        self.assertRaises(
            requests.exceptions.ConnectionError,
            oci_registry.RegistrySessionHelper.check_redirect_trusted,
            redirect, session, stream=True, timeout=60)
        session.get.assert_called_once_with(
            'https://docker.io.bad.example.com/v2/foo',
            stream=True, timeout=60)
        self.assertNotIn('Authorization', session.headers)

    def test_check_redirect_trusted_connection_error_to_secure_cdn(self):
        # The credential is re-attached before the request to the
        # trusted host is made, so it accompanies the request and is
        # already back on the session when the request fails.
        CONF.set_override('secure_cdn_registries', ['docker.io'],
                          group='oci')
        session = mock.Mock()
        session.headers = {'Authorization': 'Bearer zoo'}
        redirect = mock.Mock()
        redirect.status_code = 302
        redirect.headers = {'Location': 'https://docker.io/v2/foo'}
        session.get.side_effect = requests.exceptions.ConnectionError(
            'no route to host')
        self.assertRaises(
            requests.exceptions.ConnectionError,
            oci_registry.RegistrySessionHelper.check_redirect_trusted,
            redirect, session, stream=True, timeout=60)
        session.get.assert_called_once_with(
            'https://docker.io/v2/foo', stream=True, timeout=60)
        self.assertEqual('Bearer zoo',
                         session.headers.get('Authorization'))

    def test_check_redirect_trusted_userinfo_not_trusted(self):
        # Userinfo in the redirect netloc must not fake a hostname
        # match with the configured CDN list.
        CONF.set_override('secure_cdn_registries', ['docker.io'],
                          group='oci')
        session = mock.Mock()
        session.headers = {'Authorization': 'Bearer zoo'}
        redirect = mock.Mock()
        redirect.status_code = 302
        redirect.headers = {
            'Location': 'https://docker.io@evil.example.com/v2/foo'}
        session.get.side_effect = requests.exceptions.ConnectionError(
            'no route to host')
        self.assertRaises(
            requests.exceptions.ConnectionError,
            oci_registry.RegistrySessionHelper.check_redirect_trusted,
            redirect, session, stream=True, timeout=60)
        session.get.assert_called_once_with(
            'https://docker.io@evil.example.com/v2/foo',
            stream=True, timeout=60)
        self.assertNotIn('Authorization', session.headers)

    def test_check_redirect_trusted_401_no_reauth(self):
        # Without a www-authenticate header there is nothing to
        # reauthenticate against; the error propagates.
        CONF.set_override('secure_cdn_registries', ['docker.io'],
                          group='oci')
        session = mock.Mock()
        session.headers = {'Authorization': 'Bearer zoo'}
        redirect = mock.Mock()
        redirect.status_code = 302
        redirect.headers = {'Location': 'https://docker.io/v2/foo'}
        response = mock.Mock()
        response.status_code = 401
        response.headers = {}
        response.text = 'denied'
        response.reason = 'Unauthorized'
        response.raise_for_status.side_effect = (
            requests.exceptions.HTTPError(response=response))
        session.get.return_value = response
        self.assertRaises(
            requests.exceptions.HTTPError,
            oci_registry.RegistrySessionHelper.check_redirect_trusted,
            redirect, session, stream=True, timeout=60)
        session.get.assert_called_once_with(
            'https://docker.io/v2/foo', stream=True, timeout=60)
        session.reauthenticate.assert_not_called()

    def test_check_redirect_trusted_401_reauth(self):
        CONF.set_override('secure_cdn_registries', ['docker.io'],
                          group='oci')
        session = mock.Mock()
        session.headers = {'Authorization': 'Bearer zoo'}
        session.auth_args = {}
        redirect = mock.Mock()
        redirect.status_code = 302
        redirect.headers = {'Location': 'https://docker.io/v2/foo'}
        response = mock.Mock()
        response.status_code = 401
        response.headers = {
            'www-authenticate': 'Bearer realm="https://auth.example.com"'}
        response.text = 'denied'
        response.reason = 'Unauthorized'
        response.raise_for_status.side_effect = (
            requests.exceptions.HTTPError(response=response))
        session.get.return_value = response
        self.assertRaises(
            requests.exceptions.HTTPError,
            oci_registry.RegistrySessionHelper.check_redirect_trusted,
            redirect, session, stream=True, timeout=60)
        session.get.assert_called_once_with(
            'https://docker.io/v2/foo', stream=True, timeout=60)
        session.reauthenticate.assert_called_once_with()
        self.assertEqual('1', session.headers.get('_ReAuth'))

    def test_check_redirect_trusted_429(self):
        CONF.set_override('secure_cdn_registries', ['docker.io'],
                          group='oci')
        session = mock.Mock()
        session.headers = {'Authorization': 'Bearer zoo'}
        redirect = mock.Mock()
        redirect.status_code = 302
        redirect.headers = {'Location': 'https://docker.io/v2/foo'}
        response = mock.Mock()
        response.status_code = 429
        response.headers = {}
        response.text = 'slow down'
        response.reason = 'Too Many Requests'
        session.get.return_value = response
        self.assertRaises(
            exception.ImageHostRateLimitFailure,
            oci_registry.RegistrySessionHelper.check_redirect_trusted,
            redirect, session, stream=True, timeout=60)
        session.get.assert_called_once_with(
            'https://docker.io/v2/foo', stream=True, timeout=60)
        response.raise_for_status.assert_not_called()


class MakeSessionTLSTestCase(base.TestCase):

    def test_make_session_defaults(self):
        """Default config returns session with TLS 1.3."""
        ms = oci_registry.MakeSession(verify=True)
        session = ms.create()
        adapter = session.get_adapter('https://example.com')
        self.assertIsInstance(
            adapter, image_service.TLSHTTPAdapter)
        self.assertEqual(
            ssl.TLSVersion.TLSv1_3,
            adapter._ssl_context.minimum_version)

    def test_make_session_tls_minimum_version_1_2(self):
        CONF.set_override(
            'webserver_tls_minimum_version', '1.2')
        ms = oci_registry.MakeSession(verify=True)
        session = ms.create()
        adapter = session.get_adapter('https://example.com')
        self.assertIsInstance(
            adapter, image_service.TLSHTTPAdapter)
        self.assertEqual(
            ssl.TLSVersion.TLSv1_2,
            adapter._ssl_context.minimum_version)

    def test_make_session_tls_ciphers(self):
        CONF.set_override(
            'webserver_tls_ciphers', 'ECDHE+AESGCM')
        with mock.patch.object(
                ssl.SSLContext, 'set_ciphers',
                autospec=True) as mock_set_ciphers:
            ms = oci_registry.MakeSession(verify=True)
            session = ms.create()
            adapter = session.get_adapter(
                'https://example.com')
            self.assertIsInstance(
                adapter, image_service.TLSHTTPAdapter)
            mock_set_ciphers.assert_called_once_with(
                'ECDHE+AESGCM')

    def test_make_session_tls_all_options(self):
        CONF.set_override(
            'webserver_tls_minimum_version', '1.3')
        CONF.set_override(
            'webserver_tls_ciphers', 'ECDHE+AESGCM')
        with mock.patch.object(
                ssl.SSLContext, 'set_ciphers',
                autospec=True) as mock_set_ciphers:
            ms = oci_registry.MakeSession(verify=True)
            session = ms.create()
            adapter = session.get_adapter(
                'https://example.com')
            self.assertIsInstance(
                adapter, image_service.TLSHTTPAdapter)
            self.assertEqual(
                ssl.TLSVersion.TLSv1_3,
                adapter._ssl_context.minimum_version)
            mock_set_ciphers.assert_called_once_with(
                'ECDHE+AESGCM')

    def test_make_session_verification_disabled(self):
        """SSL context defers verification to requests lib."""
        ms = oci_registry.MakeSession(verify=True)
        session = ms.create()
        adapter = session.get_adapter('https://example.com')
        self.assertFalse(
            adapter._ssl_context.check_hostname)
        self.assertEqual(
            ssl.CERT_NONE,
            adapter._ssl_context.verify_mode)
