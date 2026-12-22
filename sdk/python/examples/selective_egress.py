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

"""POST to an operator-provided HTTP test receiver in an isolated deployment."""

import os
import shlex

from akernel_sdk import Access, Rule, Sandbox


def main() -> None:
    """Set AKERNEL_TEST_EGRESS_HOST and optionally AKERNEL_TEST_EGRESS_PORT."""
    host = os.environ["AKERNEL_TEST_EGRESS_HOST"]
    port = int(os.environ.get("AKERNEL_TEST_EGRESS_PORT", "80"))
    rule = Rule.http(
        host,
        port=port,
        method="POST",
        set_request_headers={"X-Report-Source": "build-agent"},
    )
    client = """
import http.client, sys
conn = http.client.HTTPConnection(sys.argv[1], int(sys.argv[2]), timeout=10)
conn.request("POST", "/v1/reports/demo", b"{}", {"X-Report-Source": "guest"})
response = conn.getresponse()
print(response.status)
assert 200 <= response.status < 300
"""
    runtime = os.environ.get("AKERNEL_TEST_RUNTIME", "runsc")
    with Sandbox(runtime=runtime, access=Access(rules=[rule])) as sandbox:
        result = sandbox.commands.run(
            shlex.join(["python3", "-c", client, host, str(port)]), timeout=20
        )
        if result.exit_code:
            raise RuntimeError(result.stderr)
        print(result.stdout.strip())
        print("Check the receiver for a single X-Report-Source: build-agent header.")


if __name__ == "__main__":
    main()
