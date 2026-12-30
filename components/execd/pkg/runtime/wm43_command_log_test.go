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

//go:build !windows

package runtime

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/alibaba/opensandbox/execd/pkg/jupyter/execute"
	"github.com/alibaba/opensandbox/execd/pkg/log"
)

// wm43Text stands for what a person put into a command. It is synthetic.
const wm43Text = "wm43-synthetic-letter"

// wm43CaptureLog sends execd's own log to a file and returns a reader of it.
func wm43CaptureLog(t *testing.T) func() string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "execd.log")
	t.Setenv("EXECD_LOG_FILE", path)
	log.Init(6)
	t.Cleanup(func() {
		_ = os.Unsetenv("EXECD_LOG_FILE")
		log.Init(6)
	})
	return func() string {
		data, err := os.ReadFile(path)
		require.NoError(t, err)
		return string(data)
	}
}

func TestWM43CommandIsLoggedByIDAndLength(t *testing.T) {
	code := "echo " + wm43Text
	for name, language := range map[string]Language{"foreground": Command, "background": BackgroundCommand} {
		t.Run(name, func(t *testing.T) {
			read := wm43CaptureLog(t)
			c := NewController("", "")
			var id string
			req := &ExecuteCodeRequest{
				Language: language,
				Code:     code,
				Cwd:      t.TempDir(),
				Timeout:  10 * time.Second,
				Hooks: ExecuteResultHook{
					OnExecuteInit:     func(session string) { id = session },
					OnExecuteStdout:   func(string) {},
					OnExecuteStderr:   func(string) {},
					OnExecuteError:    func(*execute.ErrorOutput) {},
					OnExecuteComplete: func(time.Duration) {},
				},
			}
			require.NoError(t, c.Execute(req))
			require.Eventually(t, func() bool {
				status, err := c.GetCommandStatus(id)
				return err == nil && !status.Running
			}, 10*time.Second, 20*time.Millisecond)

			logged := read()
			assert.NotContains(t, logged, wm43Text)
			assert.Contains(t, logged, fmt.Sprintf("command: received id=%s bytes=%d", id, len(code)))
		})
	}
}

func TestWM43FailedCommandKeepsItsIDAndExitStatus(t *testing.T) {
	read := wm43CaptureLog(t)
	c := NewController("", "")
	var id string
	req := &ExecuteCodeRequest{
		Language: Command,
		Code:     "exit 7 # " + wm43Text,
		Cwd:      t.TempDir(),
		Timeout:  10 * time.Second,
		Hooks: ExecuteResultHook{
			OnExecuteInit:     func(session string) { id = session },
			OnExecuteStdout:   func(string) {},
			OnExecuteStderr:   func(string) {},
			OnExecuteError:    func(*execute.ErrorOutput) {},
			OnExecuteComplete: func(time.Duration) {},
		},
	}
	require.NoError(t, c.Execute(req))

	logged := read()
	assert.NotContains(t, logged, wm43Text)
	assert.Contains(t, logged, fmt.Sprintf("command: run failed id=%s: exit status 7", id))
}

func TestWM43BashSessionErrorsNameTheSessionNotTheCommand(t *testing.T) {
	cases := map[string]struct {
		code    string
		timeout time.Duration
		want    string
	}{
		"exit code": {code: "exit 3 # " + wm43Text, timeout: 10 * time.Second, want: "command error"},
		"timeout":   {code: "sleep 5 # " + wm43Text, timeout: 300 * time.Millisecond, want: "timeout after"},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			read := wm43CaptureLog(t)
			c := NewController("", "")
			session, err := c.CreateBashSession(&CreateContextRequest{})
			require.NoError(t, err)
			t.Cleanup(func() { _ = c.DeleteBashSession(session) })

			// The timeout case returns an error, the exit code case does not;
			// only what was logged is under test.
			_ = c.RunInBashSession(context.Background(), &ExecuteCodeRequest{
				Context: session,
				Code:    tc.code,
				Timeout: tc.timeout,
				Hooks: ExecuteResultHook{
					OnExecuteStdout:   func(string) {},
					OnExecuteError:    func(*execute.ErrorOutput) {},
					OnExecuteComplete: func(time.Duration) {},
				},
			})

			logged := read()
			assert.NotContains(t, logged, wm43Text)
			assert.Contains(t, logged, tc.want)
			assert.Contains(t, logged, fmt.Sprintf("id=%s bytes=%d", session, len(tc.code)))
		})
	}
}
