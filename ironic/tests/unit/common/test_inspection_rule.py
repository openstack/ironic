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

from http import client as http_client
from unittest import mock
import yaml

import ddt
from oslo_utils import uuidutils

from ironic.common import exception
from ironic.common import inspection_rules
from ironic.common.inspection_rules import actions
from ironic.common.inspection_rules import base
from ironic.common.inspection_rules import engine
from ironic.common.inspection_rules import utils
from ironic.common.inspection_rules import validation
from ironic.conductor import task_manager
from ironic.tests.unit.db import base as db_base
from ironic.tests.unit.db import utils as db_utils
from ironic.tests.unit.objects import utils as obj_utils


class TestInspectionRules(db_base.DbTestCase):
    def setUp(self):
        super(TestInspectionRules, self).setUp()
        self.node = obj_utils.create_test_node(self.context,
                                               driver='fake-hardware',
                                               driver_info={},
                                               extra={})

        self.sensitive_fields = ['password', 'auth_token', 'bmc_password']
        self.test_data = {
            'username': 'testuser',
            'password': 'secret123',
            'nested': {
                'normal': 'value',
                'password': 'nested_secret'
            },
            'list_data': [
                {'name': 'item1', 'password': 'item1_secret'},
                {'name': 'item2', 'normal': 'value2'}
            ],
            'auth_token': 'abc123token'
        }

        self.inventory = {
            'cpu': {'count': 4, 'architecture': 'x86_64'},
            'memory': {'total': 8192, 'physical_mb': 8192},
            'interfaces': [
                {'name': 'eth0', 'mac_address': '2a:03:9c:53:4e:46'},
                {'name': 'eth1', 'mac_address': 'a2:67:c1:b8:c1:bd'}
            ],
            'disks': [
                {'name': '/dev/sda', 'size': 1000000, 'model': 'test-disk-1'},
                {'name': '/dev/sdb', 'size': 2000000, 'model': 'test-disk-2'}
            ],
            'bmc_address': '192.168.1.100',
            'bmc_password': 'secret'
        }
        self.plugin_data = {"plugin": "data", "logs": "test logs",
                            "password": "plugin_secret"}

        self.rule1 = obj_utils.create_test_inspection_rule(self.context)
        self.rule2 = obj_utils.create_test_inspection_rule(self.context)
        self.sensitive_rule = obj_utils.create_test_inspection_rule(
            self.context, sensitive=True)


class TestLoadRules(TestInspectionRules):
    def test_load_rules(self):
        test_rules = [db_utils.get_test_inspection_rule()]
        test_rules_yaml = yaml.safe_dump(test_rules)
        with mock.patch('builtins.open', mock.mock_open(
                read_data=test_rules_yaml)):
            loaded_rules = engine.get_built_in_rules("fake_file")
            for rule in test_rules:
                del rule["version"]
            self.assertEqual(test_rules, loaded_rules)

    def test_load_rules_not_list(self):
        test_rule = db_utils.get_test_inspection_rule()
        test_rule_yaml = yaml.safe_dump(test_rule)
        with mock.patch('builtins.open', mock.mock_open(
                read_data=test_rule_yaml)):
            self.assertRaises(exception.IronicException,
                              engine.get_built_in_rules,
                              "fake_file")

    def test_load_rules_generate_missing_uuids(self):
        test_rules = [
            {'description': 'rule-a',
             'actions': [{'op': 'set-attribute',
                          'args': {'path': '/foo', 'value': 'bar'}}]},
            {'description': 'rule-b',
             'actions': [{'op': 'set-attribute',
                          'args': {'path': '/foo', 'value': 'baz'}}]},
        ]
        test_rules_yaml = yaml.safe_dump(test_rules)
        with mock.patch('builtins.open', mock.mock_open(
                read_data=test_rules_yaml)):
            loaded_rules = engine.get_built_in_rules("fake_file")

        self.assertEqual('00000000-0000-0000-0000-000000000000',
                         loaded_rules[0]['uuid'])
        self.assertEqual('00000000-0000-0000-0000-000000000001',
                         loaded_rules[1]['uuid'])


@mock.patch('ironic.objects.InspectionRule.list', autospec=True)
class TestApplyRules(TestInspectionRules):
    def setUp(self):
        super(TestApplyRules, self).setUp()

    @mock.patch.object(engine, 'get_built_in_rules', autospec=True)
    @mock.patch.object(engine, '_check_rule', autospec=True)
    def test_apply_rules_no_rules(self, mock_check_rule, mock_get_built_in,
                                  mock_list):
        mock_list.return_value = []
        mock_get_built_in.return_value = []

        with task_manager.acquire(self.context, self.node.uuid) as task:
            result = engine.apply_rules(task, self.inventory,
                                        self.plugin_data, 'main')

        mock_list.assert_called_once_with(
            context=self.context,
            filters={'phase': 'main'})
        mock_get_built_in.assert_called_once()
        mock_check_rule.assert_not_called()
        self.assertIsNone(result)

    @mock.patch.object(engine, 'get_built_in_rules', autospec=True)
    @mock.patch.object(engine, 'apply_actions', autospec=True)
    @mock.patch.object(engine, '_check_rule', autospec=True)
    def test_apply_rules_success(self, mock_check_rule, mock_apply_actions,
                                 mock_get_built_in, mock_list):
        rule1 = {'uuid': 'rule-1', 'priority': 100, 'conditions': [],
                 'actions': [{'op': 'set-attribute',
                              'args': {'path': 'a', 'value': 'b'}}]}
        rule2 = {'uuid': 'rule-2', 'priority': 50, 'conditions': [],
                 'actions': [
                     {'op': 'set-capability',
                      'args': {'name': 'boot_mode', 'value': 'uefi'}}]}
        mock_list.return_value = [rule1]
        mock_get_built_in.return_value = [rule2]
        mock_check_rule.return_value = (mock.MagicMock(), mock.MagicMock())

        with task_manager.acquire(self.context, self.node.uuid) as task:
            engine.apply_rules(task, self.inventory, self.plugin_data, 'main')

        mock_list.assert_called_once_with(
            context=self.context,
            filters={'phase': 'main'})
        mock_get_built_in.assert_called_once()
        self.assertEqual(2, mock_check_rule.call_count)
        self.assertEqual(2, mock_apply_actions.call_count)

    @mock.patch.object(engine, 'get_built_in_rules', autospec=True)
    @mock.patch.object(engine, 'apply_actions', autospec=True)
    @mock.patch.object(engine, '_check_rule', autospec=True)
    def test_apply_rules_some_conditions_pass(self, mock_check_rule,
                                              mock_apply_actions,
                                              mock_get_built_in,
                                              mock_list):
        """Test that rules are skipped when conditions don't match."""
        mock_list.return_value = [self.rule1]
        mock_get_built_in.return_value = [self.rule2]
        mock_check_rule.side_effect = [
            None, (mock.MagicMock(), mock.MagicMock())
        ]

        with task_manager.acquire(self.context, self.node.uuid) as task:
            engine.apply_rules(task, self.inventory, self.plugin_data, 'main')

        self.assertEqual(2, mock_check_rule.call_count)
        mock_apply_actions.assert_called_once()

    @mock.patch.object(engine, 'get_built_in_rules', autospec=True)
    @mock.patch.object(engine, 'apply_actions', autospec=True)
    @mock.patch.object(engine, '_check_rule', autospec=True)
    def test_apply_rules_all_conditions_fail(self, mock_check_rule,
                                             mock_apply_actions,
                                             mock_get_built_in,
                                             mock_list):
        """Test that rules are skipped when conditions don't match."""
        mock_list.return_value = [self.rule1]
        mock_get_built_in.return_value = [self.rule2]
        mock_check_rule.return_value = None

        with task_manager.acquire(self.context, self.node.uuid) as task:
            engine.apply_rules(task, self.inventory, self.plugin_data, 'main')

        self.assertEqual(2, mock_check_rule.call_count)
        mock_apply_actions.assert_not_called()

    @mock.patch.object(engine, 'LOG', autospec=True)
    @mock.patch.object(engine, 'get_built_in_rules', autospec=True)
    @mock.patch.object(engine, 'apply_actions', autospec=True)
    @mock.patch.object(engine, '_check_rule', autospec=True)
    def test_apply_rules_ironic_exception(self, mock_check_rule,
                                          mock_apply_actions,
                                          mock_get_built_in,
                                          mock_log, mock_list):
        """Test that IronicException is re-raised."""
        mock_list.return_value = [self.rule1, self.rule2]
        mock_get_built_in.return_value = []
        mock_check_rule.return_value = (mock.MagicMock(), mock.MagicMock())
        mock_apply_actions.side_effect = [
            exception.IronicException("Expected error"),
            {'plugin_data': {'updated': 'data'}}
        ]

        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.assertRaises(exception.IronicException,
                              engine.apply_rules, task, self.inventory,
                              self.plugin_data, 'main')

        mock_log.error.assert_called_once()
        self.assertEqual(1, mock_apply_actions.call_count)


class TestCheckRule(TestInspectionRules):

    @mock.patch.object(engine, 'check_conditions', autospec=True)
    def test_check_rule_conditions_pass(self, mock_check_conditions):
        """Conditions pass: masked dicts are returned as a tuple."""
        rule = {'uuid': 'rule-1', 'priority': 100, 'conditions': [],
                'actions': [{'op': 'set-attribute',
                             'args': {'path': 'a', 'value': 'b'}}]}
        mock_check_conditions.return_value = True

        with task_manager.acquire(self.context, self.node.uuid) as task:
            result = engine._check_rule(task, rule, self.inventory,
                                        self.plugin_data)

        self.assertIsNotNone(result)
        masked_inventory, masked_plugin_data = result
        mock_check_conditions.assert_called_once()

    @mock.patch.object(engine, 'check_conditions', autospec=True)
    def test_check_rule_conditions_fail(self, mock_check_conditions):
        """Conditions fail: None is returned."""
        rule = {'uuid': 'rule-1', 'priority': 100, 'conditions': [],
                'actions': [{'op': 'set-attribute',
                             'args': {'path': 'a', 'value': 'b'}}]}
        mock_check_conditions.return_value = False

        with task_manager.acquire(self.context, self.node.uuid) as task:
            result = engine._check_rule(task, rule, self.inventory,
                                        self.plugin_data)

        self.assertIsNone(result)
        mock_check_conditions.assert_called_once()

    @mock.patch.object(utils, 'ShallowMaskDict', autospec=True)
    @mock.patch.object(engine, 'check_conditions', autospec=True)
    def test_check_rule_mask_always(self, mock_check_conditions,
                                    mock_masked_dict):
        """mask_secrets='always' enables masking for any rule."""
        self.config(mask_secrets='always', group='inspection_rules')
        rule = {'uuid': 'rule-1', 'sensitive': False, 'conditions': [],
                'actions': []}
        mock_check_conditions.return_value = True

        with task_manager.acquire(self.context, self.node.uuid) as task:
            engine._check_rule(task, rule, self.inventory, self.plugin_data)

        mock_masked_dict.assert_any_call(
            self.inventory, sensitive_fields=engine.SENSITIVE_FIELDS,
            mask_enabled=True)
        mock_masked_dict.assert_any_call(
            self.plugin_data, sensitive_fields=engine.SENSITIVE_FIELDS,
            mask_enabled=True)

    @mock.patch.object(utils, 'ShallowMaskDict', autospec=True)
    @mock.patch.object(engine, 'check_conditions', autospec=True)
    def test_check_rule_mask_never(self, mock_check_conditions,
                                   mock_masked_dict):
        """mask_secrets='never' disables masking for any rule."""
        self.config(mask_secrets='never', group='inspection_rules')
        rule = {'uuid': 'rule-1', 'sensitive': False, 'conditions': [],
                'actions': []}
        mock_check_conditions.return_value = True

        with task_manager.acquire(self.context, self.node.uuid) as task:
            engine._check_rule(task, rule, self.inventory, self.plugin_data)

        mock_masked_dict.assert_any_call(
            self.inventory, sensitive_fields=engine.SENSITIVE_FIELDS,
            mask_enabled=False)
        mock_masked_dict.assert_any_call(
            self.plugin_data, sensitive_fields=engine.SENSITIVE_FIELDS,
            mask_enabled=False)

    @mock.patch.object(utils, 'ShallowMaskDict', autospec=True)
    @mock.patch.object(engine, 'check_conditions', autospec=True)
    def test_check_rule_mask_sensitive_non_sensitive_rule(
            self, mock_check_conditions, mock_masked_dict):
        """mask_secrets='sensitive' masks non-sensitive rules."""
        self.config(mask_secrets='sensitive', group='inspection_rules')
        rule = {'uuid': 'rule-1', 'sensitive': False, 'conditions': [],
                'actions': []}
        mock_check_conditions.return_value = True

        with task_manager.acquire(self.context, self.node.uuid) as task:
            engine._check_rule(task, rule, self.inventory, self.plugin_data)

        mock_masked_dict.assert_any_call(
            self.inventory, sensitive_fields=engine.SENSITIVE_FIELDS,
            mask_enabled=True)
        mock_masked_dict.assert_any_call(
            self.plugin_data, sensitive_fields=engine.SENSITIVE_FIELDS,
            mask_enabled=True)

    @mock.patch.object(utils, 'ShallowMaskDict', autospec=True)
    @mock.patch.object(engine, 'check_conditions', autospec=True)
    def test_check_rule_mask_sensitive_sensitive_rule(
            self, mock_check_conditions, mock_masked_dict):
        """mask_secrets='sensitive' unmasks sensitive rules."""
        self.config(mask_secrets='sensitive', group='inspection_rules')
        rule = {'uuid': 'rule-1', 'sensitive': True, 'conditions': [],
                'actions': []}
        mock_check_conditions.return_value = True

        with task_manager.acquire(self.context, self.node.uuid) as task:
            engine._check_rule(task, rule, self.inventory, self.plugin_data)

        mock_masked_dict.assert_any_call(
            self.inventory, sensitive_fields=engine.SENSITIVE_FIELDS,
            mask_enabled=False)
        mock_masked_dict.assert_any_call(
            self.plugin_data, sensitive_fields=engine.SENSITIVE_FIELDS,
            mask_enabled=False)


@ddt.ddt
class TestOperators(TestInspectionRules):
    def setUp(self):
        super(TestOperators, self).setUp()

    # one @ddt.data element comprises:
    # - data: plugin data before the unset
    # - path: path to unset
    # - exp_ret: expected bool return value
    # - exp_data: plugin data after the unset
    @ddt.data(
        # Dict holding exactly one key: nothing to prune from a parent.
        ({'foo': 'bar'}, 'foo', True, {}),
        # Dict holding several keys still removes only the target.
        ({'foo': 'bar', 'baz': 1}, 'foo', True, {'baz': 1}),
        # A nested path still prunes the emptied parent.
        ({'a': {'b': 1}}, 'a.b', True, {}),
        # A missing key still reports failure.
        ({'foo': 'bar'}, 'nope', False, {'foo': 'bar'}),
        # Siblings are preserved rather than pruned.
        ({'a': {'b': 1, 'z': 2}}, 'a.b', True, {'a': {'z': 2}}),
        # Pruning an emptied parent stops after one level. This pins
        # current behaviour rather than endorsing it.
        ({'a': {'b': {'c': 1}}}, 'a.b.c', True, {'a': {}}),
    )
    @ddt.unpack
    def test_unset_plugin_data(self, data, path, exp_ret, exp_data):
        unset = actions.UnsetPluginDataAction
        self.assertEqual(exp_ret, unset._unset_nested_dict(data, path))
        self.assertEqual(exp_data, data)

    def test_plugin_data_paths_accept_slash_notation(self):
        """Plugin-data paths support slash notation, as attributes do."""
        # Slash and dot notation must produce the same nesting.
        for path in ('foo/bar', 'foo.bar', '/foo/bar'):
            data = {}
            actions.update_nested_dict(data, path, 'v')
            self.assertEqual({'foo': {'bar': 'v'}}, data,
                             'path %r did not nest' % path)

        # Reading back and unsetting agree with it.
        data = {'foo': {'bar': 'v', 'keep': 1}}
        self.assertEqual(
            'v',
            actions.ExtendPluginDataAction._get_nested_value(data, 'foo/bar'))
        self.assertTrue(
            actions.UnsetPluginDataAction._unset_nested_dict(data, 'foo/bar'))
        self.assertEqual({'foo': {'keep': 1}}, data)

    def test_normalize_list_args_does_not_mutate_caller(self):
        """Normalizing must not grow the rule's stored args list."""
        plugin = actions.SetPluginDataAction()
        required, optional = plugin.get_validation_signature()
        args = ['some.path', 'somevalue']

        for _unused in range(3):
            normalized = plugin._normalize_list_args(
                required_args=required, optional_args=optional, op_args=args)
            self.assertEqual({'path': 'some.path', 'value': 'somevalue',
                              'plugin_data': {}}, normalized)
            self.assertEqual(['some.path', 'somevalue'], args)

    def test_normalize_dict_args_does_not_mutate_caller(self):
        """Normalizing must not write context fields into the rule's args."""
        plugin = actions.SetPluginDataAction()
        required, optional = plugin.get_validation_signature()
        args = {'path': 'some.path', 'value': 'somevalue'}

        normalized = plugin._normalize_list_args(
            required_args=required, optional_args=optional, op_args=args)
        self.assertEqual({'path': 'some.path', 'value': 'somevalue',
                          'plugin_data': {}}, normalized)
        self.assertEqual({'path': 'some.path', 'value': 'somevalue'}, args)

        # _process_args fills this field with the node's plugin data; that
        # must not reach the rule's stored args.
        normalized['plugin_data'] = {'bmc_password': 'secret'}
        self.assertNotIn('plugin_data', args)

    def test_normalize_list_args_missing_args_message(self):
        """Too few positional args must give a readable message."""
        plugin = actions.SetAttributeAction()
        required, optional = plugin.get_validation_signature()

        exc = self.assertRaises(
            exception.InspectionRuleValidationFailure,
            plugin._normalize_list_args,
            required_args=required, optional_args=optional,
            op_args=['/driver_info/x'])
        # The message must be interpolated, not a stringified tuple.
        self.assertEqual('Not enough arguments provided. Missing: value',
                         str(exc))

    def test_validate_rule_reports_bad_args_as_invalid(self):
        """Bad operator args must surface as Invalid (HTTP 400), not 500."""
        rule = {
            'uuid': '11111111-2222-3333-4444-555555555555',
            'phase': 'main',
            'priority': 0,
            'conditions': [{'op': 'eq', 'args': {'bogus': 1}}],
            'actions': [{'op': 'set-attribute',
                         'args': {'path': 'driver_info/x', 'value': 'y'}}],
        }
        exc = self.assertRaises(exception.Invalid,
                                validation.validate_rule, rule)
        self.assertEqual(http_client.BAD_REQUEST, exc.code)

    def test_operator_exceptions(self):
        """Test that operators raise proper exceptions for invalid inputs."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            # NetOperator with invalid subnet
            net_op = inspection_rules.operators.NetOperator()
            self.assertRaises(
                exception.InspectionRuleExecutionFailure,
                net_op, task, address='192.168.1.1', subnet='invalid-subnet'
            )

            # MatchesOperator with invalid regex
            matches_op = inspection_rules.operators.MatchesOperator()
            self.assertRaises(
                exception.InspectionRuleExecutionFailure,
                matches_op, task, value='test', regex='[unclosed'
            )

            # ContainsOperator with invalid regex
            contains_op = inspection_rules.operators.ContainsOperator()
            self.assertRaises(
                exception.InspectionRuleExecutionFailure,
                contains_op, task, value='test', regex='[unclosed'
            )

            # SimpleOperator with non-list values
            eq_op = inspection_rules.operators.EqOperator()
            self.assertRaises(
                exception.RuleConditionCheckFailure,
                eq_op, task, values="not-a-list"
            )

    def test_matches_operator_anchors_whole_value(self):
        """matches must compare the whole value, including alternations."""
        matches_op = inspection_rules.operators.MatchesOperator()
        with task_manager.acquire(self.context, self.node.uuid) as task:
            # Each branch of an alternation is anchored at both ends.
            self.assertTrue(matches_op(task, value='foo', regex='foo|bar'))
            self.assertTrue(matches_op(task, value='bar', regex='foo|bar'))
            self.assertFalse(matches_op(task, value='foobaz',
                                        regex='foo|bar'))
            self.assertFalse(matches_op(task, value='bazbar',
                                        regex='foo|bar'))
            # A pattern the caller already anchored keeps working.
            self.assertTrue(matches_op(task, value='foo', regex='foo$'))
            # A trailing escaped dollar is a literal, not an anchor.
            self.assertTrue(matches_op(task, value='price$',
                                       regex=r'price\$'))
            self.assertFalse(matches_op(task, value='priceX',
                                        regex=r'price\$'))

    def test_matches_operator_empty_regex(self):
        """An empty pattern is valid and must not raise."""
        matches_op = inspection_rules.operators.MatchesOperator()
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.assertTrue(matches_op(task, value='', regex=''))
            self.assertFalse(matches_op(task, value='x', regex=''))

    def test_multiple_first_uses_first_iteration_only(self):
        """'first' is the first iteration's result, not 'any' iteration's."""
        # The first item does not match, a later one does. 'first' must
        # report the first iteration's result, otherwise it is just 'any'.
        condition = {
            'op': 'contains',
            'args': {'value': '{item}', 'regex': '4'},
            'loop': ['value5', 'test4'],
            'multiple': 'first',
        }
        op = inspection_rules.operators.ContainsOperator()
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.assertFalse(op.check_with_loop(
                task, condition, self.inventory, self.plugin_data))

            # Ordering reversed, the first iteration matches.
            condition['loop'] = ['test4', 'value5']
            self.assertTrue(op.check_with_loop(
                task, condition, self.inventory, self.plugin_data))

            # 'any' still reports a match regardless of position.
            condition['loop'] = ['value5', 'test4']
            condition['multiple'] = 'any'
            self.assertTrue(op.check_with_loop(
                task, condition, self.inventory, self.plugin_data))

    def test_oneofoperator_edge_cases(self):
        """Test OneOfOperator with edge cases."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            op = inspection_rules.operators.OneOfOperator()

            self.assertFalse(op(task, value='test', values=[]))
            self.assertFalse(op(task, value=None, values=['a', 'b']))
            self.assertTrue(op(task, value='a', values=['a', 'b']))

    def test_is_true_false_operators_edge_cases(self):
        """Test IsTrueOperator and IsFalseOperator."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            true_op = inspection_rules.operators.IsTrueOperator()
            false_op = inspection_rules.operators.IsFalseOperator()

            self.assertTrue(true_op(task, value='yes'))
            self.assertTrue(true_op(task, value='TRUE'))
            self.assertFalse(true_op(task, value='no'))

            self.assertTrue(false_op(task, value='no'))
            self.assertTrue(false_op(task, value='FALSE'))
            self.assertFalse(false_op(task, value='yes'))

            self.assertTrue(true_op(task, value=1))
            self.assertTrue(true_op(task, value=0.1))
            self.assertFalse(true_op(task, value=0))

            self.assertTrue(false_op(task, value=0))
            self.assertFalse(false_op(task, value=1))

            self.assertFalse(true_op(task, value=None))
            self.assertTrue(false_op(task, value=None))

            self.assertFalse(true_op(task, value={}))
            self.assertFalse(true_op(task, value=[]))

    def test_operator_with_loop(self):
        """Test operator check_with_loop method."""
        eq_condition = {
            'op': 'eq',
            'args': {'values': [1, '{item}']},
            'loop': [1, 2, 3, 4],
            'multiple': 'any'
        }

        contains_condition = {
            'op': 'contains',
            'args': {'value': '{item}', 'regex': '4'},
            'loop': ['test4', 'value5', 'string6'],
            'multiple': 'any'
        }

        oneof_condition = {
            'op': 'one-of',
            'args': {'value': '{inventory[cpu][architecture]}',
                     'values': ['{item}']},
            'loop': ['x86_64', 'aarch64', 'ppc64le'],
            'multiple': 'any'
        }

        with task_manager.acquire(self.context, self.node.uuid) as task:
            eq_op = inspection_rules.operators.EqOperator()
            contains_op = inspection_rules.operators.ContainsOperator()
            oneof_op = inspection_rules.operators.OneOfOperator()

            # 'any' multiple (should return True)
            self.assertTrue(eq_op.check_with_loop(
                task, eq_condition, self.inventory, self.plugin_data))
            self.assertTrue(contains_op.check_with_loop(
                task, contains_condition, self.inventory, self.plugin_data))
            self.assertTrue(oneof_op.check_with_loop(
                task, oneof_condition, self.inventory, self.plugin_data))

            # 'all' multiple (should return False)
            eq_condition['multiple'] = 'all'
            contains_condition['multiple'] = 'all'
            oneof_condition['multiple'] = 'all'

            self.assertFalse(eq_op.check_with_loop(
                task, eq_condition, self.inventory, self.plugin_data))
            self.assertFalse(contains_op.check_with_loop(
                task, contains_condition, self.inventory, self.plugin_data))
            self.assertFalse(oneof_op.check_with_loop(
                task, oneof_condition, self.inventory, self.plugin_data))

            # 'first' multiple (should return True)
            eq_condition['multiple'] = 'first'
            contains_condition['multiple'] = 'first'
            oneof_condition['multiple'] = 'first'

            self.assertTrue(eq_op.check_with_loop(
                task, eq_condition, self.inventory, self.plugin_data))
            self.assertTrue(contains_op.check_with_loop(
                task, contains_condition, self.inventory, self.plugin_data))
            self.assertTrue(oneof_op.check_with_loop(
                task, oneof_condition, self.inventory, self.plugin_data))

            # 'last' multiple (should return False for eq, True for others)
            eq_condition['multiple'] = 'last'
            contains_condition['multiple'] = 'last'
            oneof_condition['multiple'] = 'last'

            self.assertFalse(eq_op.check_with_loop(task, eq_condition,
                                                   self.inventory,
                                                   self.plugin_data))
            self.assertFalse(contains_op.check_with_loop(
                task, contains_condition, self.inventory, self.plugin_data))
            # This should be False since 'ppc64le' doesn't match 'x86_64'
            self.assertFalse(oneof_op.check_with_loop(
                task, oneof_condition, self.inventory, self.plugin_data))

    def test_simple_operator_interpolates_values(self):
        """SimpleOperator values are interpolated outside of a loop."""
        eq_op = inspection_rules.operators.EqOperator()
        with task_manager.acquire(self.context, self.node.uuid) as task:
            # node.driver is 'fake-hardware' in the test node; the reference
            # must be interpolated before comparison, not compared literally.
            matching = {
                'op': 'eq',
                'args': {'values': ['{node.driver}', 'fake-hardware']},
            }
            self.assertTrue(eq_op.check_condition(
                task, matching, self.inventory, self.plugin_data))

            not_matching = {
                'op': 'eq',
                'args': {'values': ['{node.driver}', 'other']},
            }
            self.assertFalse(eq_op.check_condition(
                task, not_matching, self.inventory, self.plugin_data))

    @mock.patch.object(base.versionutils, 'report_deprecated_feature',
                       autospec=True)
    def test_list_style_args_deprecated(self, mock_deprecated):
        """List-style args still evaluate but emit a deprecation warning."""
        contains_op = inspection_rules.operators.ContainsOperator()
        with task_manager.acquire(self.context, self.node.uuid) as task:
            # List (positional) form: deprecated, but still works.
            self.assertTrue(contains_op.check_condition(
                task, {'op': 'contains', 'args': ['testvalue', 'test']},
                self.inventory, self.plugin_data))
            mock_deprecated.assert_called_once()

            # Dict (kwargs) form: no deprecation warning.
            mock_deprecated.reset_mock()
            self.assertTrue(contains_op.check_condition(
                task,
                {'op': 'contains',
                 'args': {'value': 'testvalue', 'regex': 'test'}},
                self.inventory, self.plugin_data))
            mock_deprecated.assert_not_called()

    def test_rule_operators(self):
        """Test all inspection_rules.operators with True and False cases."""
        operator_tests = {
            inspection_rules.operators.EqOperator: [
                {'values': [5, 5]},
                {'values': [5, 10]}
            ],
            inspection_rules.operators.NeOperator: [
                {'values': [5, 10]},
                {'values': [5, 5]}
            ],
            inspection_rules.operators.LtOperator: [
                {'values': [5, 10]},
                {'values': [10, 5]}
            ],
            inspection_rules.operators.LeOperator: [
                {'values': [5, 10]},
                {'values': [10, 5]}
            ],
            inspection_rules.operators.GtOperator: [
                {'values': [10, 5]},
                {'values': [5, 10]}
            ],
            inspection_rules.operators.GeOperator: [
                {'values': [10, 5]},
                {'values': [5, 10]}
            ],
            inspection_rules.operators.EmptyOperator: [
                {'value': ''},
                {'value': 'not empty'}
            ],
            inspection_rules.operators.NetOperator: [
                {'address': '192.168.1.5', 'subnet': '192.168.1.0/24'},
                {'address': '10.0.0.1', 'subnet': '192.168.1.0/24'}
            ],
            inspection_rules.operators.MatchesOperator: [
                {'value': 'abc123', 'regex': r'abc\d+'},
                {'value': 'xyz123', 'regex': r'abc\d+'}
            ],
            inspection_rules.operators.ContainsOperator: [
                {'value': 'test-abc123-end', 'regex': r'abc\d+'},
                {'value': 'test-xyz-end', 'regex': r'abc\d+'}
            ],
            inspection_rules.operators.OneOfOperator: [
                {'value': 'b', 'values': ['a', 'b', 'c']},
                {'value': 'z', 'values': ['a', 'b', 'c']}
            ],
            inspection_rules.operators.IsNoneOperator: [
                {'value': None},
                {'value': 'something'}
            ],
            inspection_rules.operators.IsTrueOperator: [
                {'value': True},
                {'value': False}
            ],
            inspection_rules.operators.IsFalseOperator: [
                {'value': False},
                {'value': True}
            ]
        }

        with task_manager.acquire(self.context, self.node.uuid) as task:
            for op_class, test_cases in operator_tests.items():
                op = op_class()
                result = op(task, **test_cases[0])
                self.assertTrue(result)

                result = op(task, **test_cases[1])
                self.assertFalse(result)

    def test_is_empty_with_missing_field(self):
        """Test is-empty condition with missing field in inventory."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            condition = {
                'op': 'is-empty',
                'args': {'value': '{inventory[i.do.not.exist]}'}
            }

            op = inspection_rules.operators.EmptyOperator()
            result = op.check_condition(task, condition, self.inventory,
                                        self.plugin_data)
            self.assertTrue(result)

            condition2 = {
                'op': 'is-empty',
                'args': {'value': '{inventory[bmc_address]}'}
            }
            result2 = op.check_condition(task, condition2, self.inventory,
                                         self.plugin_data)
            self.assertFalse(result2)

            test_inventory = self.inventory.copy()
            test_inventory['empty_field'] = ''
            condition3 = {
                'op': 'is-empty',
                'args': {'value': '{inventory[empty_field]}'}
            }
            result3 = op.check_condition(task, condition3, test_inventory,
                                         self.plugin_data)
            self.assertTrue(result3)

    def test_is_empty_with_unreachable_field(self):
        """A field whose parent is null or not a container is empty."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            op = inspection_rules.operators.EmptyOperator()
            for parent in (None, 'not-a-dict', []):
                test_inventory = dict(self.inventory, chassis=parent)
                for condition_op, expected in (('is-empty', True),
                                               ('!is-empty', False)):
                    condition = {
                        'op': condition_op,
                        'args': {
                            'value': '{inventory[chassis][mac_address]}'},
                    }
                    result = op.check_condition(task, condition,
                                                test_inventory,
                                                self.plugin_data)
                    self.assertEqual(expected, result,
                                     '%s with chassis=%r'
                                     % (condition_op, parent))

    def test_inverted_is_empty_with_missing_field(self):
        """!is-empty is false for a field missing from the inventory."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            condition = {
                'op': '!is-empty',
                'args': {'value': '{inventory[i.do.not.exist]}'}
            }
            op = inspection_rules.operators.EmptyOperator()
            self.assertFalse(op.check_condition(task, condition,
                                                self.inventory,
                                                self.plugin_data))


class TestActions(TestInspectionRules):
    """Test inspection rule actions"""
    def setUp(self):
        super(TestActions, self).setUp()

    @mock.patch.object(inspection_rules.actions.LOG, 'info', autospec=True)
    def test_log_action(self, mock_log):
        with task_manager.acquire(self.context, self.node.uuid) as task:
            action = inspection_rules.actions.LogAction()
            test_msg = "Test log message"
            action(task, msg=test_msg)
            mock_log.assert_called_once_with(test_msg)

    def test_fail_action(self):
        with task_manager.acquire(self.context, self.node.uuid) as task:
            action = inspection_rules.actions.FailAction()
            error_msg = "Test failure"
            self.assertRaises(exception.HardwareInspectionFailure,
                              action, task, msg=error_msg)

    def test_action_path_dot_slash_notation(self):
        with task_manager.acquire(self.context, self.node.uuid) as task:
            action = inspection_rules.actions.SetAttributeAction()

            # slash notation
            action(
                task, path='driver_info/new', value={'new_key': 'test_value'})

            # dot notation
            action(task, path='driver_info.next.nested.deeper',
                   value={'next_key': 'test_value'})

            self.assertEqual(
                {'new_key': 'test_value'}, task.node.driver_info['new'])
            self.assertEqual(
                {'nested': {'deeper': {'next_key': 'test_value'}}},
                task.node.driver_info['next'])

    def test_set_attribute_action(self):
        """Test SetAttributeAction sets node attribute."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            action = inspection_rules.actions.SetAttributeAction()

            action(
                task, path='driver_info/new', value={'new_key': 'test_value'})

            self.assertEqual(
                {'new_key': 'test_value'}, task.node.driver_info['new'])

    def test_extend_attribute_action(self):
        """Test ExtendAttributeAction extends a list attribute."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            action = inspection_rules.actions.ExtendAttributeAction()
            task.node.tags = ['existing']
            action(task, path='tags', value='new_tag')
            self.assertEqual(['existing', 'new_tag'], task.node.tags)

    def test_del_attribute_action(self):
        """Test DelAttributeAction deletes a node attribute."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            # Set up a value to delete
            task.node.extra = {'to_delete': 'value'}
            action = inspection_rules.actions.DelAttributeAction()
            action(task, path='extra/to_delete')
            self.assertEqual({}, task.node.extra)

    @mock.patch.object(inspection_rules.actions.objects.Trait, 'create',
                       autospec=True)
    def test_add_trait_action(self, mock_create):
        """Test AddTraitAction adds a node trait."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            action = inspection_rules.actions.AddTraitAction()
            trait_name = 'CUSTOM_AWESOME_TRAIT'
            action(task, name=trait_name)
            mock_create.assert_called_once()
            trait = mock_create.call_args[0][0]
            self.assertEqual(trait_name, trait.trait)

    @mock.patch.object(inspection_rules.actions.objects.Trait, 'destroy',
                       autospec=True)
    def test_remove_trait_action(self, mock_destroy):
        """Test RemoveTraitAction removes a node trait."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            action = inspection_rules.actions.RemoveTraitAction()
            trait_name = 'CUSTOM_AWESOME_TRAIT'
            action(task, name=trait_name)
            mock_destroy.assert_called_once_with(
                task.context, node_id=task.node.id, trait=trait_name)

    @mock.patch.object(inspection_rules.actions.driver_utils,
                       'add_node_capability', autospec=True)
    def test_set_capability_action(self, mock_add):
        """Test SetCapabilityAction sets a node capability."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            action = inspection_rules.actions.SetCapabilityAction()
            action(task, name='boot_mode', value='uefi')
            mock_add.assert_called_once_with(task, 'boot_mode', 'uefi')

    def test_unset_capability_action(self):
        """Test UnsetCapabilityAction removes a node capability."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            task.node.properties = {
                'capabilities': 'boot_mode:uefi,other:value'}
            action = inspection_rules.actions.UnsetCapabilityAction()
            action(task, name='boot_mode')
            self.assertEqual('other:value',
                             task.node.properties['capabilities'])

    def test_set_port_attribute_action(self):
        """Test SetPortAttributeAction sets a port attribute."""
        fake_port = mock.Mock()
        fake_port.uuid = uuidutils.generate_uuid()

        with task_manager.acquire(self.context, self.node.uuid) as task:
            task.ports = [fake_port]
            action = inspection_rules.actions.SetPortAttributeAction()
            action(task, port_id=fake_port.uuid, path='extra',
                   value='test_value')
            setattr(fake_port, 'extra', 'test_value')
            fake_port.save.assert_called_once()

    def test_extend_port_attribute_action(self):
        """Test ExtendPortAttributeAction extends a port attribute list."""
        fake_port = mock.Mock()
        fake_port.uuid = uuidutils.generate_uuid()
        fake_port.tags = ['existing']

        with task_manager.acquire(self.context, self.node.uuid) as task:
            task.ports = [fake_port]
            action = inspection_rules.actions.ExtendPortAttributeAction()
            action(task, port_id=fake_port.uuid, path='tags', value='new_tag')
            setattr(fake_port, 'tags', ['existing', 'new_tag'])
            fake_port.save.assert_called_once()

    def test_del_port_attribute_action(self):
        """Test DelPortAttributeAction deletes a port attribute."""
        fake_port = mock.Mock()
        fake_port.uuid = uuidutils.generate_uuid()
        fake_port.extra = {'to_delete': 'value'}

        with task_manager.acquire(self.context, self.node.uuid) as task:
            task.ports = [fake_port]
            action = inspection_rules.actions.DelPortAttributeAction()
            action(task, port_id=fake_port.uuid, path='extra/to_delete')
            fake_port.save.assert_called_once()

    def test_set_plugin_data_action(self):
        """Test SetPluginDataAction sets plugin data."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            plugin_data = {'existing': 'data'}
            action = inspection_rules.actions.SetPluginDataAction()
            action(task, path='test_key', value='test_value',
                   plugin_data=plugin_data)
            expected = {'existing': 'data', 'test_key': 'test_value'}
            self.assertEqual(expected, plugin_data)

    def test_extend_plugin_data_action(self):
        """Test ExtendPluginDataAction extends a plugin data list."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            plugin_data = {'test_list': ['item1']}
            action = inspection_rules.actions.ExtendPluginDataAction()
            action(task, path='test_list', value='item2',
                   plugin_data=plugin_data)
            expected = {'test_list': ['item1', 'item2']}
            self.assertEqual(expected, plugin_data)

    def test_unset_plugin_data_action(self):
        """Test UnsetPluginDataAction removes plugin data."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            plugin_data = {'to_remove': 'value', 'keep': 'value'}
            action = inspection_rules.actions.UnsetPluginDataAction()
            action(task, path='to_remove', plugin_data=plugin_data)
            self.assertEqual({'keep': 'value'}, plugin_data)

    def test_action_error_cases(self):
        """Test that actions properly handle error cases."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            # SetAttributeAction nested path on a non-dict
            set_attr = inspection_rules.actions.SetAttributeAction()
            task.node.driver = 'fake-hardware'
            self.assertRaises(
                exception.RuleActionExecutionFailure,
                set_attr, task, path='driver.some_key', value='test'
            )

            # ExtendAttributeAction non-list attribute
            task.node.driver = 'fake-hardware'
            extend_attr = inspection_rules.actions.ExtendAttributeAction()
            self.assertRaises(
                exception.RuleActionExecutionFailure,
                extend_attr, task, path='driver', value='new_item'
            )

            # DelAttributeAction nested path on a non-dict
            del_attr = inspection_rules.actions.DelAttributeAction()
            task.node.driver = 'fake-hardware'
            self.assertRaises(
                exception.RuleActionExecutionFailure,
                del_attr, task, path='driver.nonexistent_key'
            )

            # SetPortAttributeAction non-existent port
            set_port = inspection_rules.actions.SetPortAttributeAction()
            fake_port_id = uuidutils.generate_uuid()
            self.assertRaises(
                exception.PortNotFound,
                set_port, task, port_id=fake_port_id, path='extra',
                value='test'
            )

            # LogAction with invalid log level
            log_action = inspection_rules.actions.LogAction()
            self.assertRaises(
                exception.InspectionRuleExecutionFailure,
                log_action, task, msg='test message', level='invalid_level'
            )

    def test_action_with_list_loop(self):
        """Test action execute_with_loop method."""
        list_loop_data = {
            'op': 'set-attribute',
            'args': {'path': '{item[path]}', 'value': '{item[value]}'},
            'loop': [
                {'path': 'driver_info/ipmi_username', 'value': 'cidadmin'},
                {'path': 'driver_info/ipmi_password', 'value': 'cidpassword'},
                {
                    'path': 'driver_info/ipmi_address',
                    'value': '{inventory[bmc_address]}'
                }
            ]
        }

        with task_manager.acquire(self.context, self.node.uuid) as task:
            action = inspection_rules.actions.SetAttributeAction()
            action.execute_with_loop(task, list_loop_data, self.inventory,
                                     self.plugin_data)
            self.assertEqual('cidadmin',
                             task.node.driver_info['ipmi_username'])
            self.assertEqual('cidpassword',
                             task.node.driver_info['ipmi_password'])
            self.assertEqual('192.168.1.100',
                             task.node.driver_info['ipmi_address'])

    def test_action_with_dict_loop(self):
        """Test action execute_with_loop method."""
        dict_loop_data = {
            'op': 'set-attribute',
            'args': {'path': '{item[path]}', 'value': '{item[value]}'},
            'loop': {
                'path': 'driver_info/ipmi_address',
                'value': '{inventory[bmc_address]}'
            }
        }

        with task_manager.acquire(self.context, self.node.uuid) as task:
            action = inspection_rules.actions.SetAttributeAction()
            action.execute_with_loop(task, dict_loop_data, self.inventory,
                                     self.plugin_data)

            self.assertEqual('192.168.1.100',
                             task.node.driver_info['ipmi_address'])

    @mock.patch(
        'ironic.common.image_service._build_webserver_session',
        autospec=True)
    def test_call_api_hook_action_success(self, mock_build):
        """Test CallAPIHookAction successfully calls an API."""
        mock_session = mock.MagicMock()
        mock_build.return_value = mock_session
        mock_response = mock.Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_session.get.return_value = mock_response

        with task_manager.acquire(self.context, self.node.uuid) as task:
            action = inspection_rules.actions.CallAPIHookAction()
            test_url = 'http://example.com/simple_hook'
            action(task, url=test_url)
            mock_build.assert_called_once()
            mock_session.mount.assert_any_call("http://", mock.ANY)
            mock_session.get.assert_called_once_with(
                test_url, timeout=5, verify=True)
            mock_response.raise_for_status.assert_called_once()


class TestShallowMask(TestInspectionRules):
    def setUp(self):
        super(TestShallowMask, self).setUp()

    def test_set_mask_enabled(self):
        """Test that set_mask_enabled properly toggles masking."""
        masked_dict = utils.ShallowMaskDict(
            self.test_data, sensitive_fields=self.sensitive_fields,
            mask_enabled=True)

        self.assertEqual('***', masked_dict['password'])

        masked_dict.set_mask_enabled(False)
        self.assertEqual('secret123', masked_dict['password'])

        masked_dict.set_mask_enabled(True)
        self.assertEqual('***', masked_dict['password'])

    def test_getitem_masked(self):
        """Test that __getitem__ masks sensitive fields."""
        masked_dict = utils.ShallowMaskDict(
            self.test_data, sensitive_fields=self.sensitive_fields,
            mask_enabled=True)

        self.assertEqual('***', masked_dict['password'])
        self.assertEqual('***', masked_dict['auth_token'])

        self.assertEqual('testuser', masked_dict['username'])

    def test_getitem_not_masked(self):
        """Test that __getitem__ doesn't mask when disabled."""
        masked_dict = utils.ShallowMaskDict(
            self.test_data, sensitive_fields=self.sensitive_fields,
            mask_enabled=False)

        self.assertEqual('secret123', masked_dict['password'])
        self.assertEqual('abc123token', masked_dict['auth_token'])

    def test_nested_dict_masking(self):
        """Test that nested dictionaries are properly masked."""
        masked_dict = utils.ShallowMaskDict(
            self.test_data, sensitive_fields=self.sensitive_fields,
            mask_enabled=True)

        nested = masked_dict['nested']
        self.assertIsInstance(nested, utils.ShallowMaskDict)
        self.assertEqual('***', nested['password'])

        self.assertEqual('value', nested['normal'])

    def test_list_masking(self):
        """Test that lists containing dictionaries are properly masked."""
        masked_dict = utils.ShallowMaskDict(
            self.test_data, sensitive_fields=self.sensitive_fields,
            mask_enabled=True)

        list_data = masked_dict['list_data']
        self.assertEqual('***', list_data[0]['password'])

        self.assertEqual('item1', list_data[0]['name'])
        self.assertEqual('value2', list_data[1]['normal'])

    def test_items_masked(self):
        """Test that items() method returns masked values."""
        masked_dict = utils.ShallowMaskDict(
            self.test_data, sensitive_fields=self.sensitive_fields,
            mask_enabled=True)

        items = dict(masked_dict.items())

        self.assertEqual('***', items['password'])
        self.assertEqual('***', items['auth_token'])
        self.assertEqual('***', items['nested']['password'])

    def test_values_masked(self):
        """Test that values() method masks sensitive values."""
        test_data = {'username': 'user', 'password': 'secret'}
        masked_dict = utils.ShallowMaskDict(
            test_data, sensitive_fields=self.sensitive_fields,
            mask_enabled=True)

        values = list(masked_dict.values())

        self.assertIn('user', values)
        self.assertIn('***', values)
        self.assertNotIn('secret', values)

    def test_get_method_masked(self):
        """Test that the get() method properly masks sensitive fields."""
        masked_dict = utils.ShallowMaskDict(
            self.test_data, sensitive_fields=self.sensitive_fields,
            mask_enabled=True)

        self.assertEqual('***', masked_dict.get('password'))
        self.assertEqual('testuser', masked_dict.get('username'))

        # Non-existent field should return default
        self.assertIsNone(masked_dict.get('nonexistent'))
        self.assertEqual('default', masked_dict.get('nonexistent', 'default'))

    def test_modifying_dict(self):
        """Test that modifications affect the original data."""
        original_data = {'username': 'user', 'data': [1, 2, 3]}
        masked_dict = utils.ShallowMaskDict(
            original_data, sensitive_fields=self.sensitive_fields,
            mask_enabled=True)

        masked_dict['new_key'] = 'new_value'
        masked_dict['data'].append(4)

        self.assertEqual('new_value', original_data['new_key'])
        self.assertEqual([1, 2, 3, 4], original_data['data'])


class TestInterpolation(TestInspectionRules):
    def setUp(self):
        super(TestInterpolation, self).setUp()

    def test_variable_interpolation(self):
        """Test variable interpolation."""
        loop_context = {
            'item': {
                'key': 'value',
                'nested': {'deep': 'nested_value'}
            }
        }

        with task_manager.acquire(self.context, self.node.uuid) as task:
            value = "{inventory[cpu][architecture]}"
            result = base.Base.interpolate_variables(
                value, task.node, self.inventory, self.plugin_data)
            self.assertEqual("x86_64", result)

            value = "{inventory[interfaces][0][mac_address]}"
            result = base.Base.interpolate_variables(
                value, task.node, self.inventory, self.plugin_data)
            self.assertEqual("2a:03:9c:53:4e:46", result)

            value = "{plugin_data[plugin]}"
            result = base.Base.interpolate_variables(
                value, task.node, self.inventory, self.plugin_data)
            self.assertEqual("data", result)

            value = "{node.driver}"
            result = base.Base.interpolate_variables(
                value, task.node, self.inventory, self.plugin_data)
            self.assertEqual("fake-hardware", result)

            value = "{item}"
            result = base.Base.interpolate_variables(
                value, task.node, self.inventory,
                self.plugin_data, loop_context)

            self.assertEqual(
                "{'key': 'value', 'nested': {'deep': 'nested_value'}}",
                result)

            value = "{item[key]}"
            result = base.Base.interpolate_variables(
                value, task.node, self.inventory,
                self.plugin_data, loop_context)
            self.assertEqual("value", result)

            value = "{item[nested][deep]}"
            result = base.Base.interpolate_variables(
                value, task.node, self.inventory,
                self.plugin_data, loop_context)
            self.assertEqual("nested_value", result)

            value = "CPU: {inventory[cpu][count]}, Item: {item[key]}"
            result = base.Base.interpolate_variables(
                value, task.node, self.inventory,
                self.plugin_data, loop_context)
            self.assertEqual("CPU: 4, Item: value", result)

            dict_value = {
                "normal_key": "normal_value",
                "interpolated_key": "{inventory[cpu][architecture]}",
                "nested": {
                    "item_key": "{item[key]}",
                    "inventory_key": "{inventory[bmc_address]}"
                }
            }
            result = base.Base.interpolate_variables(
                dict_value, task.node, self.inventory,
                self.plugin_data, loop_context)
            self.assertEqual({
                "normal_key": "normal_value",
                "interpolated_key": "x86_64",
                "nested": {
                    "item_key": "value",
                    "inventory_key": "192.168.1.100"
                }
            }, result)

            list_value = [
                "normal_value",
                "{inventory[cpu][architecture]}",
                "{item[key]}",
                ["{inventory[bmc_address]}", "{item[nested][deep]}"]
            ]
            result = base.Base.interpolate_variables(
                list_value, task.node, self.inventory,
                self.plugin_data, loop_context)
            self.assertEqual([
                "normal_value",
                "x86_64",
                "value",
                ["192.168.1.100", "nested_value"]
            ], result)

            value = "{inventory[missing][key]}"
            result = base.Base.interpolate_variables(
                value, task.node, self.inventory, self.plugin_data)
            self.assertEqual(value, result)

            value = "{inventory[i.do.not.exist]}"
            result = base.Base.interpolate_variables(
                value, task.node, self.inventory, self.plugin_data,
                op='is-empty')
            self.assertIsNone(result)

            value = "{inventory[missing][key]}"
            result = base.Base.interpolate_variables(
                value, task.node, self.inventory, self.plugin_data, op='eq')
            self.assertEqual(value, result)

            value = "{inventory._data[bmc_password]}"
            result = base.Base.interpolate_variables(
                value, task.node,
                utils.ShallowMaskDict(self.inventory, self.sensitive_fields),
                self.plugin_data)
            self.assertEqual(value, result)

    def test_case_conversion(self):
        """!l and !u convert a replacement field to lower or upper case."""
        inventory = dict(self.inventory, chassis={'serial': 'Ab12Cd'})
        loop_context = {'item': 'MiXeD'}
        cases = [
            ('{inventory[interfaces][0][mac_address]!u}',
             '2A:03:9C:53:4E:46'),
            ('{inventory[chassis][serial]!l}', 'ab12cd'),
            ('{inventory[chassis][serial]!u}', 'AB12CD'),
            # Non-string values are converted to a string first.
            ('{inventory[cpu][count]!u}', '4'),
            # Conversions combine with a format spec.
            ('{inventory[chassis][serial]!l:>8}', '  ab12cd'),
            ('{item!l}-{item!u}', 'mixed-MIXED'),
            ('{node.driver!u}', 'FAKE-HARDWARE'),
            # The standard conversions still work.
            ('{inventory[chassis][serial]!r}', "'Ab12Cd'"),
        ]
        with task_manager.acquire(self.context, self.node.uuid) as task:
            for value, expected in cases:
                result = base.Base.interpolate_variables(
                    value, task.node, inventory, self.plugin_data,
                    loop_context)
                self.assertEqual(expected, result, value)

    @mock.patch.object(base.LOG, 'warning', autospec=True)
    def test_case_conversion_unknown(self, mock_warning):
        """An unknown conversion leaves the value unformatted."""
        with task_manager.acquire(self.context, self.node.uuid) as task:
            for value in ('{inventory[bmc_address]!z}',
                          '{inventory[bmc_address]!lower}'):
                result = base.Base.interpolate_variables(
                    value, task.node, self.inventory, self.plugin_data)
                self.assertEqual(value, result)
            self.assertEqual(2, mock_warning.call_count)

    def test_case_conversion_set_attribute(self):
        """A set-attribute action stores the converted value."""
        operation = {
            'op': 'set-attribute',
            'args': {
                'path': 'properties/chassis_mac',
                'value': '{inventory[interfaces][1][mac_address]!u}',
            },
        }
        with task_manager.acquire(self.context, self.node.uuid) as task:
            action = actions.SetAttributeAction()
            args = action._process_args(task, operation, self.inventory,
                                        self.plugin_data)
            action(task, **args)
            self.assertEqual('A2:67:C1:B8:C1:BD',
                             task.node.properties['chassis_mac'])

    @mock.patch.object(base.LOG, 'warning', autospec=True)
    def test_private_attribute_rejected(self, mock_warning):
        """Any private attribute in a field is rejected, wherever it is."""
        inventory = utils.ShallowMaskDict(
            dict(self.inventory, nested={'password': 'nested_secret'}),
            sensitive_fields=self.sensitive_fields)
        cases = [
            # After an item lookup.
            '{inventory[nested]._data[password]}',
            # After a public attribute.
            '{inventory.copy.__self__._data[bmc_password]}',
            # In a field nested in the format spec.
            '{inventory[bmc_address]:{inventory._data[bmc_password]}}',
        ]
        with task_manager.acquire(self.context, self.node.uuid) as task:
            for value in cases:
                result = base.Base.interpolate_variables(
                    value, task.node, inventory, self.plugin_data)
                self.assertEqual(value, result, value)
        self.assertEqual(len(cases), mock_warning.call_count)

    def test_private_item_key_allowed(self):
        """Only attributes are rejected, not item keys with underscores."""
        inventory = utils.ShallowMaskDict(
            dict(self.inventory, _vendor='acme'),
            sensitive_fields=self.sensitive_fields)
        with task_manager.acquire(self.context, self.node.uuid) as task:
            result = base.Base.interpolate_variables(
                '{inventory[_vendor]}', task.node, inventory,
                self.plugin_data)
        self.assertEqual('acme', result)


class TestValidation(TestInspectionRules):
    def test_unsupported_operator_rejected(self):
        """Unsupported operator (even inverted) must raise Invalid."""
        rule = {
            'actions': [{'op': 'noop', 'args': {}}],
            'conditions': [{'op': '!unknown', 'args': {}}]
        }

        self.assertRaises(exception.Invalid, validation.validate_rule, rule)

    def test_conditions_not_list_raises_invalid(self):
        rule = {
            'actions': [{'op': 'noop', 'args': {}}],
            'conditions': {'op': 'eq', 'args': [1, 1]}  # not a list
        }

        self.assertRaises(exception.Invalid, validation.validate_rule, rule)

    def test_missing_actions_key_raises_invalid(self):
        rule = {
            'conditions': [{'op': 'eq', 'args': [1, 1]}]
            # 'actions' is missing
        }

        self.assertRaises(exception.Invalid, validation.validate_rule, rule)
