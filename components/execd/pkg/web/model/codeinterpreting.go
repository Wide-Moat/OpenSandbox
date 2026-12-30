// Copyright 2025 The OpenSandbox Authors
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

package model

import (
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"strings"

	"github.com/go-playground/validator/v10"

	"github.com/alibaba/opensandbox/execd/pkg/jupyter/execute"
	"github.com/alibaba/opensandbox/execd/pkg/runtime"
)

type RunCodeRequest struct {
	Context CodeContext `json:"context,omitempty"`
	Code    string      `json:"code" validate:"required"`
}

func (r *RunCodeRequest) Validate() error {
	validate := validator.New()
	return validate.Struct(r)
}

type CodeContext struct {
	ID                 string `json:"id,omitempty"`
	CodeContextRequest `json:",inline"`
}

type CodeContextRequest struct {
	Language string `json:"language,omitempty"`
	Cwd      string `json:"cwd,omitempty"`
}

// RunCommandRequest selects shell text or native executable arguments.
type RunCommandRequest struct {
	Command    string   `json:"command,omitempty"`
	Argv       []string `json:"argv,omitempty"`
	Cwd        string   `json:"cwd,omitempty"`
	Background bool     `json:"background,omitempty"`
	// TimeoutMs caps execution duration; 0 uses server default.
	TimeoutMs int64 `json:"timeout,omitempty" validate:"omitempty,gte=1"`

	Uid  *uint32           `json:"uid,omitempty"`
	Gid  *uint32           `json:"gid,omitempty"`
	Envs map[string]string `json:"envs,omitempty"`
}

// UnmarshalJSON rejects missing, conflicting or null command inputs.
func (r *RunCommandRequest) UnmarshalJSON(data []byte) error {
	type request RunCommandRequest
	var decoded request
	if err := json.Unmarshal(data, &decoded); err != nil {
		return err
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(data, &fields); err != nil {
		return err
	}
	_, commandSet := fields["command"]
	_, argvSet := fields["argv"]
	if commandSet == argvSet || commandSet && decoded.Command == "" || argvSet && decoded.Argv == nil {
		return errors.New("exactly one of non-empty command or argv is required")
	}
	if argvSet {
		var args []json.RawMessage
		if err := json.Unmarshal(fields["argv"], &args); err != nil {
			return err
		}
		for _, arg := range args {
			if string(arg) == "null" {
				return errors.New("argv elements must be strings")
			}
		}
	}
	*r = RunCommandRequest(decoded)
	return nil
}

func (r *RunCommandRequest) Validate() error {
	if (r.Command != "") == (r.Argv != nil) {
		return errors.New("exactly one of command or argv is required")
	}
	if r.Argv != nil {
		if len(r.Argv) == 0 || r.Argv[0] == "" {
			return errors.New("argv must contain a non-empty executable")
		}
		for _, arg := range r.Argv {
			if strings.ContainsRune(arg, 0) {
				return errors.New("argv must not contain NUL")
			}
		}
	}
	validate := validator.New()
	if err := validate.Struct(r); err != nil {
		return err
	}
	if r.Gid != nil && r.Uid == nil {
		return errors.New("uid is required when gid is provided")
	}
	return runtime.ValidateCommandWorkingDir(r.Cwd, r.Envs)
}

type ServerStreamEventType string

const (
	StreamEventTypeInit     ServerStreamEventType = "init"
	StreamEventTypeStatus   ServerStreamEventType = "status"
	StreamEventTypeError    ServerStreamEventType = "error"
	StreamEventTypeStdout   ServerStreamEventType = "stdout"
	StreamEventTypeStderr   ServerStreamEventType = "stderr"
	StreamEventTypeResult   ServerStreamEventType = "result"
	StreamEventTypeComplete ServerStreamEventType = "execution_complete"
	StreamEventTypeCount    ServerStreamEventType = "execution_count"
	StreamEventTypePing     ServerStreamEventType = "ping"
)

// ServerStreamEvent is emitted to clients over SSE.
type ServerStreamEvent struct {
	Type           ServerStreamEventType `json:"type,omitempty"`
	Text           string                `json:"text,omitempty"`
	ExecutionCount int                   `json:"execution_count,omitempty"`
	ExecutionTime  int64                 `json:"execution_time,omitempty"`
	Timestamp      int64                 `json:"timestamp,omitempty"`
	Results        map[string]any        `json:"results,omitempty"`
	Error          *execute.ErrorOutput  `json:"error,omitempty"`
}

func (s ServerStreamEvent) ToJSON() []byte {
	bytes, _ := json.Marshal(s)
	return bytes
}

// Summary renders a lightweight string for execd's own log: lengths, never the
// text of an event, which is what a person ran or what it printed. An init
// event's text is the session or context id and a status event's is the kernel
// state; both are logged, so that later lines can be tied to the caller's.
func (s ServerStreamEvent) Summary() string {
	parts := []string{fmt.Sprintf("type=%s", s.Type)}
	switch {
	case s.Text == "":
	case s.Type == StreamEventTypeInit || s.Type == StreamEventTypeStatus:
		parts = append(parts, "text="+s.Text)
	default:
		parts = append(parts, fmt.Sprintf("text_bytes=%d", len(s.Text)))
	}
	if s.ExecutionTime > 0 {
		parts = append(parts, fmt.Sprintf("elapsed_ms=%d", s.ExecutionTime))
	}
	if len(s.Results) > 0 {
		parts = append(parts, fmt.Sprintf("results=%d", len(s.Results)))
	}
	if s.Error != nil {
		errLabel := s.Error.EName
		if errLabel == "" {
			errLabel = "error"
		}
		// A command's exit code is logged as it is; anything else can quote what
		// was run, digits included.
		if _, err := strconv.Atoi(s.Error.EValue); err == nil && s.Error.EName == "CommandExecError" {
			parts = append(parts, fmt.Sprintf("error=%s: %s", errLabel, s.Error.EValue))
		} else {
			parts = append(parts, fmt.Sprintf("error=%s evalue_bytes=%d", errLabel, len(s.Error.EValue)))
		}
	}
	return strings.Join(parts, " ")
}
