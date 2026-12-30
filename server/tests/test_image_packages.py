# Copyright 2026 The OpenSandbox Authors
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
"""What the server image carries besides the server: packages with a published security fix."""

import re
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]


def _runtime_stage() -> str:
    stages = re.split(r"(?m)^FROM ", (SERVER / "Dockerfile").read_text())
    runtime = [stage for stage in stages if stage.split("\n", 1)[0].endswith(" AS runtime")]
    assert len(runtime) == 1
    lines = [line for line in runtime[0].splitlines() if not line.lstrip().startswith("#")]
    return "\n".join(lines)


def test_runtime_image_takes_the_distribution_security_updates() -> None:
    stage = _runtime_stage()
    assert "apt-get upgrade -y" in stage
    # Without a value that changes per commit the build cache keeps the first upgrade for ever.
    assert stage.index("ARG VERSION") < stage.index("apt-get upgrade -y")


def test_runtime_image_drops_the_base_interpreters_setuptools() -> None:
    # The server runs from /app/.venv. The base image's setuptools only brings its vendored copies.
    stage = _runtime_stage()
    removal = "/usr/local/bin/python -m pip uninstall -y setuptools"
    assert removal in stage


def test_locked_oauthlib_has_the_security_fix() -> None:
    lock = (SERVER / "uv.lock").read_text()
    match = re.search(r'(?m)^name = "oauthlib"\nversion = "([\d.]+)"$', lock)
    assert match
    assert tuple(int(part) for part in match.group(1).split(".")) >= (4, 0, 1)
