.. _configure-networking:

Configure the Networking service for bare metal provisioning
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

You need to configure Networking so that the bare metal server can communicate
with the Networking service for DHCP, PXE/HTTP boot and other requirements.
This section covers configuring Networking for a single flat network for bare
metal provisioning. In more advanced configurations, we typically refer to
the network upon which nodes undergo deployment as the provisioning network,
as the underlying resources to provision the node must be available for
successful operations.


.. Note:: The examples in this document primarily illustrate the OVS
          (Open vSwitch) networking configuration with the
          ``neutron-dhcp-agent``. OVN is the successor to OVS and is the
          recommended direction for new deployments. Operators using OVN
          should consult :doc:`/admin/ovn-networking` for guidance on
          OVN-specific configuration, capabilities, and known
          considerations. Where applicable, OVN equivalents are noted
          inline below.

It is recommended to use the baremetal ML2 mechanism driver and L2 agent for
proper integration with the Networking service. Documentation regarding
installation and configuration of the baremetal mechanism driver and L2 agent
is available
:networking-baremetal-doc:`here <index.html>`.

For use with
:neutron-doc:`routed networks <admin/config-routed-networks>`
the baremetal ML2 components are required.

.. Note::  When the baremetal ML2 components are *not* used, ports in the
           Networking service will have status: ``DOWN``, and binding_vif_type:
           ``binding_failed``. This was always the status for Bare Metal
           service ``flat`` network interface ports prior to the introduction
           of the baremetal ML2 integration. For a non-routed network, bare
           metal servers can still be deployed and are functional, despite this
           port binding state in the Networking service.

You will also need to provide Bare Metal service with the MAC address(es) of
each node that it is provisioning; Bare Metal service in turn will pass this
information to Networking service for DHCP and PXE boot configuration.
An example of this is shown in the :ref:`enrollment` section.

#. Install the networking-baremetal ML2 mechanism driver and L2 agent in the
   Networking service.

#. Edit ``/etc/neutron/plugins/ml2/ml2_conf.ini`` and modify these:

   .. code-block:: ini

      [ml2]
      type_drivers = flat
      project_network_types = flat
      # For OVS:
      mechanism_drivers = openvswitch,baremetal
      # For OVN:
      # mechanism_drivers = ovn,baremetal

      [ml2_type_flat]
      flat_networks = physnet1

      # OVS security group configuration. When using OVN, security
      # groups are handled by OVN's ACL system and this section is
      # not required.
      [securitygroup]
      firewall_driver = neutron.agent.linux.iptables_firewall.OVSHybridIptablesFirewallDriver
      enable_security_group = True

      # For OVS, configure bridge mappings under the [ovs] section.
      # For OVN, bridge mappings are configured in the
      # ``ovn-bridge-mappings`` key on the Open vSwitch database
      # via ``ovs-vsctl set open .
      # external-ids:ovn-bridge-mappings=physnet1:br-eth2``.
      [ovs]
      bridge_mappings = physnet1:br-eth2
      # Replace eth2 with the interface on the neutron node which you
      # are using to connect to the bare metal server

#. Restart the ``neutron-server`` service, to load the new configuration.

#. Create and edit ``/etc/neutron/plugins/ml2/ironic_neutron_agent.ini`` and
   add the required configuration. For example:

   .. code-block:: ini

      [ironic]
      project_domain_name = Default
      project_name = service
      user_domain_name = Default
      password = password
      username = ironic
      auth_url = http://identity-server.example.com/identity
      auth_type = password
      region_name = RegionOne

#. Make sure the ``ironic-neutron-agent`` service is started.

#. If neutron-openvswitch-agent runs with ``ovs_neutron_plugin.ini`` as the input
   config-file, edit ``ovs_neutron_plugin.ini`` to configure the bridge mappings
   by adding the [ovs] section described in the previous step, and restart the
   neutron-openvswitch-agent.

   .. note:: This step is specific to OVS. When using OVN, the
             ``ovn-controller`` service handles bridge mappings
             automatically based on the Open vSwitch external-ids
             configuration.

#. Add the integration bridge to Open vSwitch:

   .. code-block:: console

      $ ovs-vsctl add-br br-int

   .. note:: When using OVN, ``br-int`` is managed by ``ovn-controller``
             and is created automatically. You should not need to create
             it manually.

#. Create the br-eth2 network bridge to handle communication between the
   OpenStack services (and the Bare Metal services) and the bare metal nodes
   using eth2.
   Replace eth2 with the interface on the network node which you are using to
   connect to the Bare Metal service:

   .. code-block:: console

      $ ovs-vsctl add-br br-eth2
      $ ovs-vsctl add-port br-eth2 eth2

   .. note:: With OVS, you are explicitly wiring in an external bridge
             for packet handling. With OVN, ``br-ex`` serves this role
             and is handled by ``ovn-controller`` when properly
             configured. Custom bridges can still be defined with OVN,
             but the general bridge usage leverages ``br-ex``.

#. Restart the Open vSwitch agent:

   .. code-block:: console

      # service neutron-plugin-openvswitch-agent restart

#. On restarting the Networking service Open vSwitch agent, the veth pair
   between the bridges br-int and br-eth2 is automatically created.

   Your Open vSwitch bridges should look something like this after
   following the above steps:

   .. code-block:: console

      $ ovs-vsctl show

          Bridge br-int
              fail_mode: secure
              Port "int-br-eth2"
                  Interface "int-br-eth2"
                      type: patch
                      options: {peer="phy-br-eth2"}
              Port br-int
                  Interface br-int
                      type: internal
          Bridge "br-eth2"
              Port "phy-br-eth2"
                  Interface "phy-br-eth2"
                      type: patch
                      options: {peer="int-br-eth2"}
              Port "eth2"
                  Interface "eth2"
              Port "br-eth2"
                  Interface "br-eth2"
                      type: internal
          ovs_version: "2.3.0"

#. Create the flat network on which you are going to launch the
   instances:

   .. code-block:: console

      $ openstack network create --project $TENANT_ID sharednet1 --share \
           --provider-network-type flat --provider-physical-network physnet1

#. Create the subnet on the newly created network:

   .. code-block:: console

      $ openstack subnet create $SUBNET_NAME --network sharednet1 \
        --subnet-range $NETWORK_CIDR --ip-version 4 --gateway $GATEWAY_IP \
        --allocation-pool start=$START_IP,end=$END_IP --dhcp
