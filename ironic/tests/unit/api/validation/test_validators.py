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

from unittest import mock

import pecan.core

from ironic.api import method
from ironic.api import validation
from ironic.api.validation import validators
from ironic.common import args
from ironic.common import exception
from ironic.tests import base as test_base


class TestSchemaValidator(test_base.TestCase):

    def test_uuid_format(self):
        schema = {'type': 'string', 'format': 'uuid'}
        validator = validators.SchemaValidator(schema)

        # passes
        validator.validate('d1903ad5-c774-4bfe-8cf4-8e08d8dbb4d3')

        # fails
        self.assertRaises(
            exception.InvalidParameterValue,
            validator.validate,
            'invalid uuid'
        )

    def test_datetime_format(self):
        schema = {'type': 'string', 'format': 'date-time'}
        validator = validators.SchemaValidator(schema)

        # passes
        validator.validate('2019-10-12T07:20:50.52Z')

        # fails
        self.assertRaises(
            exception.InvalidParameterValue,
            validator.validate,
            'invalid date-time'
        )

    def test_missing_required_parameter(self):
        schema = {
            'type': 'object',
            'properties': {'foo': {'type': 'string'}},
            'required': ['foo'],
        }

        @validation.request_parameter_schema(schema)
        def test_func(self, foo):
            return foo

        self.assertRaises(exception.InvalidParameterValue, test_func, None)


class TestRequestQueryValidation(test_base.TestCase):

    empty_query_schema = {
        'type': 'object',
        'properties': {},
        'additionalProperties': False,
    }

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(
            method.pecan, 'request', autospec=pecan.core.Request)
        self.request = patcher.start()
        self.addCleanup(patcher.stop)
        self.request.body = b'{"foo": "bar"}'
        self.request.json = {'foo': 'bar'}

    def test_body_outside_query_validation(self):
        @method.body('payload')
        @validation.request_query_schema(self.empty_query_schema)
        def test_func(payload):
            return payload

        self.assertIs(self.request.json, test_func())

    def test_body_inside_query_validation(self):
        @validation.request_query_schema(self.empty_query_schema)
        @method.body('payload')
        def test_func(payload):
            return payload

        self.assertIs(self.request.json, test_func())

    def test_unexpected_query_parameter(self):
        called = mock.Mock()

        @method.body('payload')
        @validation.request_query_schema(self.empty_query_schema)
        def test_func(payload, **kwargs):
            called()

        self.assertRaises(
            exception.InvalidParameterValue, test_func, unexpected='value')
        called.assert_not_called()

    def test_converted_query_parameters(self):
        query_schema = {
            'type': 'object',
            'properties': {
                'limit': {'type': 'integer'},
                'detail': {'type': 'boolean'},
                'fields': {'type': 'array', 'items': {'type': 'string'}},
            },
            'additionalProperties': False,
        }

        @method.body('payload')
        @args.validate(limit=args.integer, detail=args.boolean,
                       fields=args.string_list)
        @validation.request_query_schema(query_schema)
        def test_func(payload, limit=None, detail=None, fields=None):
            return payload, limit, detail, fields

        payload, limit, detail, fields = test_func(
            limit='2', detail='true', fields='uuid,name')
        self.assertIs(self.request.json, payload)
        self.assertEqual(2, limit)
        self.assertIs(True, detail)
        self.assertEqual(['uuid', 'name'], fields)

    def test_body_validation_preserved(self):
        body_schema = {
            'type': 'object',
            'properties': {'foo': {'type': 'integer'}},
            'additionalProperties': False,
        }

        @method.body('payload')
        @validation.request_query_schema(self.empty_query_schema)
        @validation.request_body_schema(body_schema)
        def test_func(payload):
            return payload

        self.assertRaises(exception.InvalidParameterValue, test_func)
        self.request.json = {'foo': 1}
        self.assertIs(self.request.json, test_func())

    def test_query_validation_without_body(self):
        @validation.request_query_schema(self.empty_query_schema)
        def test_func(**kwargs):
            return kwargs

        self.assertEqual({}, test_func())
        self.assertRaises(
            exception.InvalidParameterValue, test_func, payload={})


class TestResponseBodyValidation(test_base.TestCase):

    def setUp(self):
        super().setUp()

        self.schema = {
            'type': 'object',
            'properties': {'foo': {'type': 'string'}},
            'required': ['foo'],
        }

    @mock.patch.object(validation, 'LOG', autospec=True)
    def test_response_validation__error(self, mock_log):
        self.config(response_validation='error', group='api')

        @validation.response_body_schema(self.schema)
        def test_func():
            return {'foo': 123}

        self.assertRaises(exception.InvalidParameterValue, test_func)
        mock_log.exception.assert_not_called()

    @mock.patch.object(validation, 'LOG', autospec=True)
    def test_response_validation__warn(self, mock_log):
        self.config(response_validation='warn', group='api')

        @validation.response_body_schema(self.schema)
        def test_func():
            return {'foo': 123}

        result = test_func()
        self.assertEqual({'foo': 123}, result)
        mock_log.exception.assert_called_once_with('Schema failed to validate')

    @mock.patch.object(validation, 'LOG', autospec=True)
    def test_response_validation__ignore(self, mock_log):
        self.config(response_validation='ignore', group='api')

        @validation.response_body_schema(self.schema)
        def test_func():
            return {'foo': 123}

        # Should not call validator at all in ignore mode
        result = test_func()
        self.assertEqual({'foo': 123}, result)
        mock_log.exception.assert_not_called()
