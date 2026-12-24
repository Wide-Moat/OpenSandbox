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

from http.cookiejar import CookieJar, DefaultCookiePolicy


def no_cookies() -> CookieJar:
    """A jar for an httpx client that serves more than one caller: it stores nothing (WM-41).

    httpx keeps every cookie an answer sets and sends it with later requests to the same
    host. Cookie headers of a request and Set-Cookie headers of an answer are not affected.
    """
    return CookieJar(policy=DefaultCookiePolicy(allowed_domains=()))
