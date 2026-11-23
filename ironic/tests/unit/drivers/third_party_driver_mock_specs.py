# Copyright 2015 Intel Corporation
# All Rights Reserved.
# Copyright (c) 2021 Dell Inc. or its subsidiaries.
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

"""This module provides mock 'specs' for third party modules that can be used
when needing to mock those third party modules"""

REDFISH_SPEC = (
    'redfish',
)

# networking_generic_switch
NETWORKING_GENERIC_SWITCH_SPEC = (
    'devices',
    'config',
    'exceptions',
)
NETWORKING_GENERIC_SWITCH_DEVICES_SPEC = (
    'DEVICES',
    'device_manager',
    'get_devices',
    'utils',
)
NETWORKING_GENERIC_SWITCH_DEVICES_UTILS_SPEC = (
    'get_switch_device',
)
NETWORKING_GENERIC_SWITCH_CONFIG_SPEC = (
    'get_devices',
)
