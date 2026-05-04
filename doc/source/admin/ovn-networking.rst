=====================
Use of OVN Networking
=====================

Overview
========

OVN is largely considered an evolution of OVS. While many operators may
continue to focus on utilizing "OVS", or more precisely the "openvswitch"
ML2 plugin and associated ``neutron-ovs-agent``, the future state is to
utilize OVN. However, as with all newer technologies, there are caveats
and issues. The purpose of this documentation is to help convey OVN's state,
capabilities, and provide operators with the context required to navigate
their path forward.

A key difference between purely an OVS approach and the OVN approach is
with Neutron, networks were plugged as logical ports and routing/filtering
was performed in Linux kernel namespaces and leveraged in-kernel network
packet filtering framework. OVN instead leverages a flow match and filter
model which enables higher performance and less in-kernel/memory handling
of packets resulting in improved performance.

Why you should consider migrating to OVN
========================================

OVN is the next step in Neutron networking evolution.

It is an intentional move from the single pointed bottlenecks which exist
with the OVS networking model to a more distributed model of networking
for virtual machines where flows are leveraged for traffic mappings and
ultimately networking performance for both baremetal and VM workloads is
greatly reduced simplifying north/south traffic flows while also enabling
east-west traffic flows to be less tied to the physical infrastructure through
physical connections being bound to the hypervisors.

This is mainly "huge" for virtual machine workloads, because east-west
traffic for VMs were previously sent over tunnels to compute nodes which might
not have "needed traffic", in essence because OVS was abstracting an overlay
network which lacked the deep contextual knowledge required to forward packets
with efficiency.

OVN traffic flows fundamentally have a similar impact with
baremetal nodes as ports get assigned to nodes which act as gateways for
traffic to the physical network.

For operators utilizing ``flat`` or ``vlan`` type networks in Neutron,
you're utilizing a physical network definition and the ``ovn-controller``
service's job on startup is to insert traffic flows to forward traffic
between the virtual network to the physical network utilizing a ``localnet``
or ``physical_network`` interface. Mainly these use cases are geared
around use of "provider networks", where OVN does the minimal in terms of
networking attachments. This is because the base interface state is *expected*
to be pre-configured, even though it is the default network bridge in most
cases. This was largely the same with the OVS networking model.

In other words, for Bare Metal nodes, the impacts are largely in the
handling of north/south traffic flows and aspects like NAT which
some operators may prefer to use but might not be operationally
possible in the flows based model.

Finally, a last reason to consider upgrading, is the ``baremetal-l2vni``
plugin model requires it. In large part, if you're going to need to be
unlocked from the limits of VLAN tagging, you will need to move towards
OVN on your control plane. Otherwise, there is no known model for
operators to physically attach Neutron Geneve and VXLAN networks to
physical machines in an automated fashion.

Beyond the technical merits, the Neutron project's trajectory itself
is a compelling reason to migrate. The ``neutron-ovs-agent`` is expected
to be removed from Neutron, and it is unclear if dependent services
such as the ``neutron-dhcp-agent`` will remain once that happens.
Operators who delay migration risk being forced into a less controlled
transition later.

The OVN ecosystem is also maturing in its support for baremetal
workloads. OVN's DHCP server has been confirmed to work for PXE and
iPXE operations as of the 2023.2 release, and the Ironic community
shipped a fix in 2026.1 to address a known SNAT issue that affected
outbound connectivity. While challenges remain, they are documented
below and are being actively addressed by the Ironic, Neutron, and
OVN communities.

.. NOTE:: The Ironic project is aware of some third party ML2 plugins which
   did attempt to do some of the "needful" bridging with OVS, specifically
   around network switch vendors, however these plugins also have invalid
   and incorrect traffic handling models where only one tunnel is plumbed
   on the host which operates the ``neutron-api`` surface. To be effective,
   a mesh should be plumbed between sources and destinations.

.. NOTE:: We would encourage operators to begin testing migrations
   with their configurations and patterns. The Ironic, Neutron, and OVN
   communities have been responsive to issues discovered thus far.

OVN Challenges
===============

DHCP
----

Historically, while OVN has included a DHCP server, this DHCP server has not
had the capability to handle clients needing custom attributes such as those
used by PXE and iPXE to enable network boot operations.

Typically, this has resulted in operators who use OVN with Bare Metal to
continue to operate the ``neutron-dhcp-agent`` service, along with setting
OVN configuration appropriate to disable OVN from responding to DHCP requests
for baremetal ports. Please see
:neutron-doc:`routed networks <configuration/ovn.html#ovn.disable_ovn_dhcp_for_baremetal_ports>`
for more information on this setting.

As of the 2023.2 Release of Ironic, the Ironic project *can* confirm that
OVN's DHCP server does work for PXE and iPXE operations when using **IPv4**,
OVS version **3.11**, and OVN version **23.06.0**.

.. warning::
   Use of OVN with HTTPBoot interfaces has not been explicitly tested by the
   Ironic project. The project does not expect any specific issues, but the
   OVN DHCP server is an entirely different server than the interfaces were
   tested upon.

.. note::
   It is possible to use the classical DHCP agent with OVN networks, however
   this undergoes limited testing and relies upon common base layers between
   OVS and OVN networking. From a long term standpoint, this is not an
   advisable approach.

Maximum Transmission Units
--------------------------

OVN's handling of MTUs has been identified by OVN as being incomplete.
The reality is that it assumes the MTU is not further constrained beyond
the gateway, which sort of works in some cases for virtual machines, but
might not be applicable with baremetal because your traffic may pass
through lower, or higher MTUs.

Ideally, your environment should have consistent MTUs supported throughout
your network, and should be inherently set via DHCP MTU settings.

The Neutron project in concert with OVN has made changes
to support signaling a need to fragment packets while transitioning
the OVN routers to a backend machine. This was tracked as
`2032817 <https://bugs.launchpad.net/neutron/+bug/2032817>`_,
however if you're explicitly configuring mismatched MTUs you should
expect to continue to have MTU issues with egress packets, see
`TODO document <https://github.com/ovn-org/ovn/blob/main/TODO.rst>`_.

Network Address Translation
---------------------------

Because the NAT and Connection Tracking layer gets applied differently with
OVN, as it leverages flows, you will not be able to enable NAT translation for
the Bare Metal Networks under the direct management of OVN which are used for
provisioning, cleaning, servicing, rescuing, and any other Ironic driven
activities.

In part, TFTP is also not advisable in these cases because the connection
tracking layer which users of Linux networking may be familiar with, doesn't
exist in the context of OVN. OVN is flows based which also prevents Ironic
from being able to reach the private IP address of baremetal nodes in networks
it utilizes when NAT is enabled. This breaks the ability for Ironic to reach
the agent unless there is some sort of "bypass" network connection for the
control plane, which operationally may be a bad idea as well.

Operators are advised to setup and leverage dedicated networks,
and utilize firewall rules to restrict and limit communication flowing through
OVN.

PXE boot of GRUB
----------------

Initial testing has revealed that EFI booting Grub2 via OVN does not appear
to work with OVN. For some reason, Grub2 believes the network mask is
incorrect based upon the DHCP interaction, and results in a belief
that the TFTP server is locally attached.

For example, if a client is assigned ``10.1.0.13/28``, with a default
gateway of ``10.1.0.1``, and a tftp-server of ``10.203.101.230``,
then grub2 believes its default route is 10.0.0.0/8.

This is being tracked as `bug 2033430 <https://bugs.launchpad.net/ironic/+bug/2033430>`_
until we're better able to understand the root cause and file a bug with the
appropriate project.

Required Configuration
======================

OVN is designed to provide packet handling in a distributed fashion for
each compute hypervisor in a cloud of virtual machines. However with Bare
Metal instances, you will likely need to have a pool of dedicated
"network nodes" to handle OVN traffic flows.

Chassis as Gateway
------------------

The networking node chassis must be configured to operate as a gateway.

This can be configured manually, but *should* (as far as Ironic is aware) be
configured by Neutron and set on interfaces matching the bridge mappings. At
least, it works that way in Devstack.

Outbound SNAT
-------------

Outbound connectivity (that traverses the Neutron/OVN router) is known to be
problematic due to a bug in the way External port priority is handled
differently than port assignment than the Chassis Gateway.
Ultimately this can create a mismatch between the ports and results in
intermittent traffic loss. A known workaround is to manually update the
HA Chassis Group and Gateway Chassis priorities so these are in sync
for a given Neutron network and associated router.

This was tracked as `bug 1995078 <https://bugs.launchpad.net/neutron/+bug/1995078>`_.
The Ironic community added logic into ``ironic-neutron-agent`` in 2026.1
to mitigate and prevent this issue under normal operating circumstances.

Additional OVN Context
======================

ML2 Plugins
-----------

The ``ovn-router`` and ``trunk`` ml2 plugins as supplied with Neutron
*must* be enabled.

If you're additionally using the ``baremetal-l2vni`` mechanism driver, the
``segments`` plugin must also be enabled.

If you need to attach to the network...
---------------------------------------

For example, if you need to troubleshoot networking and you need to
bind something into a network for baremetal, above and beyond a dedicated
provider network interface, you will need to make the attachment
on the ``br-ex`` integration bridge, as opposed to ``br-int`` as one would
have done with OVS. This is because the basic packet handling changes between
OVS and OVN configuration models, even though OVN is also based upon OVS.
Previously you would leverage a network namespace which is ultimately
attached to your network via the ``physical_network`` defined for a flat
network, a vlan network (when manually defined as a provider network or when
directly attached via ``tenant_network_type`` default being set to ``vlan``),
or through the ``baremetal-l2vni`` model which uses physnets dynamically
based upon the baremetal port definition.
