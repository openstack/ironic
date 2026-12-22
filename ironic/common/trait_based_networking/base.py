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

from abc import abstractmethod
from dataclasses import dataclass
from dataclasses import fields
from dataclasses import MISSING
import enum
from typing import Any
from typing import ClassVar

import ironic.common.exception as exc
from ironic.common.i18n import _
import ironic.common.trait_based_networking.grammar.parser as tbn_parser


class Operator(enum.Enum):
    """A FilterExpression Operator

    Represents a boolean operator (AND, OR) between two expressions in a
    filter expression.
    """
    AND = "&&"
    OR = "||"

    def eval(self, variable, value):
        # NOTE(clif): These can operate on string values, and return the values
        # themselves instead of a boolean!
        match self.name:
            case self.AND.name:
                return variable and value
            case self.OR.name:
                return variable or value

    def __str__(self):
        return self.value


class Comparator(enum.Enum):
    """A FilterExpression Comparator

    Comparators test mathematical-esque relations between a variable and a
    string.
    """
    EQUALITY = "=="
    INEQUALITY = "!="
    GT_OR_EQ = ">="
    GT = ">"
    LT_OR_EQ = "<="
    LT = "<"
    PREFIX_MATCH = "=~"

    def eval(self, variable, value):
        # TODO(clif): Should we some sort of checking of variable type vs
        # requested operator?
        # Collection-valued variables (e.g. network.tags, vif.tags) are
        # matched by membership rather than by comparing the collection
        # itself to the string literal.
        if isinstance(variable, (frozenset, set, list, tuple)):
            return self._eval_collection(variable, value)

        # Unset variables (e.g. a portgroup's vendor, or a port without a
        # category) never match, regardless of comparator.
        if variable is None:
            return False

        match self.name:
            case self.EQUALITY.name:
                return variable == value
            case self.INEQUALITY.name:
                return variable != value
            case self.GT_OR_EQ.name:
                return variable >= value
            case self.GT.name:
                return variable > value
            case self.LT_OR_EQ.name:
                return variable <= value
            case self.LT.name:
                return variable < value
            case self.PREFIX_MATCH.name:
                if isinstance(variable, str):
                    return variable.startswith(value)
                raise exc.TBNComparatorPrefixMatchTypeMismatch(
                    _("Prefix match can only be used with variables "
                      "of type string")
                )

    def _eval_collection(self, variable, value):
        """Evaluate this comparator against a collection variable.

        Used for variables like network.tags or vif.tags: checks whether
        value is (or is not) a member of the collection, or whether any
        member of the collection starts with value.
        """
        match self.name:
            case self.EQUALITY.name:
                return value in variable
            case self.INEQUALITY.name:
                return value not in variable
            case self.PREFIX_MATCH.name:
                return any(isinstance(item, str) and item.startswith(value)
                           for item in variable)
            case _:
                raise exc.TBNComparatorCollectionTypeMismatch(
                    _(f"Comparator '{self}' can only be used with "
                      "variables of type string, not a collection")
                )

    def __str__(self):
        return self.value


class Actions(enum.Enum):
    """Represents actions recognized by Trait Based Networking"""
    ATTACH_PORT = "attach_port"
    ATTACH_PORTGROUP = "attach_portgroup"
    BOND_PORTS = "bond_ports"
    GROUP_AND_ATTACH_PORTS = "group_and_attach_ports"


class VariableObject(enum.Enum):
    """The kind of object that a Variable is drawn from"""
    PORT = "port"
    NETWORK = "network"
    VIF = "vif"


class Variables(enum.Enum):
    """Represents a variable (or function) used by FilterExpressions

    Values of variables are drawn from network-related objects like ports,
    portgroups, networks, or vifs (the neutron port supplied by the user).
    """
    NETWORK_NAME = "network.name"
    NETWORK_TAGS = "network.tags"

    VIF_ID = "vif.id"
    VIF_NAME = "vif.name"
    VIF_TAGS = "vif.tags"

    PORT_ADDRESS = "port.address"
    PORT_CATEGORY = "port.category"
    PORT_IS_PORT = "port.is_port"
    PORT_IS_PORTGROUP = "port.is_portgroup"
    PORT_PHYSICAL_NETWORK = "port.physical_network"
    PORT_VENDOR = "port.vendor"

    def object_type(self):
        return VariableObject(str(self).split(".")[0])

    def attribute_name(self):
        return str(self).split(".")[1]

    def __str__(self):
        return self.value


def _retrieve_attribute(attribute_name, tbn_obj):
    """Helper method to get an attribute from a TBN related object"""
    return getattr(tbn_obj, attribute_name, '')


# Allows special case FilterExpression evaluations where Port does not
# matter. In these cases a port  with this name will always evaluate to
# True.
UNIVERSAL_PORT_CATEGORY = "__UNIVERSAL_PORT"


def _is_universal_port(port):
    """Check if the port is a special Port that always passes filter"""
    return isinstance(port, Port) \
        and port.category == UNIVERSAL_PORT_CATEGORY


# Allows special case FilterExpression evaluations where Network does not
# matter. In these cases a network  with this name will always evaluate to
# True.
UNIVERSAL_NETWORK_NAME = "__UNIVERSAL_NETWORK"


def _is_universal_network(network):
    """Check if the network is a special Network that always passes filter"""
    return isinstance(network, Network) \
        and network.name == UNIVERSAL_NETWORK_NAME


# Allows special case FilterExpression evaluations where Vif does not
# matter. In these cases a vif with this name will always evaluate to True.
UNIVERSAL_VIF_NAME = "__UNIVERSAL_VIF"


def _is_universal_vif(vif):
    """Check if the vif is a special Vif that always passes filter"""
    return isinstance(vif, Vif) and vif.name == UNIVERSAL_VIF_NAME


def _is_universal_tbn_obj(tbn_obj):
    """Check if the TBN object is a special one that always passes filter"""
    return (_is_universal_port(tbn_obj) or _is_universal_network(tbn_obj)
            or _is_universal_vif(tbn_obj))


def _select_tbn_obj(variable, port, network, vif):
    """Pick the object a variable is drawn from."""
    match variable.object_type():
        case VariableObject.PORT:
            return port
        case VariableObject.NETWORK:
            return network
        case VariableObject.VIF:
            return vif


class FunctionExpression(object):
    """A callable function from within a FilterExpression

    Used to query objects to determine if they pass a FilterExpression or not.
    """
    def __init__(self, variable):
        self._variable = variable

    def eval(self, port, network, vif):
        tbn_obj = _select_tbn_obj(self._variable, port, network, vif)

        if _is_universal_tbn_obj(tbn_obj):
            return True

        attr_name = self._variable.attribute_name()
        attr_func = _retrieve_attribute(attr_name, tbn_obj)
        return attr_func()

    def __str__(self):
        return f"{self._variable}"


class SingleExpression(object):
    """A single expression from within a FilterExpression

    A single expression consists of a variable name, a comparator, and a
    string literal. For example:

        port.vendor == "purple"

    In this example, When eval()ed against a port whose vendor is "purple"
    this expression will return True. Otherwise the expression will return
    False.
    """
    def __init__(self, variable, comparator, literal):
        self._variable = variable
        self._comparator = comparator
        self._literal = literal

    def eval(self, port, network, vif):
        tbn_obj = _select_tbn_obj(self._variable, port, network, vif)

        if _is_universal_tbn_obj(tbn_obj):
            return True

        attr_name = self._variable.attribute_name()
        attribute = _retrieve_attribute(attr_name, tbn_obj)
        return self._comparator.eval(attribute, self._literal)

    def __str__(self):
        return f"{self._variable} {self._comparator} '{self._literal}'"


class CompoundExpression(object):
    """A compound expression found within a FilterExpression

    A compound expression consists of a left-hand expression and a right-hand
    expression joined by a boolean operator.
    """
    def __init__(self, left_expression, operator, right_expression):
        self._left_expression = left_expression
        self._operator = operator
        self._right_expression = right_expression

    def eval(self, port, network, vif):
        # Short-circuits like normal boolean and/or, so the right
        # expression is only evaluated when necessary. This matters for
        # filters like `network.name =~ 'x' || network.tags =~ 'x'`: if the
        # left side already satisfies the expression, the right side isn't
        # evaluated even if it wouldn't otherwise be applicable to network.
        left_result = self._left_expression.eval(port, network, vif)

        match self._operator:
            case Operator.OR:
                return (left_result
                        or self._right_expression.eval(port, network, vif))
            case Operator.AND:
                return (left_result
                        and self._right_expression.eval(port, network, vif))

    def __str__(self):
        return (f"{self._left_expression} {self._operator} "
                f"{self._right_expression}")


class ParenExpression(object):
    """Represents an parentheses expression found in a FilterExpression

    Aids in logically grouping and evaluating expressions before others.
    """
    def __init__(self, expression):
        self._expression = expression

    def eval(self, port, network, vif):
        return self._expression.eval(port, network, vif)

    def __str__(self):
        return f"({self._expression})"


class FilterExpression(object):
    """Encompasses filters found in TraitActions

    Used to filter (port, network) pairs to apply actions which pass the
    filter.

    Use FilterExpression.parse to transform a string containing a
    grammatically correct expression into a fully parsed FilterExpression
    object.

    See FILTER_EXPRESSION_GRAMMAR in
    ironic.common.trait_based_networking.grammar.parser for full understanding
    of how these expressions are parsed.
    """
    def __init__(self, expression):
        self._expression = expression

    def eval(self, port, network, vif):
        return self._expression.eval(port, network, vif)

    def __str__(self):
        return f"{self._expression}"

    @classmethod
    def parse(cls, expression):
        tree = tbn_parser.FilterExpressionParser.parse(expression)
        return tbn_parser.FilterExpressionTransformer().transform(tree)

    def __eq__(self, other):
        return str(self) == str(other)


DEFAULT_GROUP_AND_ATTACH_MIN_COUNT: int = 2

# Keys accepted in the params of attach_port and attach_portgroup actions.
# They are conveyed to the ML2 mechanism driver (e.g.
# networking-generic-switch) through the Neutron binding profile, enabling
# use cases such as applying switch port QoS settings for RDMA networking.
ATTACH_PARAMS: tuple[str, ...] = ("qos_policy", "priority_flow_control",
                                  "storm_control")

# Keys accepted in the params of a group_and_attach_ports action. The
# attach params are accepted there as well: they apply to the VIF bound
# for the dynamic portgroup the action creates.
GROUP_AND_ATTACH_PORTS_PARAMS: tuple[str, ...] = (
    "mode", "properties", *ATTACH_PARAMS)

# Portgroup modes accepted by group_and_attach_ports. These are the same
# values allowed for bond_mode in ironic/api/controllers/v1/
# network-data-schema.json, which is enforced by a unit test.
PORTGROUP_MODES: tuple[str, ...] = (
    "802.3ad",
    "balance-rr",
    "active-backup",
    "balance-xor",
    "broadcast",
    "balance-tlb",
    "balance-alb",
)


@dataclass(frozen=True)
class TraitAction:
    """An action defined by a NetworkTrait

    Each action contains a filter (FilterExpression) that determines which
    (port, network) pairs the action can apply to.
    """
    NECESSARY_KEYS: ClassVar[list[str]]
    ALL_KEYS: ClassVar[list[str]]

    trait_name: str
    action: Actions
    filter: 'FilterExpression'
    min_count: int | None = None
    max_count: int | None = None
    params: dict[str, Any] | None = None

    def matches(self, portlike, network, vif):
        """Check if filter expression matches the port, network, vif."""
        return self.filter.eval(portlike, network, vif)

    def validate(self):
        """Check that the action is valid."""
        match self.action:
            case Actions.GROUP_AND_ATTACH_PORTS:
                if self.min_count is None \
                        or self.min_count < DEFAULT_GROUP_AND_ATTACH_MIN_COUNT:
                    return (False,
                            _(f"{self.action.value} must have a min_count of "
                              f"{DEFAULT_GROUP_AND_ATTACH_MIN_COUNT} or "
                              f"greater. Got '{self.min_count}'."))
                if self.max_count is not None and \
                        self.max_count < self.min_count:
                    return (False,
                            _(f"{self.action.value} must have a max_count "
                              "greater or equal to it's min_count. min_count "
                              f"is '{self.min_count}' while max_count is "
                              f"'{self.max_count}'."))
                return self._validate_params(GROUP_AND_ATTACH_PORTS_PARAMS)
            case Actions.ATTACH_PORT | Actions.ATTACH_PORTGROUP:
                return self._validate_params(ATTACH_PARAMS)
            case _:
                return self._validate_params(())

    def _validate_params(self, allowed):
        """Check that params only has keys allowed for this action."""
        if self.params is None:
            return (True, "")
        if not isinstance(self.params, dict):
            return (False,
                    _(f"{self.action.value} params must be a mapping."))
        unknown = sorted(str(k) for k in self.params if k not in allowed)
        if unknown:
            if allowed:
                valid = _(f"Valid params are: {', '.join(allowed)}.")
            else:
                valid = _("This action does not take any params.")
            return (False,
                    _(f"{self.action.value} has unrecognized params: "
                      f"{', '.join(unknown)}. {valid}"))
        qos_policy = self.params.get('qos_policy')
        if qos_policy is not None and (
                not isinstance(qos_policy, str) or not qos_policy.strip()):
            return (False,
                    _(f"{self.action.value} qos_policy must be a non-empty "
                      "string."))
        for param in ('priority_flow_control', 'storm_control'):
            value = self.params.get(param)
            if value is not None and not isinstance(value, bool):
                return (False,
                        _(f"{self.action.value} {param} must be a boolean."))
        mode = self.params.get('mode')
        if mode is not None and mode not in PORTGROUP_MODES:
            return (False,
                    _(f"{self.action.value} has an unrecognized "
                      f"mode '{mode}'. Valid modes are: "
                      f"{', '.join(PORTGROUP_MODES)}."))
        properties = self.params.get('properties')
        if properties is not None:
            if not isinstance(properties, dict) or not all(
                    isinstance(k, str) and isinstance(v, str)
                    for k, v in properties.items()):
                return (False,
                        _(f"{self.action.value} properties must be a "
                          "mapping of string keys to string values."))
        return (True, "")


# Keys from the config file action dict (excludes trait_name, which comes
# from the parent trait key rather than the action dict itself).
TraitAction.NECESSARY_KEYS = [
    f.name for f in fields(TraitAction)
    if f.name != 'trait_name'
    and f.default is MISSING
    and f.default_factory is MISSING
]
TraitAction.ALL_KEYS = [
    f.name for f in fields(TraitAction)
    if f.name != 'trait_name'
]


class NetworkTrait(object):
    """Represents an entire Trait for Trait Based Networking

    Each trait can have many actions. Traits can be ordered explicitly if so
    desired.
    """
    def __init__(self, name, actions, order=1):
        """Init a NetworkTrait

        :param name: The named of the trait
        :param actions: A list of TraitActions which belong to this trait
        :param order: An optional integer used to determine the explicit
        ordering of application of traits. Used to sort and apply traits in
        ascending order.
        """
        self.name = name
        self.actions = actions
        self.order = order

    def __eq__(self, other):
        if self.name != other.name:
            return False

        for action in self.actions:
            match_found = False
            for other_action in other.actions:
                if action == other_action:
                    match_found = True
                    break

            if not match_found:
                return False

        return self.order == other.order


@dataclass(frozen=True)
class PrimordialPort:
    """A set of common attributes belonging to both Ports and Portgroups"""
    id: int
    uuid: str
    address: str
    category: str | None
    physical_network: str | None
    vendor: str | None


@dataclass(frozen=True)
class Port(PrimordialPort):
    """A Port used internally to query and match to TraitActions"""
    available_for_dynamic_portgroup: bool

    @classmethod
    def from_ironic_port(cls, ironic_port):
        return cls(
            id=ironic_port.id,
            uuid=ironic_port.uuid,
            address=ironic_port.address,
            category=ironic_port.category,
            physical_network=ironic_port.physical_network,
            vendor=ironic_port.vendor,
            available_for_dynamic_portgroup=\
            ironic_port.available_for_dynamic_portgroup
        )

    @classmethod
    def universal_port(cls):
        return cls(
            id=0,
            uuid="UNIVERSAL",
            address="UNIVERSAL",
            category=UNIVERSAL_PORT_CATEGORY,
            physical_network=None,
            vendor=None,
            available_for_dynamic_portgroup=True
        )

    def is_port(self):
        return True

    def is_portgroup(self):
        return False


@dataclass(frozen=True)
class Portgroup(PrimordialPort):
    """A Portgroup used internally to query and match to TraitActions"""
    dynamic_portgroup: bool

    @classmethod
    def from_ironic_portgroup(cls, ironic_portgroup):
        return cls(
            id=ironic_portgroup.id,
            uuid=ironic_portgroup.uuid,
            address=ironic_portgroup.address,
            category=ironic_portgroup.category,
            physical_network=ironic_portgroup.physical_network,
            # Portgroups have no vendor field, unlike Ports.
            vendor=None,
            dynamic_portgroup=ironic_portgroup.dynamic_portgroup
        )

    def is_port(self):
        return False

    def is_portgroup(self):
        return True

@dataclass(frozen=True)
class Vif:
    """A Vif (virtual interface)

    The neutron port supplied by the user. Used to match against
    TraitAction FilterExpressions
    """
    id: str
    name: str | None = None
    tags: frozenset[str] = frozenset()

    @classmethod
    def from_vif_info(cls, vif_info):
        """Helper method to create Vifs from vif_info dictionaries"""
        # tags default to an empty frozenset (rather than None)
        return cls(vif_info['id'],  # vif_info is guaranteed to have 'id'.
                   vif_info.get('name'),
                   frozenset(vif_info.get('tags') or []))

    @classmethod
    def universal_vif(cls):
        return cls(id=0, name=UNIVERSAL_VIF_NAME)


@dataclass(frozen=True)
class Network:
    """A Network

    The neutron network which the vif is attached to. Used to match against
    TraitAction FilterExpressions
    """
    id: str
    name: str
    tags: frozenset[str]

    @classmethod
    def from_vif_info(cls, vif_info):
        """Helper method to create Networks from vif_info dictionaries

        ``network_id``, ``network_name`` and ``network_tags`` describe the
        network that the vif is attached to.
        """
        # tags default to an empty frozenset (rather than None)
        return cls(vif_info.get('network_id'),
                   vif_info.get('network_name'),
                   frozenset(vif_info.get('network_tags') or []))

    @classmethod
    def universal_network(cls):
        return cls(
            id="0",
            name=UNIVERSAL_NETWORK_NAME,
            tags=frozenset()
        )


@dataclass(frozen=True)
class RenderedAction:
    """A base class for Actions which are ready to apply"""
    trait_action: TraitAction
    node_uuid: str

@dataclass(frozen=True)
class AttachAction(RenderedAction):
    """Base class for actions which will attach objects to networks"""

    @abstractmethod
    def portlike_uuid(self):
        ...

    @abstractmethod
    def get_portlike_object(self, task):
        ...


@dataclass(frozen=True)
class AttachPort(AttachAction):
    """Attach a port to a network

    Contains all the necessary information to attach a port to a network
    """
    port_uuid: str
    network_id: str

    def get_portlike_object(self, task):
        for port in task.ports:
            if port.uuid == self.port_uuid:
                return port
        return None

    def portlike_uuid(self):
        return self.port_uuid

    def __str__(self):
        return _(f"Attach port '{self.port_uuid}' on node "
                 f"'{self.node_uuid}' to network '{self.network_id}' "
                 f"via trait {self.trait_action.trait_name}")


@dataclass(frozen=True)
class AttachPortgroup(AttachAction):
    """Attach a portgroup to a network

    Contains all the necessary information to attach a portgroup to a network
    (vif)
    """
    portgroup_uuid: str
    network_id: str

    def get_portlike_object(self, task):
        for portgroup in task.portgroups:
            if portgroup.uuid == self.portgroup_uuid:
                return portgroup
        return None

    def portlike_uuid(self):
        return self.portgroup_uuid

    def __str__(self):
        return _(f"Attach portgroup '{self.portgroup_uuid}' on node "
                 f"'{self.node_uuid}' to network '{self.network_id}'"
                 f"via trait {self.trait_action.trait_name}")


@dataclass(frozen=True)
class GroupAndAttachPorts(RenderedAction):
    """Assemble a group of ports as a dynamic portgroup and attach it

    Contains all necessary information to assemble the new portgroup and
    attach it to a network.
    """
    port_uuids: list[str]
    network_id: str

    def __str__(self):
        msg = _(f"Assemble node '{self.node_uuid}' ports into a dynamic "
                f"portgroup and attach it to network '{self.network_id}'. "
                f"Selected Port UUIDs: {self.port_uuids}.")
        params = self.trait_action.params or {}
        if params.get('mode') is not None:
            msg += _(f" Portgroup mode: '{params['mode']}'.")
        if params.get('properties'):
            msg += _(" Portgroup properties: "
                     f"{params['properties']}.")
        return msg

@dataclass(frozen=True)
class NoMatch(RenderedAction):
    """Returned by network planning when a trait action finds no matches"""
    reason: str

    def __str__(self):
        return _(f"No match found for action under trait "
                 f"'{self.trait_action.trait_name}' "
                 f"on node '{self.node_uuid}': {self.reason}")


@dataclass(frozen=True)
class NotImplementedAction(RenderedAction):
    """Returned by network planning if an action has not been implemented"""
    action: Actions

    def __str__(self):
        return _(f"Action '{self.action.value}' not yet implemented.")
