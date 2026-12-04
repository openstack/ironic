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

import ironic.common.trait_based_networking.base as tbn_base
import ironic.common.trait_based_networking.config_file as cf

from ironic.tests import base

from dataclasses import dataclass
import tempfile


EXAMPLE_CONFIG_FILE_LOCATION = "etc/ironic/trait_based_networks.yaml.sample"


class TraitBasedNetworkingConfigFileTestCase(base.TestCase):
    def setUp(self):
        super(TraitBasedNetworkingConfigFileTestCase, self).setUp()
        self.tmpdir = tempfile.TemporaryDirectory()

        self.addTypeEqualityFunc(
            tbn_base.NetworkTrait,
            lambda first, second, msg=None: first == second
        )

    def test_load_example_config_file(self):
        config_file = cf.ConfigFile(EXAMPLE_CONFIG_FILE_LOCATION)
        self.assertIsNotNone(config_file)
        self.assertTrue(config_file.validate()[0])
        config_file.parse()

    def test_validate(self):
        @dataclass
        class SubTestCase(object):
            description: str
            contents: str
            expected_valid: bool
            expected_reasons: list[str]

        subtests = [
            SubTestCase(
                "Valid - single trait",
                ("CUSTOM_TRAIT_NAME:\n"
                 "  order: 1\n"
                 "  actions:\n"
                 "    - action: bond_ports\n"
                 "      filter: port.vendor == 'vendor_string'\n"
                 "      min_count: 2\n"),
                True,
                [],
            ),
            SubTestCase(
                "Valid - Several traits",
                ("CUSTOM_TRAIT_NAME:\n"
                 "  actions:\n"
                 "    - action: bond_ports\n"
                 "      filter: port.vendor == 'vendor_string'\n"
                 "      min_count: 2\n"
                 "CUSTOM_TRAIT_2:\n"
                 "  actions:\n"
                 "    - action: attach_port\n"
                 "      filter: port.vendor != 'vendor_string'\n"
                 "      max_count: 2\n"
                 "CUSTOM_TRAIT_3:\n"
                 "  actions:\n"
                 "    - action: attach_port\n"
                 "      filter: port.vendor != 'vendor_string'\n"
                 "      max_count: 2\n"),
                True,
                [],
            ),
            SubTestCase(
                "Invalid - Missing trait has required entry missing",
                ("trait_name:\n"
                 "  actions:\n"
                 "  - action: bond_ports\n"),
                False,
                ["'trait_name' trait is missing 'filter' key"],
            ),
            SubTestCase(
                "Invalid - Unrecognized trait entry",
                ("CUSTOM_TRAIT_NAME:\n"
                 "  actions:\n"
                 "    - action: bond_ports\n"
                 "      filter: port.vendor == 'vendor_string'\n"
                 "      min_count: 2\n"
                 "      wrong: hi\n"),
                False,
                [("'CUSTOM_TRAIT_NAME' trait action has unrecognized key "
                 "'wrong'")],
            ),
            SubTestCase(
                "Invalid - Unrecognized action",
                ("CUSTOM_TRAIT_NAME:\n"
                 "  actions:\n"
                 "    - action: invalid\n"
                 "      filter: port.vendor == 'vendor_string'\n"
                 "      min_count: 2\n"),
                False,
                ["'CUSTOM_TRAIT_NAME' trait action has unrecognized action "
                 "'invalid'"],
            ),
            SubTestCase(
                ("Invalid - trait actions does not consist of a list of "
                 "actions"),
                ("CUSTOM_TRAIT_NAME:\n"
                 "  actions:\n"
                 "    action: bond_ports\n"
                 "    filter: port.vendor == 'vendor_string'\n"
                 "    min_count: 2\n"),
                False,
                [("'CUSTOM_TRAIT_NAME.actions' does not consist of a list "
                  "of actions")],
            ),
            SubTestCase(
                "Invalid - trait action has malformed filter expression",
                ("CUSTOM_TRAIT_NAME:\n"
                 "  actions:\n"
                 "    - action: bond_ports\n"
                 "      filter: port.vendor &= 'vendor_string'\n"
                 "      min_count: 2\n"),
                False,
                [("'CUSTOM_TRAIT_NAME' trait action has malformed filter "
                  "expression: 'port.vendor &= 'vendor_string''")],
            ),
            SubTestCase(
                "Invalid - several things wrong",
                ("CUSTOM_TRAIT_NAME:\n"
                 "  actions:\n"
                 "    - filter: port.vendor &= 'vendor_string'\n"
                 "      min_count: 2\n"
                 "      wrong: oops\n"),
                False,
                [("'CUSTOM_TRAIT_NAME' trait action has malformed filter "
                  "expression: 'port.vendor &= 'vendor_string''"),
                 "'CUSTOM_TRAIT_NAME' trait is missing 'action' key",
                 ("'CUSTOM_TRAIT_NAME' trait action has unrecognized key "
                  "'wrong'")],
            ),
            SubTestCase(
                "Invalid - group_and_attach_ports is invalid",
                ("CUSTOM_TRAIT_NAME:\n"
                 "  actions:\n"
                 "    - action: group_and_attach_ports\n"
                 "      filter: port.vendor == 'vendor_string'\n"
                 "      min_count: 0\n"),
                False,
                [("'CUSTOM_TRAIT_NAME' has an invalid "
                  "'group_and_attach_ports': group_and_attach_ports must have "
                  "a min_count of "
                  f"{tbn_base.DEFAULT_GROUP_AND_ATTACH_MIN_COUNT} "
                  "or greater. Got '0'.")],
            ),
            SubTestCase(
                "Valid - group_and_attach_ports with mode and properties",
                ("CUSTOM_TRAIT_NAME:\n"
                 "  actions:\n"
                 "    - action: group_and_attach_ports\n"
                 "      filter: port.vendor == 'vendor_string'\n"
                 "      min_count: 2\n"
                 "      params:\n"
                 "        mode: 802.3ad\n"
                 "        properties:\n"
                 "          miimon: 100\n"
                 "          xmit_hash_policy: layer2+3\n"),
                True,
                [],
            ),
            SubTestCase(
                "Invalid - group_and_attach_ports has unknown mode",
                ("CUSTOM_TRAIT_NAME:\n"
                 "  actions:\n"
                 "    - action: group_and_attach_ports\n"
                 "      filter: port.vendor == 'vendor_string'\n"
                 "      min_count: 2\n"
                 "      params:\n"
                 "        mode: bogus\n"),
                False,
                [("'CUSTOM_TRAIT_NAME' has an invalid "
                  "'group_and_attach_ports': group_and_attach_ports has an "
                  "unrecognized mode 'bogus'. Valid modes are: "
                  f"{', '.join(tbn_base.PORTGROUP_MODES)}.")],
            ),
            SubTestCase(
                "Invalid - group_and_attach_ports properties not a mapping",
                ("CUSTOM_TRAIT_NAME:\n"
                 "  actions:\n"
                 "    - action: group_and_attach_ports\n"
                 "      filter: port.vendor == 'vendor_string'\n"
                 "      min_count: 2\n"
                 "      params:\n"
                 "        properties:\n"
                 "          - miimon\n"),
                False,
                [("'CUSTOM_TRAIT_NAME' has an invalid "
                  "'group_and_attach_ports': group_and_attach_ports "
                  "properties must be a mapping of string keys to string "
                  "values.")],
            ),
            SubTestCase(
                "Invalid - mode on an action that does not support it",
                ("CUSTOM_TRAIT_NAME:\n"
                 "  actions:\n"
                 "    - action: attach_port\n"
                 "      filter: port.vendor == 'vendor_string'\n"
                 "      params:\n"
                 "        mode: 802.3ad\n"),
                False,
                [("'CUSTOM_TRAIT_NAME' has an invalid 'attach_port': "
                  "attach_port has unrecognized params: mode. Valid params "
                  f"are: {', '.join(tbn_base.ATTACH_PARAMS)}.")],
            ),
            SubTestCase(
                "Valid - attach_port with QoS params",
                ("CUSTOM_TRAIT_NAME:\n"
                 "  actions:\n"
                 "    - action: attach_port\n"
                 "      filter: port.vendor == 'vendor_string'\n"
                 "      params:\n"
                 "        qos_policy: roce-ingress\n"
                 "        priority_flow_control: true\n"
                 "        storm_control: false\n"),
                True,
                [],
            ),
            SubTestCase(
                "Invalid - attach_port with non-boolean PFC",
                ("CUSTOM_TRAIT_NAME:\n"
                 "  actions:\n"
                 "    - action: attach_port\n"
                 "      filter: port.vendor == 'vendor_string'\n"
                 "      params:\n"
                 "        priority_flow_control: 'yes'\n"),
                False,
                [("'CUSTOM_TRAIT_NAME' has an invalid 'attach_port': "
                  "attach_port priority_flow_control must be a boolean.")],
            ),
            SubTestCase(
                "Invalid - attach_port with empty QoS policy name",
                ("CUSTOM_TRAIT_NAME:\n"
                 "  actions:\n"
                 "    - action: attach_port\n"
                 "      filter: port.vendor == 'vendor_string'\n"
                 "      params:\n"
                 "        qos_policy: ''\n"),
                False,
                [("'CUSTOM_TRAIT_NAME' has an invalid 'attach_port': "
                  "attach_port qos_policy must be a non-empty string.")],
            ),
            SubTestCase(
                "Invalid - group_and_attach_ports has unknown param",
                ("CUSTOM_TRAIT_NAME:\n"
                 "  actions:\n"
                 "    - action: group_and_attach_ports\n"
                 "      filter: port.vendor == 'vendor_string'\n"
                 "      min_count: 2\n"
                 "      params:\n"
                 "        moed: 802.3ad\n"),
                False,
                [("'CUSTOM_TRAIT_NAME' has an invalid "
                  "'group_and_attach_ports': group_and_attach_ports has "
                  "unrecognized params: moed. Valid params are: "
                  f"{', '.join(tbn_base.GROUP_AND_ATTACH_PORTS_PARAMS)}.")],
            ),
            SubTestCase(
                "Valid - group_and_attach_ports with mode, properties and "
                "QoS params",
                ("CUSTOM_TRAIT_NAME:\n"
                 "  actions:\n"
                 "    - action: group_and_attach_ports\n"
                 "      filter: port.vendor == 'vendor_string'\n"
                 "      min_count: 2\n"
                 "      params:\n"
                 "        mode: 802.3ad\n"
                 "        qos_policy: roce-ingress\n"
                 "        priority_flow_control: true\n"),
                True,
                [],
            ),
        ]

        for subtest in subtests:
            with self.subTest(subtest=subtest):
                with tempfile.NamedTemporaryFile(
                        mode='w',
                        dir=self.tmpdir.name,
                        delete=False) as tmpfile:
                    tmpfile.write(subtest.contents)
                    tmpfile.close()
                    config_file = cf.ConfigFile(tmpfile.name)
                    valid, reasons = config_file.validate()
                    self.assertEqual(subtest.expected_valid, valid)
                    self.assertCountEqual(subtest.expected_reasons, reasons)

    def test_parse_group_and_attach_ports_mode_and_properties(self):
        contents = (
            "CUSTOM_TRAIT_NAME:\n"
            "  actions:\n"
            "    - action: group_and_attach_ports\n"
            "      filter: port.vendor == 'vendor_string'\n"
            "      min_count: 2\n"
            "      params:\n"
            "        mode: 802.3ad\n"
            "        properties:\n"
            "          miimon: 100\n"
            "          xmit_hash_policy: layer2+3\n")

        with tempfile.NamedTemporaryFile(
                mode='w',
                dir=self.tmpdir.name,
                delete=False) as tmpfile:
            tmpfile.write(contents)
            tmpfile.close()
            config_file = cf.ConfigFile(tmpfile.name)
            self.assertTrue(config_file.validate()[0])
            config_file.parse()

        action = config_file.traits()[0].actions[0]
        self.assertEqual('802.3ad', action.params['mode'])
        # Integer YAML values are converted to strings.
        self.assertEqual({'miimon': '100', 'xmit_hash_policy': 'layer2+3'},
                         action.params['properties'])

    def test_parse(self):
        contents = (
            "CUSTOM_TRAIT_NAME:\n"
            "  actions:\n"
            "    - action: bond_ports\n"
            "      filter: port.vendor == 'vendor_string'\n"
            "      min_count: 2\n")

        with tempfile.NamedTemporaryFile(
                mode='w',
                dir=self.tmpdir.name,
                delete=False) as tmpfile:
            tmpfile.write(contents)
            tmpfile.close()
            config_file = cf.ConfigFile(tmpfile.name)
            valid, reasons = config_file.validate()
            self.assertTrue(valid)
            self.assertCountEqual(reasons, [])

            config_file.parse()
            result = config_file.traits()

            self.assertCountEqual(result, [
                tbn_base.NetworkTrait(
                    "CUSTOM_TRAIT_NAME",
                    [tbn_base.TraitAction(
                        "CUSTOM_TRAIT_NAME",
                        tbn_base.Actions("bond_ports"),
                        tbn_base.FilterExpression.parse(
                            "port.vendor == 'vendor_string'"),
                        min_count=2)]
                )
            ])
