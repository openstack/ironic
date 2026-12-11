# Copyright (c) 2013 Hewlett-Packard Development Company, L.P.
# All Rights Reserved.
#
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

import os
import threading

from oslo_service import backend
backend.init_backend(backend.BackendType.THREADING)

from ironic.common import i18n  # noqa

# Native service threads import drivers and their dependencies at startup.
# A 128 KiB stack is insufficient for these imports with Python 3.14, causing
# RecursionError or a parser stack overflow. Use 256 KiB by default, retaining
# IRONIC_THREAD_STACK_SIZE as an override (0 selects the platform default).
threading.stack_size(
    int(os.environ.get('IRONIC_THREAD_STACK_SIZE', 262144)))
i18n.install('ironic')
