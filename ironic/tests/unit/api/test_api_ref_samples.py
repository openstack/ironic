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

"""Validate api-ref samples against the API's JSON schemas.

The api-ref samples are hand-written, so nothing stops them drifting from
what the API actually accepts and returns. Each sample is validated against
the schema registered on the controller method for the latest microversion,
on the assumption that samples document current API behaviour.
"""

import json
import os

from oslo_utils import importutils

from ironic.api.validation import validators
from ironic.common import exception
from ironic.tests import base

SAMPLES_DIR = os.path.normpath(os.path.join(
    os.path.dirname(__file__), '..', '..', '..', '..',
    'api-ref', 'source', 'samples'))

_V1 = 'ironic.api.controllers.v1.'

# sample file -> (controller class, method, schema attribute)
_REQ = 'request_body_schemas'
_RESP = 'response_body_schemas'
SAMPLES = {
    # allocations
    'allocation-create-request.json':
        ('allocation.AllocationsController', 'post', _REQ),
    'allocation-create-request-2.json':
        ('allocation.AllocationsController', 'post', _REQ),
    'allocation-create-response.json':
        ('allocation.AllocationsController', 'post', _RESP),
    'allocation-show-response.json':
        ('allocation.AllocationsController', 'get_one', _RESP),
    'allocation-update-request.json':
        ('allocation.AllocationsController', 'patch', _REQ),
    'allocation-update-response.json':
        ('allocation.AllocationsController', 'patch', _RESP),
    'allocations-list-response.json':
        ('allocation.AllocationsController', 'get_all', _RESP),
    # bios
    'node-bios-list-response.json':
        ('bios.NodeBiosController', 'get_all', _RESP),
    'node-bios-list-details-response.json':
        ('bios.NodeBiosController', 'get_all', _RESP),
    'node-bios-detail-response.json':
        ('bios.NodeBiosController', 'get_one', _RESP),
    # chassis
    'chassis-create-request.json':
        ('chassis.ChassisController', 'post', _REQ),
    'chassis-list-response.json':
        ('chassis.ChassisController', 'get_all', _RESP),
    'chassis-list-details-response.json':
        ('chassis.ChassisController', 'detail', _RESP),
    'chassis-show-response.json':
        ('chassis.ChassisController', 'get_one', _RESP),
    'chassis-update-request.json':
        ('chassis.ChassisController', 'patch', _REQ),
    'chassis-update-response.json':
        ('chassis.ChassisController', 'patch', _RESP),
    # conductors
    'conductor-list-response.json':
        ('conductor.ConductorsController', 'get_all', _RESP),
    'conductor-list-details-response.json':
        ('conductor.ConductorsController', 'get_all', _RESP),
    'conductor-show-response.json':
        ('conductor.ConductorsController', 'get_one', _RESP),
    # deploy templates
    'deploy-template-create-request.json':
        ('deploy_template.DeployTemplatesController', 'post', _REQ),
    'deploy-template-create-response.json':
        ('deploy_template.DeployTemplatesController', 'post', _RESP),
    'deploy-template-list-response.json':
        ('deploy_template.DeployTemplatesController', 'get_all', _RESP),
    'deploy-template-detail-response.json':
        ('deploy_template.DeployTemplatesController', 'get_all', _RESP),
    'deploy-template-show-response.json':
        ('deploy_template.DeployTemplatesController', 'get_one', _RESP),
    'deploy-template-update-request.json':
        ('deploy_template.DeployTemplatesController', 'patch', _REQ),
    'deploy-template-update-response.json':
        ('deploy_template.DeployTemplatesController', 'patch', _RESP),
    # drivers
    'drivers-list-response.json':
        ('driver.DriversController', 'get_all', _RESP),
    'drivers-list-detail-response.json':
        ('driver.DriversController', 'get_all', _RESP),
    'driver-get-response.json':
        ('driver.DriversController', 'get_one', _RESP),
    'driver-property-response.json':
        ('driver.DriversController', 'properties', _RESP),
    'driver-logical-disk-properties-response.json':
        ('driver.DriverRaidController', 'logical_disk_properties', _RESP),
    # firmware
    'node-firmware-components-list-response.json':
        ('firmware.NodeFirmwareController', 'get_all', _RESP),
    # inspection rules
    'inspection-rule-create-request.json':
        ('inspection_rule.InspectionRuleController', 'post', _REQ),
    'inspection-rule-update-request.json':
        ('inspection_rule.InspectionRuleController', 'patch', _REQ),
    # portgroups
    'portgroup-create-request.json':
        ('portgroup.PortgroupsController', 'post', _REQ),
    'portgroup-create-response.json':
        ('portgroup.PortgroupsController', 'post', _RESP),
    'portgroup-list-response.json':
        ('portgroup.PortgroupsController', 'get_all', _RESP),
    'portgroup-list-detail-response.json':
        ('portgroup.PortgroupsController', 'detail', _RESP),
    'portgroup-update-request.json':
        ('portgroup.PortgroupsController', 'patch', _REQ),
    'portgroup-update-response.json':
        ('portgroup.PortgroupsController', 'patch', _RESP),
    'node-portgroup-list-response.json':
        ('portgroup.PortgroupsController', 'get_all', _RESP),
    'node-portgroup-detail-response.json':
        ('portgroup.PortgroupsController', 'detail', _RESP),
    # shards
    'shards-list-response.json':
        ('shard.ShardController', 'get_all', _RESP),
    # volume
    'volume-list-response.json':
        ('volume.VolumeController', 'get', _RESP),
    'volume-connector-create-request.json':
        ('volume_connector.VolumeConnectorsController', 'post', _REQ),
    'volume-connector-create-response.json':
        ('volume_connector.VolumeConnectorsController', 'post', _RESP),
    'volume-connector-list-response.json':
        ('volume_connector.VolumeConnectorsController', 'get_all', _RESP),
    'volume-connector-list-detail-response.json':
        ('volume_connector.VolumeConnectorsController', 'get_all', _RESP),
    'volume-connector-update-request.json':
        ('volume_connector.VolumeConnectorsController', 'patch', _REQ),
    'volume-connector-update-response.json':
        ('volume_connector.VolumeConnectorsController', 'patch', _RESP),
    'node-volume-connector-list-response.json':
        ('volume_connector.VolumeConnectorsController', 'get_all', _RESP),
    'node-volume-connector-detail-response.json':
        ('volume_connector.VolumeConnectorsController', 'get_all', _RESP),
    'volume-target-create-request.json':
        ('volume_target.VolumeTargetsController', 'post', _REQ),
    'volume-target-create-response.json':
        ('volume_target.VolumeTargetsController', 'post', _RESP),
    'volume-target-list-response.json':
        ('volume_target.VolumeTargetsController', 'get_all', _RESP),
    'volume-target-list-detail-response.json':
        ('volume_target.VolumeTargetsController', 'get_all', _RESP),
    'volume-target-update-request.json':
        ('volume_target.VolumeTargetsController', 'patch', _REQ),
    'volume-target-update-response.json':
        ('volume_target.VolumeTargetsController', 'patch', _RESP),
    'node-volume-target-list-response.json':
        ('volume_target.VolumeTargetsController', 'get_all', _RESP),
    'node-volume-target-detail-response.json':
        ('volume_target.VolumeTargetsController', 'get_all', _RESP),
}


# Samples whose controller method has no JSON schema yet, so they cannot be
# validated. Every sample file must be listed in either SAMPLES or here, so new
# samples are not silently left unchecked. Move an entry to SAMPLES once its
# controller method has a schema.
UNVALIDATED = {
    # API root
    'api-root-response.json',
    'api-v1-root-response.json',
    # inspection rule responses
    'inspection-rule-create-response.json',
    'inspection-rule-detail-response.json',
    'inspection-rule-list-response.json',
    'inspection-rule-show-response.json',
    'inspection-rule-update-response.json',
    # ramdisk lookup
    'lookup-node-response.json',
    # nodes
    'node-create-request-classic.json',
    'node-create-request-dynamic.json',
    'node-create-response.json',
    'node-get-boot-device-response.json',
    'node-get-state-response.json',
    'node-get-supported-boot-devices-response.json',
    'node-history-list-response.json',
    'node-indicators-get-state-response.json',
    'node-indicators-list-response.json',
    'node-indicators-set-state.json',
    'node-inject-nmi.json',
    'node-inventory-response.json',
    'node-maintenance-request.json',
    'node-set-active-state-deploy-steps.json',
    'node-set-active-state.json',
    'node-set-available-state.json',
    'node-set-boot-device.json',
    'node-set-boot-mode-bios.json',
    'node-set-boot-mode-uefi.json',
    'node-set-clean-state.json',
    'node-set-manage-state.json',
    'node-set-power-off.json',
    'node-set-provision-state.json',
    'node-set-raid-request.json',
    'node-set-secure-boot-off.json',
    'node-set-secure-boot-on.json',
    'node-set-service-state.json',
    'node-set-soft-power-off.json',
    'node-set-traits-request.json',
    'node-show-response.json',
    'node-traits-list-response.json',
    'node-update-driver-info-request.json',
    'node-update-driver-info-response.json',
    'node-update-driver.json',
    'node-validate-response.json',
    'node-vendor-passthru-response.json',
    'node-vif-attach-request.json',
    'node-vif-list-response.json',
    'node-vmedia-attach-request.json',
    'node-volume-list-response.json',
    'nodes-list-details-response.json',
    'nodes-list-response.json',
    # ports
    'node-port-detail-response.json',
    'node-port-list-response.json',
    'port-create-request.json',
    'port-create-response.json',
    'port-list-detail-response.json',
    'port-list-response.json',
    'port-update-request.json',
    'port-update-response.json',
    'portgroup-port-detail-response.json',
    'portgroup-port-list-response.json',
    # runbooks
    'runbook-create-request.json',
    'runbook-create-response.json',
    'runbook-detail-response.json',
    'runbook-list-response.json',
    'runbook-show-response.json',
    'runbook-update-request.json',
    'runbook-update-response.json',
}


# Samples known not to match their schema, with the reason. They are still
# validated, and the test fails once one matches so the entry gets removed.
KNOWN_FAILURES = {
    # The chassis controller emits ``nodes`` as a list wrapped in a tuple
    # (trailing comma in ``convert_with_links``) and the schema mirrors that,
    # while the samples document the intended flat list of links.
    'chassis-list-details-response.json': 'chassis nodes link nesting',
    'chassis-show-response.json': 'chassis nodes link nesting',
    'chassis-update-response.json': 'chassis nodes link nesting',
}


def _latest_schema(controller, method, attr):
    """Get the schema for the latest microversion.

    :returns: A tuple of the schema and its maximum microversion, which is
        None if it covers the latest microversion, or (None, None) if the
        method has no schemas.
    """
    cls = importutils.import_class(_V1 + controller)
    schemas = getattr(getattr(cls, method), attr, None)
    if schemas is None:
        return None, None
    # Schemas keeps (schema, min_version, max_version) sorted by version, so
    # the last entry is the newest one.
    schema, _min_version, max_version = schemas._schemas[-1]
    return schema, max_version


class TestApiRefSamples(base.TestCase):

    def test_mapped_samples_exist(self):
        missing = [s for s in sorted(set(SAMPLES) | UNVALIDATED)
                   if not os.path.exists(os.path.join(SAMPLES_DIR, s))]
        self.assertEqual([], missing)

    def test_all_samples_mapped(self):
        on_disk = {f for f in os.listdir(SAMPLES_DIR) if f.endswith('.json')}
        self.assertEqual([], sorted(UNVALIDATED.intersection(SAMPLES)),
                         'samples listed in both SAMPLES and UNVALIDATED')
        self.assertEqual([], sorted(on_disk - set(SAMPLES) - UNVALIDATED),
                         'samples missing from SAMPLES or UNVALIDATED')
        self.assertEqual([], sorted(set(KNOWN_FAILURES) - set(SAMPLES)),
                         'samples in KNOWN_FAILURES missing from SAMPLES')

    def test_samples_match_schemas(self):
        failures = []
        for sample, (controller, method, attr) in sorted(SAMPLES.items()):
            schema, max_version = _latest_schema(controller, method, attr)
            if schema is None:
                failures.append('%s: %s.%s has no %s'
                                % (sample, controller, method, attr))
                continue
            if max_version is not None:
                failures.append('%s: the newest %s of %s.%s ends at %s, '
                                'not the latest microversion'
                                % (sample, attr, controller, method,
                                   max_version))
                continue
            with open(os.path.join(SAMPLES_DIR, sample)) as f:
                body = json.load(f)
            try:
                validators.SchemaValidator(schema, is_body=True).validate(
                    body)
            except exception.InvalidParameterValue as e:
                if sample not in KNOWN_FAILURES:
                    failures.append('%s: %s' % (sample, e))
            else:
                if sample in KNOWN_FAILURES:
                    failures.append('%s: now matches its schema, remove it '
                                    'from KNOWN_FAILURES' % sample)
        self.assertEqual([], failures, '\n'.join(failures))
