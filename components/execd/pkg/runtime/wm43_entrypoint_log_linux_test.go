// Copyright 2026 The OpenSandbox Authors
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package runtime

import (
	"fmt"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

func TestWM43EntrypointArgumentsAreNotLogged(t *testing.T) {
	read := wm43CaptureLog(t)
	mp, err := launchEntrypoint([]string{"true", wm43Text})
	require.NoError(t, err)
	require.NoError(t, mp.Wait())

	logged := read()
	assert.NotContains(t, logged, wm43Text)
	assert.Contains(t, logged, fmt.Sprintf("init: user entrypoint started pid=%d args=%d", mp.pid(), 2))
}
