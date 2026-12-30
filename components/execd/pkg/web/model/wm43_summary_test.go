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

package model

import (
	"testing"

	"github.com/stretchr/testify/assert"

	"github.com/alibaba/opensandbox/execd/pkg/jupyter/execute"
)

// The summary is what execd logs for a stream event.
func TestWM43EventSummaryCarriesLengthsNotText(t *testing.T) {
	const text = "wm43-synthetic-letter"

	output := ServerStreamEvent{Type: StreamEventTypeStdout, Text: text}.Summary()
	assert.NotContains(t, output, text)
	assert.Contains(t, output, "text_bytes=21")

	raised := ServerStreamEvent{
		Type:  StreamEventTypeError,
		Error: &execute.ErrorOutput{EName: "ValueError", EValue: text},
	}.Summary()
	assert.NotContains(t, raised, text)
	assert.Contains(t, raised, "error=ValueError evalue_bytes=21")

	// Digits alone do not make an exit code: a raised exception's message can be a
	// person's number.
	number := ServerStreamEvent{
		Type:  StreamEventTypeError,
		Error: &execute.ErrorOutput{EName: "ValueError", EValue: "4111111111111111"},
	}.Summary()
	assert.NotContains(t, number, "4111111111111111")
	assert.Contains(t, number, "error=ValueError evalue_bytes=16")

	// The text of an init or status event is an id or a kernel state, not a
	// person's text, and it is what ties the later lines to the caller's context.
	started := ServerStreamEvent{Type: StreamEventTypeInit, Text: "0123abcd"}.Summary()
	assert.Contains(t, started, "type=init text=0123abcd")
	state := ServerStreamEvent{Type: StreamEventTypeStatus, Text: "busy"}.Summary()
	assert.Contains(t, state, "type=status text=busy")

	// A command's error value is its exit code, which support needs.
	exited := ServerStreamEvent{
		Type:  StreamEventTypeError,
		Error: &execute.ErrorOutput{EName: "CommandExecError", EValue: "127"},
	}.Summary()
	assert.Contains(t, exited, "error=CommandExecError: 127")
}
