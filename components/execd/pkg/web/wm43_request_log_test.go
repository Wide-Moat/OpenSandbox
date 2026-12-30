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

package web

import (
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"testing"

	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/alibaba/opensandbox/execd/pkg/log"
)

// A query carries file paths, search words and whatever a proxied application
// was asked: execd's own log names the request's path only. All of it is synthetic.
func TestWM43RequestLinesCarryNoQueryString(t *testing.T) {
	const text = "wm43-synthetic-letter"

	logFile := filepath.Join(t.TempDir(), "execd.log")
	t.Setenv("EXECD_LOG_FILE", logFile)
	log.Init(6)
	t.Cleanup(func() {
		_ = os.Unsetenv("EXECD_LOG_FILE")
		log.Init(6)
	})
	gin.SetMode(gin.TestMode)

	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(r.URL.RawQuery))
	}))
	defer backend.Close()
	backendURL, err := url.Parse(backend.URL)
	require.NoError(t, err)
	_, port, err := net.SplitHostPort(backendURL.Host)
	require.NoError(t, err)

	listener, err := net.Listen("tcp", "127.0.0.1:0")
	require.NoError(t, err)
	_, closedPort, err := net.SplitHostPort(listener.Addr().String())
	require.NoError(t, err)
	require.NoError(t, listener.Close())

	router := gin.New()
	router.Use(logMiddleware(), ProxyMiddleware())
	router.GET("/files/download", func(c *gin.Context) { c.Status(http.StatusOK) })
	server := httptest.NewServer(router)
	defer server.Close()

	for _, path := range []string{"/files/download", "/proxy/" + port + "/search", "/proxy/" + closedPort + "/search"} {
		resp, err := server.Client().Get(server.URL + path + "?q=" + text)
		require.NoError(t, err)
		require.NoError(t, resp.Body.Close())
	}

	data, err := os.ReadFile(logFile)
	require.NoError(t, err)
	logged := string(data)
	assert.NotContains(t, logged, text)
	assert.Contains(t, logged, "http: GET /files/download")
	assert.Contains(t, logged, "proxy: GET /proxy/"+port+"/search -> 127.0.0.1:"+port)
	assert.Contains(t, logged, "(request: GET /proxy/"+closedPort+"/search)")
}
