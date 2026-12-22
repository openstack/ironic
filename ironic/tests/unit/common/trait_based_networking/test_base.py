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

import ironic.api.controllers.v1
import ironic.common.exception as exc
import ironic.common.trait_based_networking.base as tbn

from ironic.common import context
from ironic.tests import base
import ironic.tests.unit.common.trait_based_networking.utils as tbn_test_utils
from ironic.tests.unit.objects import utils as obj_utils

from ddt import data
from ddt import ddt
from ddt import named_data
from ddt import unpack

import itertools
import json
import os


def _named(enum_cls):
    return named_data(*((m.name, m) for m in enum_cls))

@ddt
class TraitBasedNetworkingBaseTestCase(base.TestCase):
    @_named(tbn.Variables)
    @unpack
    def test_all_variables_parse(self, variable):
        expr = tbn.FilterExpression.parse(f"{variable.value} == 'test'")
        self.assertEqual(expr._expression._variable, variable)

    @_named(tbn.Comparator)
    @unpack
    def test_all_comparators_parse(self, comparator):
        expr = tbn.FilterExpression.parse(
            f"port.address {comparator.value} 'test'")
        self.assertEqual(expr._expression._comparator, comparator)

    @_named(tbn.Operator)
    @unpack
    def test_all_operators_parse(self, operator):
        expr = tbn.FilterExpression.parse(
            f"port.address == 'test' {operator.value} port.is_port")
        self.assertEqual(expr._expression._operator, operator)

    def test_filter_expression_str_representation(self):
        exp = tbn.SingleExpression(
            tbn.Variables.PORT_ADDRESS, tbn.Comparator.EQUALITY, "test"
        )
        self.assertEqual("port.address == 'test'", str(exp))

    def test_filter_object_missing_attribute_doesnt_match(self):
        exp = tbn.SingleExpression(
            tbn.Variables.PORT_ADDRESS, tbn.Comparator.EQUALITY, "test"
        )

        obj = tbn.Port.from_ironic_port(
            tbn_test_utils.FauxPortLikeObject(address=None))
        net = tbn_test_utils.FauxNetwork()
        self.assertFalse(exp.eval(obj, net, tbn_test_utils.FauxVif()))

    def test_portgroup_from_ironic_portgroup(self):
        # Use a real Portgroup object, which has no vendor field.
        ironic_pg = obj_utils.get_test_portgroup(
            context.get_admin_context(), id=5, category="cat",
            physical_network="physnet1")
        pg = tbn.Portgroup.from_ironic_portgroup(ironic_pg)

        self.assertEqual(5, pg.id)
        self.assertEqual(ironic_pg.uuid, pg.uuid)
        self.assertEqual(ironic_pg.address, pg.address)
        self.assertEqual("cat", pg.category)
        self.assertEqual("physnet1", pg.physical_network)
        self.assertIsNone(pg.vendor)
        self.assertFalse(pg.dynamic_portgroup)

    def test_filter_port_vendor_on_portgroup_doesnt_match(self):
        exp = tbn.SingleExpression(
            tbn.Variables.PORT_VENDOR, tbn.Comparator.EQUALITY, "clover"
        )
        ironic_pg = obj_utils.get_test_portgroup(
            context.get_admin_context(), id=5)
        pg = tbn.Portgroup.from_ironic_portgroup(ironic_pg)
        net = tbn_test_utils.FauxNetwork()
        self.assertFalse(exp.eval(pg, net, tbn_test_utils.FauxVif()))

    def test_filter_comparator_eval_unset_variable_never_matches(self):
        ironic_pg = obj_utils.get_test_portgroup(
            context.get_admin_context(), id=5)
        pg = tbn.Portgroup.from_ironic_portgroup(ironic_pg)
        port = tbn.Port.from_ironic_port(
            tbn_test_utils.FauxPortLikeObject(category=None))
        net = tbn_test_utils.FauxNetwork()

        for comparator in tbn.Comparator:
            exp = tbn.SingleExpression(
                tbn.Variables.PORT_VENDOR, comparator, "clover")
            self.assertFalse(exp.eval(pg, net, tbn_test_utils.FauxVif()),
                             str(comparator))

            exp = tbn.SingleExpression(
                tbn.Variables.PORT_CATEGORY, comparator, "cat")
            self.assertFalse(exp.eval(port, net, tbn_test_utils.FauxVif()),
                             str(comparator))

    def test_filter_comparator_eval_equality(self):
        exp = tbn.SingleExpression(
            tbn.Variables.PORT_ADDRESS, tbn.Comparator.EQUALITY, "test"
        )

        obj = tbn.Port.from_ironic_port(tbn_test_utils.FauxPortLikeObject())
        net = tbn_test_utils.FauxNetwork()
        self.assertTrue(exp.eval(obj, net, tbn_test_utils.FauxVif()))

        obj = tbn.Port.from_ironic_port(
            tbn_test_utils.FauxPortLikeObject(address="bad")
        )
        self.assertFalse(exp.eval(obj, net, tbn_test_utils.FauxVif()))

    def test_filter_comparator_eval_inequality(self):
        exp = tbn.SingleExpression(
            tbn.Variables.PORT_ADDRESS, tbn.Comparator.INEQUALITY, "test"
        )

        obj = tbn.Port.from_ironic_port(tbn_test_utils.FauxPortLikeObject())
        net = tbn_test_utils.FauxNetwork()
        self.assertFalse(exp.eval(obj, net, tbn_test_utils.FauxVif()))

        obj = tbn.Port.from_ironic_port(
            tbn_test_utils.FauxPortLikeObject(address="bad")
        )
        self.assertTrue(exp.eval(obj, net, tbn_test_utils.FauxVif()))

    def test_filter_comparator_eval_greater_than_or_equal(self):
        exp = tbn.SingleExpression(
            tbn.Variables.PORT_CATEGORY, tbn.Comparator.GT_OR_EQ, "test"
        )

        obj = tbn.Port.from_ironic_port(
            tbn_test_utils.FauxPortLikeObject(category="test2")
        )
        net = tbn_test_utils.FauxNetwork()
        self.assertTrue(exp.eval(obj, net, tbn_test_utils.FauxVif()))

        obj = tbn.Port.from_ironic_port(
            tbn_test_utils.FauxPortLikeObject(category="test")
        )
        self.assertTrue(exp.eval(obj, net, tbn_test_utils.FauxVif()))

        obj = tbn.Port.from_ironic_port(
            tbn_test_utils.FauxPortLikeObject(category="abcd")
        )
        self.assertFalse(exp.eval(obj, net, tbn_test_utils.FauxVif()))

    def test_filter_comparator_eval_greater_than(self):
        exp = tbn.SingleExpression(
            tbn.Variables.PORT_CATEGORY, tbn.Comparator.GT, "test"
        )

        obj = tbn.Port.from_ironic_port(
            tbn_test_utils.FauxPortLikeObject(category="test2")
        )
        net = tbn_test_utils.FauxNetwork()
        self.assertTrue(exp.eval(obj, net, tbn_test_utils.FauxVif()))

        obj = tbn.Port.from_ironic_port(
            tbn_test_utils.FauxPortLikeObject(category="test")
        )
        self.assertFalse(exp.eval(obj, net, tbn_test_utils.FauxVif()))

        obj = tbn.Port.from_ironic_port(
            tbn_test_utils.FauxPortLikeObject(category="abcd")
        )
        self.assertFalse(exp.eval(obj, net, tbn_test_utils.FauxVif()))

    def test_filter_comparator_eval_less_than_or_equal(self):
        exp = tbn.SingleExpression(
            tbn.Variables.NETWORK_NAME, tbn.Comparator.LT_OR_EQ, "test"
        )
        port = tbn.Port.from_ironic_port(
            tbn_test_utils.FauxPortLikeObject()
        )

        net = tbn.Network("fake_id", "test2", frozenset())
        self.assertFalse(exp.eval(port, net, tbn_test_utils.FauxVif()))

        net = tbn.Network("fake_id", "test", frozenset())
        self.assertTrue(exp.eval(port, net, tbn_test_utils.FauxVif()))

        net = tbn.Network("fake_id", "abcd", frozenset())
        self.assertTrue(exp.eval(port, net, tbn_test_utils.FauxVif()))

    def test_filter_comparator_eval_less_than(self):
        exp = tbn.SingleExpression(
            tbn.Variables.NETWORK_NAME, tbn.Comparator.LT, "test"
        )
        port = tbn.Port.from_ironic_port(
            tbn_test_utils.FauxPortLikeObject()
        )

        net = tbn.Network("fake_id", "test2", frozenset())
        self.assertFalse(exp.eval(port, net, tbn_test_utils.FauxVif()))

        net = tbn.Network("fake_id", "test", frozenset())
        self.assertFalse(exp.eval(port, net, tbn_test_utils.FauxVif()))

        net = tbn.Network("fake_id", "abcd", frozenset())
        self.assertTrue(exp.eval(port, net, tbn_test_utils.FauxVif()))

    def test_filter_comparator_eval_prefix_match(self):
        exp = tbn.SingleExpression(
            tbn.Variables.PORT_VENDOR, tbn.Comparator.PREFIX_MATCH, "some"
        )
        net = tbn_test_utils.FauxNetwork()

        obj = tbn.Port.from_ironic_port(
            tbn_test_utils.FauxPortLikeObject(vendor="some_vendor")
        )
        self.assertTrue(exp.eval(obj, net, tbn_test_utils.FauxVif()))

        obj = tbn.Port.from_ironic_port(
            tbn_test_utils.FauxPortLikeObject(vendor="another_vendor")
        )
        self.assertFalse(exp.eval(obj, net, tbn_test_utils.FauxVif()))

    def test_filter_comparator_eval_prefix_match_bad_variable_type(self):
        exp = tbn.SingleExpression(
            tbn.Variables.PORT_IS_PORT, tbn.Comparator.PREFIX_MATCH, "some"
        )
        net = tbn_test_utils.FauxNetwork()

        obj = tbn.Port.from_ironic_port(tbn_test_utils.FauxPortLikeObject())
        self.assertTrue(obj.is_port())
        self.assertRaises(exc.TraitBasedNetworkingException,
                          exp.eval, obj, net, tbn_test_utils.FauxVif())

    def test_filter_comparator_eval_equality_network_tags(self):
        exp = tbn.SingleExpression(
            tbn.Variables.NETWORK_TAGS, tbn.Comparator.EQUALITY, "storage"
        )
        port = tbn.Port.from_ironic_port(tbn_test_utils.FauxPortLikeObject())

        net = tbn.Network("fake_id", "test", frozenset({"storage", "other"}))
        self.assertTrue(exp.eval(port, net, tbn_test_utils.FauxVif()))

        net = tbn.Network("fake_id", "test", frozenset({"other"}))
        self.assertFalse(exp.eval(port, net, tbn_test_utils.FauxVif()))

    def test_filter_comparator_eval_inequality_network_tags(self):
        exp = tbn.SingleExpression(
            tbn.Variables.NETWORK_TAGS, tbn.Comparator.INEQUALITY, "storage"
        )
        port = tbn.Port.from_ironic_port(tbn_test_utils.FauxPortLikeObject())

        net = tbn.Network("fake_id", "test", frozenset({"storage"}))
        self.assertFalse(exp.eval(port, net, tbn_test_utils.FauxVif()))

        net = tbn.Network("fake_id", "test", frozenset({"other"}))
        self.assertTrue(exp.eval(port, net, tbn_test_utils.FauxVif()))

    def test_filter_comparator_eval_prefix_match_network_tags(self):
        exp = tbn.SingleExpression(
            tbn.Variables.NETWORK_TAGS, tbn.Comparator.PREFIX_MATCH, "stor"
        )
        port = tbn.Port.from_ironic_port(tbn_test_utils.FauxPortLikeObject())

        net = tbn.Network("fake_id", "test", frozenset({"storage"}))
        self.assertTrue(exp.eval(port, net, tbn_test_utils.FauxVif()))

        net = tbn.Network("fake_id", "test", frozenset({"other"}))
        self.assertFalse(exp.eval(port, net, tbn_test_utils.FauxVif()))

    def test_filter_comparator_eval_network_tags_ordering_unsupported(self):
        exp = tbn.SingleExpression(
            tbn.Variables.NETWORK_TAGS, tbn.Comparator.GT, "storage"
        )
        port = tbn.Port.from_ironic_port(tbn_test_utils.FauxPortLikeObject())
        net = tbn.Network("fake_id", "test", frozenset({"storage"}))

        self.assertRaises(exc.TBNComparatorCollectionTypeMismatch,
                          exp.eval, port, net, tbn_test_utils.FauxVif())

    def test_network_from_vif_info_defaults_tags_to_empty_frozenset(self):
        net = tbn.Network.from_vif_info({'id': 'fake_id'})
        self.assertEqual(frozenset(), net.tags)

    def test_vif_from_vif_info_defaults_tags_to_empty_frozenset(self):
        vif = tbn.Vif.from_vif_info({'id': 'fake_id'})
        self.assertEqual(frozenset(), vif.tags)

    def test_network_and_vif_from_vif_info(self):
        vif_info = {
            'id': 'port_id', 'name': 'port_name', 'tags': ['a', 'b'],
            'network_id': 'net_id', 'network_name': 'net_name',
            'network_tags': ['c']}
        self.assertEqual(
            tbn.Vif('port_id', 'port_name', frozenset({'a', 'b'})),
            tbn.Vif.from_vif_info(vif_info))
        self.assertEqual(
            tbn.Network('net_id', 'net_name', frozenset({'c'})),
            tbn.Network.from_vif_info(vif_info))

    def _eval(self, expr, vif, network=None):
        # Network tags differ from vif tags to prove the right one is used.
        network = network or tbn.Network("net_id", "net_name",
                                         frozenset({"net_tag"}))
        port = tbn.Port.from_ironic_port(tbn_test_utils.FauxPortLikeObject())
        return tbn.FilterExpression.parse(expr).eval(port, network, vif)

    def test_filter_vif_tags_equality(self):
        expr = "vif.tags == 'storage'"
        self.assertTrue(self._eval(
            expr, tbn.Vif('v', tags=frozenset({'storage'}))))
        self.assertFalse(self._eval(expr, tbn.Vif('v')))
        # Network tags are not consulted.
        self.assertFalse(self._eval(
            expr, tbn.Vif('v'),
            tbn.Network("n", "n", frozenset({'storage'}))))

    def test_filter_vif_tags_inequality_and_prefix(self):
        vif = tbn.Vif('v', tags=frozenset({'storage'}))
        for expr, expected in (("vif.tags != 'other'", True),
                               ("vif.tags != 'storage'", False),
                               ("vif.tags =~ 'stor'", True),
                               ("vif.tags =~ 'x'", False)):
            self.assertEqual(expected, self._eval(expr, vif), expr)

    def test_filter_vif_tags_ordering_unsupported(self):
        self.assertRaises(exc.TBNComparatorCollectionTypeMismatch,
                          self._eval, "vif.tags > 'a'", tbn.Vif('v'))

    def test_filter_vif_id_and_name(self):
        vif = tbn.Vif('abc-123', 'mgmt0')
        for expr, expected in (
                ("vif.id == 'abc-123'", True),
                ("vif.id != 'abc-123'", False),
                ("vif.id =~ 'abc'", True),
                ("vif.name == 'mgmt0'", True),
                ("vif.name =~ 'mg'", True),
                ("vif.name == 'other'", False)):
            self.assertEqual(expected, self._eval(expr, vif), expr)

    def test_filter_vif_name_unset_never_matches(self):
        self.assertFalse(self._eval("vif.name != 'x'", tbn.Vif('v')))

    def test_filter_vif_universal_vif_matches(self):
        vif = tbn.Vif.universal_vif()
        for expr in ("vif.tags == 'x'", "vif.name == 'x'", "vif.id == 'x'"):
            self.assertTrue(self._eval(expr, vif), expr)

    def test_select_tbn_obj_covers_all_variables(self):
        port, net, vif = object(), object(), object()
        expected = {tbn.VariableObject.PORT: port,
                    tbn.VariableObject.NETWORK: net,
                    tbn.VariableObject.VIF: vif}
        for variable in tbn.Variables:
            self.assertIs(expected[variable.object_type()],
                          tbn._select_tbn_obj(variable, port, net, vif),
                          str(variable))

    def test_filter_universal_network_does_not_match_vif(self):
        self.assertFalse(self._eval("vif.id == 'x'", tbn.Vif('v'),
                                    tbn.Network.universal_network()))

    def test_filter_operator_eval_and(self):
        exp = tbn.CompoundExpression(
            tbn.FunctionExpression(tbn.Variables.PORT_IS_PORT),
            tbn.Operator.AND,
            tbn.FunctionExpression(tbn.Variables.PORT_IS_PORT),
        )
        net = tbn_test_utils.FauxNetwork()

        obj = tbn.Port.from_ironic_port(tbn_test_utils.FauxPortLikeObject())
        self.assertTrue(exp.eval(obj, net, tbn_test_utils.FauxVif()))

        obj = tbn.Portgroup.from_ironic_portgroup(
            tbn_test_utils.FauxPortLikeObject())
        self.assertFalse(exp.eval(obj, net, tbn_test_utils.FauxVif()))

    def test_filter_operator_eval_or(self):
        exp = tbn.CompoundExpression(
            tbn.FunctionExpression(tbn.Variables.PORT_IS_PORT),
            tbn.Operator.OR,
            tbn.FunctionExpression(tbn.Variables.PORT_IS_PORT),
        )
        net = tbn_test_utils.FauxNetwork()
        obj = tbn.Port.from_ironic_port(tbn_test_utils.FauxPortLikeObject())
        self.assertTrue(exp.eval(obj, net, tbn_test_utils.FauxVif()))

        obj = tbn.Portgroup.from_ironic_portgroup(
            tbn_test_utils.FauxPortLikeObject())
        self.assertFalse(exp.eval(obj, net, tbn_test_utils.FauxVif()))

        exp = tbn.CompoundExpression(
            tbn.FunctionExpression(tbn.Variables.PORT_IS_PORT),
            tbn.Operator.OR,
            tbn.FunctionExpression(tbn.Variables.PORT_IS_PORTGROUP),
        )
        obj = tbn.Port.from_ironic_port(tbn_test_utils.FauxPortLikeObject())
        self.assertTrue(exp.eval(obj, net, tbn_test_utils.FauxVif()))

    def test_filter_operator_eval_or_short_circuits(self):
        # The right expression would raise if evaluated (PREFIX_MATCH
        # requires a string variable, but port.is_port is a method). Since
        # the left expression already satisfies the OR, the right side must
        # never be evaluated.
        left = tbn.SingleExpression(
            tbn.Variables.PORT_CATEGORY, tbn.Comparator.EQUALITY, "cat")
        right = tbn.SingleExpression(
            tbn.Variables.PORT_IS_PORT, tbn.Comparator.PREFIX_MATCH, "some")
        exp = tbn.CompoundExpression(left, tbn.Operator.OR, right)

        obj = tbn.Port.from_ironic_port(
            tbn_test_utils.FauxPortLikeObject(category="cat"))
        net = tbn_test_utils.FauxNetwork()
        self.assertTrue(exp.eval(obj, net, tbn_test_utils.FauxVif()))

    def test_filter_operator_eval_and_short_circuits(self):
        # The right expression would raise if evaluated. Since the left
        # expression already fails the AND, the right side must never be
        # evaluated.
        left = tbn.SingleExpression(
            tbn.Variables.PORT_CATEGORY, tbn.Comparator.EQUALITY, "nope")
        right = tbn.SingleExpression(
            tbn.Variables.PORT_IS_PORT, tbn.Comparator.PREFIX_MATCH, "some")
        exp = tbn.CompoundExpression(left, tbn.Operator.AND, right)

        obj = tbn.Port.from_ironic_port(
            tbn_test_utils.FauxPortLikeObject(category="cat"))
        net = tbn_test_utils.FauxNetwork()
        self.assertFalse(exp.eval(obj, net, tbn_test_utils.FauxVif()))

    def test_attach_port_equality(self):
        self.assertEqual(
            tbn.AttachPort(
                tbn.TraitAction(
                    "CUSTOM_TRAIT",
                    tbn.Actions.ATTACH_PORT,
                    tbn.FilterExpression.parse(
                        "port.vendor == 'clover'")
                ),
                "fake_node_uuid",
                "fake_port_uuid",
                "fake_network_id"),
            tbn.AttachPort(
                tbn.TraitAction(
                    "CUSTOM_TRAIT",
                    tbn.Actions.ATTACH_PORT,
                    tbn.FilterExpression.parse(
                        "port.vendor == 'clover'")
                ),
                "fake_node_uuid",
                "fake_port_uuid",
                "fake_network_id")
        )
        self.assertNotEqual(
            tbn.AttachPort(
                tbn.TraitAction(
                    "CUSTOM_TRAIT",
                    tbn.Actions.ATTACH_PORT,
                    tbn.FilterExpression.parse(
                        "port.vendor == 'clover'")
                ),
                "fake_node_uuid",
                "fake_port_uuid",
                "fake_network_id"),
            tbn.AttachPort(
                tbn.TraitAction(
                    "CUSTOM_TRAIT",
                    tbn.Actions.ATTACH_PORT,
                    tbn.FilterExpression.parse(
                        "port.vendor == 'clover'")
                ),
                "real_node_uuid",
                "fake_port_uuid",
                "fake_network_id")
        )

    def test_attach_portgroup_equality(self):
        self.assertEqual(
            tbn.AttachPortgroup(
                tbn.TraitAction(
                    "CUSTOM_TRAIT",
                    tbn.Actions.ATTACH_PORTGROUP,
                    tbn.FilterExpression.parse(
                        "port.vendor == 'clover'")
                ),
                "fake_node_uuid",
                "fake_portgroup_uuid",
                "fake_network_id"),

            tbn.AttachPortgroup(
                tbn.TraitAction(
                    "CUSTOM_TRAIT",
                    tbn.Actions.ATTACH_PORTGROUP,
                    tbn.FilterExpression.parse(
                        "port.vendor == 'clover'")
                ),
                "fake_node_uuid",
                "fake_portgroup_uuid",
                "fake_network_id")
        )

        self.assertNotEqual(
            tbn.AttachPortgroup(
                tbn.TraitAction(
                    "CUSTOM_TRAIT",
                    tbn.Actions.ATTACH_PORTGROUP,
                    tbn.FilterExpression.parse(
                        "port.vendor == 'clover'")
                ),
                "fake_node_uuid",
                "fake_portgroup_uuid",
                "fake_network_id"),
            tbn.AttachPortgroup(
                tbn.TraitAction(
                    "CUSTOM_TRAIT",
                    tbn.Actions.ATTACH_PORTGROUP,
                    tbn.FilterExpression.parse(
                        "port.vendor == 'clover'")
                ),
                "fake_node_uuid",
                "real_portgroup_uuid",
                "fake_network_id"),
        )

    def test_rendered_actions_type_mismatch_equality(self):
        types = [
            tbn.RenderedAction(
                tbn.TraitAction(
                    "CUSTOM_TRAIT",
                    tbn.Actions.ATTACH_PORT,
                    tbn.FilterExpression.parse("port.vendor == 'cogwork'")),
                "fake_node_uuid"
            ),
            tbn.AttachPort(
                tbn.TraitAction(
                    "CUSTOM_TRAIT",
                    tbn.Actions.ATTACH_PORT,
                    tbn.FilterExpression.parse("port.vendor == 'cogwork'")),
                "fake_network_id",
                "fake_port_uuid",
                "fake_network_id"
            ),
            tbn.AttachPortgroup(
                tbn.TraitAction(
                    "CUSTOM_TRAIT",
                    tbn.Actions.ATTACH_PORTGROUP,
                    tbn.FilterExpression.parse("port.vendor == 'cogwork'")),
                "fake_node_uuid",
                "fake_portgroup_uuid",
                "fake_network_id"
            ),
            tbn.NoMatch(
                tbn.TraitAction(
                    "CUSTOM_TRAIT",
                    tbn.Actions.ATTACH_PORTGROUP,
                    tbn.FilterExpression.parse("port.vendor == 'cogwork'")),
                "fake_node_uuid",
                "didn't match"
            )
        ]

        # Make sure we can compare differing types of RenderedActions and not
        # blow up. Inequal types of RenderedActions must not evaluate as equal
        # with __eq__/==.
        for prod in itertools.product(types, repeat=2):
            if type(prod[0]) is type(prod[1]):
                self.assertEqual(prod[0], prod[1])
            else:
                self.assertNotEqual(prod[0], prod[1])

    def test_attach_class_hierarchy(self):
        attach_port = tbn.AttachPort(
                tbn.TraitAction(
                    "CUSTOM_TRAIT",
                    tbn.Actions.ATTACH_PORT,
                    tbn.FilterExpression.parse("port.vendor == 'cogwork'")),
                "fake_node_uuid",
                "fake_port_uuid",
                "fake_network_id")
        self.assertEqual("fake_port_uuid", attach_port.portlike_uuid())

        attach_portgroup = tbn.AttachPortgroup(
                tbn.TraitAction(
                    "CUSTOM_TRAIT",
                    tbn.Actions.ATTACH_PORTGROUP,
                    tbn.FilterExpression.parse("port.vendor == 'cogwork'")),
                "fake_node_uuid",
                "fake_portgroup_uuid",
                "fake_network_id")

        self.assertEqual("fake_portgroup_uuid",
                         attach_portgroup.portlike_uuid())

    def test_trait_action_validate(self):
        gaps = tbn.TraitAction(
                "CUSTOM_TRAIT",
                tbn.Actions.GROUP_AND_ATTACH_PORTS,
                tbn.FilterExpression.parse("port.vendor == 'cogwork'"),
                2,
                2)
        valid, reason = gaps.validate()
        self.assertTrue(valid)
        self.assertEqual(reason, "")

        gaps = tbn.TraitAction(
                "CUSTOM_TRAIT",
                tbn.Actions.GROUP_AND_ATTACH_PORTS,
                tbn.FilterExpression.parse("port.vendor == 'cogwork'"),
                0,
                2)
        valid, reason = gaps.validate()
        self.assertFalse(valid)
        self.assertEqual(reason,
                         "group_and_attach_ports must have a min_count of "
                         f"{tbn.DEFAULT_GROUP_AND_ATTACH_MIN_COUNT} or "
                         "greater. Got '0'.")

        gaps = tbn.TraitAction(
                "CUSTOM_TRAIT",
                tbn.Actions.GROUP_AND_ATTACH_PORTS,
                tbn.FilterExpression.parse("port.vendor == 'cogwork'"),
                2,
                1)
        valid, reason = gaps.validate()
        self.assertFalse(valid)
        self.assertEqual(reason,
                         "group_and_attach_ports must have a max_count "
                         "greater or equal to it's min_count. min_count "
                         f"is '{gaps.min_count}' while max_count is "
                         f"'{gaps.max_count}'.")

    def test_portgroup_modes_match_network_data_schema(self):
        schema_path = os.path.join(
            os.path.dirname(ironic.api.controllers.v1.__file__),
            'network-data-schema.json')
        with open(schema_path) as f:
            schema = json.load(f)
        schema_modes = schema['definitions']['l2_bond']['properties'][
            'bond_mode']['enum']
        self.assertCountEqual(schema_modes, tbn.PORTGROUP_MODES)

    @data(*tbn.PORTGROUP_MODES)
    def test_trait_action_validate_mode_and_properties(self, mode):
        action = tbn.TraitAction(
            "CUSTOM_TRAIT", tbn.Actions.GROUP_AND_ATTACH_PORTS,
            tbn.FilterExpression.parse("port.vendor == 'cogwork'"), 2, 2,
            params={'mode': mode,
                    'properties': {'miimon': '100',
                                   'xmit_hash_policy': 'layer2+3'}})
        self.assertEqual((True, ""), action.validate())

    def test_trait_action_validate_properties_without_mode(self):
        filt = tbn.FilterExpression.parse("port.vendor == 'cogwork'")
        action = tbn.TraitAction(
            "CUSTOM_TRAIT", tbn.Actions.GROUP_AND_ATTACH_PORTS, filt, 2,
            params={'properties': {'miimon': '100'}})
        self.assertEqual((True, ""), action.validate())

    def test_trait_action_validate_bad_mode(self):
        action = tbn.TraitAction(
            "CUSTOM_TRAIT", tbn.Actions.GROUP_AND_ATTACH_PORTS,
            tbn.FilterExpression.parse("port.vendor == 'cogwork'"), 2,
            params={'mode': 'bogus'})
        valid, reason = action.validate()
        self.assertFalse(valid)
        self.assertIn("unrecognized mode 'bogus'", reason)

    @data(['miimon'], {'miimon': 100}, {1: '100'})
    def test_trait_action_validate_bad_properties(self, properties):
        action = tbn.TraitAction(
            "CUSTOM_TRAIT", tbn.Actions.GROUP_AND_ATTACH_PORTS,
            tbn.FilterExpression.parse("port.vendor == 'cogwork'"), 2,
            params={'properties': properties})
        valid, reason = action.validate()
        self.assertFalse(valid)
        self.assertIn("mapping of string keys to string values", reason)

    @data({'mode': '802.3ad'}, {'properties': {'a': 'b'}})
    def test_trait_action_validate_group_params_on_attach_action(
            self, params):
        action = tbn.TraitAction(
            "CUSTOM_TRAIT", tbn.Actions.ATTACH_PORT,
            tbn.FilterExpression.parse("port.vendor == 'cogwork'"),
            params=params)
        valid, reason = action.validate()
        self.assertFalse(valid)
        self.assertIn("unrecognized params", reason)

    @data(tbn.Actions.ATTACH_PORT, tbn.Actions.ATTACH_PORTGROUP)
    def test_trait_action_validate_attach_params(self, action_type):
        action = tbn.TraitAction(
            "CUSTOM_TRAIT", action_type,
            tbn.FilterExpression.parse("port.vendor == 'cogwork'"),
            params={'qos_policy': 'roce-ingress',
                    'priority_flow_control': True,
                    'storm_control': False})
        self.assertEqual((True, ""), action.validate())

    @data(tbn.Actions.ATTACH_PORT, tbn.Actions.ATTACH_PORTGROUP)
    def test_trait_action_validate_attach_params_partial(self, action_type):
        action = tbn.TraitAction(
            "CUSTOM_TRAIT", action_type,
            tbn.FilterExpression.parse("port.vendor == 'cogwork'"),
            params={'qos_policy': 'roce-ingress'})
        self.assertEqual((True, ""), action.validate())

    @data(tbn.Actions.ATTACH_PORT, tbn.Actions.ATTACH_PORTGROUP)
    def test_trait_action_validate_attach_params_empty(self, action_type):
        action = tbn.TraitAction(
            "CUSTOM_TRAIT", action_type,
            tbn.FilterExpression.parse("port.vendor == 'cogwork'"),
            params={'priority_flow_control': False})
        self.assertEqual((True, ""), action.validate())

    @data('', '   ', True, 42)
    def test_trait_action_validate_bad_qos_policy(self, qos_policy):
        action = tbn.TraitAction(
            "CUSTOM_TRAIT", tbn.Actions.ATTACH_PORT,
            tbn.FilterExpression.parse("port.vendor == 'cogwork'"),
            params={'qos_policy': qos_policy})
        valid, reason = action.validate()
        self.assertFalse(valid)
        self.assertIn("qos_policy must be a non-empty string", reason)

    @data('priority_flow_control', 'storm_control')
    def test_trait_action_validate_bad_boolean_param(self, param):
        action = tbn.TraitAction(
            "CUSTOM_TRAIT", tbn.Actions.ATTACH_PORTGROUP,
            tbn.FilterExpression.parse("port.vendor == 'cogwork'"),
            params={param: 'yes'})
        valid, reason = action.validate()
        self.assertFalse(valid)
        self.assertIn(f"{param} must be a boolean", reason)

    def test_trait_action_validate_attach_params_on_group_action(self):
        # Attach params are also accepted by group_and_attach_ports, in
        # any combination with mode and properties.
        action = tbn.TraitAction(
            "CUSTOM_TRAIT", tbn.Actions.GROUP_AND_ATTACH_PORTS,
            tbn.FilterExpression.parse("port.vendor == 'cogwork'"), 2,
            params={'qos_policy': 'roce-ingress'})
        self.assertEqual((True, ""), action.validate())

        action = tbn.TraitAction(
            "CUSTOM_TRAIT", tbn.Actions.GROUP_AND_ATTACH_PORTS,
            tbn.FilterExpression.parse("port.vendor == 'cogwork'"), 2, 2,
            params={'mode': '802.3ad',
                    'properties': {'miimon': '100'},
                    'qos_policy': 'roce-ingress',
                    'priority_flow_control': True,
                    'storm_control': False})
        self.assertEqual((True, ""), action.validate())

    def test_trait_action_validate_unknown_param(self):
        action = tbn.TraitAction(
            "CUSTOM_TRAIT", tbn.Actions.GROUP_AND_ATTACH_PORTS,
            tbn.FilterExpression.parse("port.vendor == 'cogwork'"), 2,
            params={'moed': '802.3ad'})
        valid, reason = action.validate()
        self.assertFalse(valid)
        self.assertIn("unrecognized params: moed", reason)

    def test_trait_action_validate_params_not_a_mapping(self):
        action = tbn.TraitAction(
            "CUSTOM_TRAIT", tbn.Actions.GROUP_AND_ATTACH_PORTS,
            tbn.FilterExpression.parse("port.vendor == 'cogwork'"), 2,
            params=['mode'])
        valid, reason = action.validate()
        self.assertFalse(valid)
        self.assertIn("params must be a mapping", reason)

    def test_group_and_attach_ports_str_mode_and_properties(self):
        trait_action = tbn.TraitAction(
            "CUSTOM_TRAIT", tbn.Actions.GROUP_AND_ATTACH_PORTS,
            tbn.FilterExpression.parse("port.vendor == 'cogwork'"), 2, 2,
            params={'mode': '802.3ad', 'properties': {'miimon': '100'}})
        action = tbn.GroupAndAttachPorts(
            trait_action, "fake_node_uuid", ['port1', 'port2'], "net_id")
        self.assertIn("mode: '802.3ad'", str(action))
        self.assertIn("{'miimon': '100'}", str(action))

    def test_actions_to_str(self):
        trait_action = tbn.TraitAction(
            "CUSTOM_TRAIT",
            tbn.Actions.GROUP_AND_ATTACH_PORTS,
            tbn.FilterExpression.parse("port.vendor == 'cogwork'"),
            0, 2)
        actions = [
            tbn.AttachPort(trait_action, "fake_node_uuid", "fake_port_uuid",
                           "fake_net_id"),
            tbn.AttachPortgroup(trait_action, "fake_node_uuid",
                                "fake_port_uuid", "fake_net_id"),
            tbn.GroupAndAttachPorts(trait_action, "fake_node_uuid",
                                    ['port1', 'port2'], "fake_net_id"),
            tbn.NoMatch(trait_action, "fake_node_uuid", "no match!")
        ]
        for action in actions:
            self.assertIsNotNone(str(action))
