# Copyright (c) 2026 Ant Group Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Backend-neutral resource discovery through the public AKernel API."""

import math

from ._resource_api import parse_resource_nodes, query_resource_view
from .types import NodeInfo


def resources() -> list[NodeInfo]:
    """Return cluster resources through stable AKernel value types."""

    return parse_resource_nodes(query_resource_view())

def admits_storage(node: NodeInfo, storage_mb: int) -> bool:
    """Check ADX's published disk ceiling before requesting a pinned reservation."""
    if type(storage_mb) is not int or storage_mb < 1:
        return False
    return all(
        type(value) in (int, float) and math.isfinite(value) and storage_mb <= value
        for value in (node.capacity.get("Disk", 0), node.allocatable.get("Disk", 0))
    )
