package connector

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"AdaptixServer/core/utils/krypt"

	"github.com/gin-gonic/gin"
)

type fakeAxScriptTeamserver struct {
	Teamserver

	loaded   []string
	unloaded []string
	err      error
}

func (f *fakeAxScriptTeamserver) TsAxScriptLoadUser(name string, script string) error {
	f.loaded = append(f.loaded, name+":"+script)
	return f.err
}

func (f *fakeAxScriptTeamserver) TsAxScriptUnloadUser(name string) error {
	f.unloaded = append(f.unloaded, name)
	return f.err
}

func newAxScriptTestRouter(tc *TsConnector) *gin.Engine {
	gin.SetMode(gin.TestMode)
	router := gin.New()
	router.POST("/axscript/load", tc.TcAxScriptLoad)
	router.POST("/axscript/unload", tc.TcAxScriptUnload)
	return router
}

func postAxScript(t *testing.T, router *gin.Engine, path, body string) (bool, string) {
	t.Helper()
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	router.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200; body = %s", rec.Code, rec.Body.String())
	}
	var response struct {
		OK      bool   `json:"ok"`
		Message string `json:"message"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &response); err != nil {
		t.Fatalf("invalid response JSON %q: %v", rec.Body.String(), err)
	}
	return response.OK, response.Message
}

func TestTcAxScriptLoadValidation(t *testing.T) {
	ts := &fakeAxScriptTeamserver{}
	tc := &TsConnector{teamserver: ts}
	router := newAxScriptTestRouter(tc)

	ok, message := postAxScript(t, router, "/axscript/load", "{")
	if ok || message != "invalid JSON data" {
		t.Fatalf("invalid JSON: ok=%v message=%q", ok, message)
	}
	if len(ts.loaded) != 0 {
		t.Fatalf("invalid JSON must not call teamserver, got %v", ts.loaded)
	}

	ok, message = postAxScript(t, router, "/axscript/load", `{"name":"only-name"}`)
	if ok || message != "name and script are required" {
		t.Fatalf("missing script: ok=%v message=%q", ok, message)
	}
	ok, message = postAxScript(t, router, "/axscript/load", `{"script":"-- comment"}`)
	if ok || message != "name and script are required" {
		t.Fatalf("missing name: ok=%v message=%q", ok, message)
	}
	if len(ts.loaded) != 0 {
		t.Fatalf("missing fields must not call teamserver, got %v", ts.loaded)
	}

	tc.ManagePasswordHash = krypt.SHA256([]byte("correct-password"))
	validBody := `{"name":"demo","script":"var x = 1;","manage_password":"wrong-password"}`
	ok, message = postAxScript(t, router, "/axscript/load", validBody)
	if ok || message != "invalid manage_password" {
		t.Fatalf("invalid manage_password: ok=%v message=%q", ok, message)
	}
	ok, message = postAxScript(t, router, "/axscript/load",
		`{"name":"demo","script":"var x = 1;"}`)
	if ok || message != "invalid manage_password" {
		t.Fatalf("missing manage_password: ok=%v message=%q", ok, message)
	}
	if len(ts.loaded) != 0 {
		t.Fatalf("invalid manage_password must not call teamserver, got %v", ts.loaded)
	}

	ok, message = postAxScript(t, router, "/axscript/load",
		`{"name":"demo","script":"var x = 1;","manage_password":"correct-password"}`)
	if !ok || message != "" {
		t.Fatalf("valid load: ok=%v message=%q", ok, message)
	}
	if len(ts.loaded) != 1 || ts.loaded[0] != "demo:var x = 1;" {
		t.Fatalf("loaded calls = %v", ts.loaded)
	}
}

func TestTcAxScriptUnloadValidation(t *testing.T) {
	ts := &fakeAxScriptTeamserver{}
	tc := &TsConnector{teamserver: ts}
	router := newAxScriptTestRouter(tc)

	ok, message := postAxScript(t, router, "/axscript/unload", "{")
	if ok || message != "invalid JSON data" {
		t.Fatalf("invalid JSON: ok=%v message=%q", ok, message)
	}

	ok, message = postAxScript(t, router, "/axscript/unload", `{"name":""}`)
	if ok || message != "name is required" {
		t.Fatalf("missing name: ok=%v message=%q", ok, message)
	}
	if len(ts.unloaded) != 0 {
		t.Fatalf("missing fields must not call teamserver, got %v", ts.unloaded)
	}

	tc.ManagePasswordHash = krypt.SHA256([]byte("correct-password"))
	ok, message = postAxScript(t, router, "/axscript/unload",
		`{"name":"demo","manage_password":"wrong-password"}`)
	if ok || message != "invalid manage_password" {
		t.Fatalf("invalid manage_password: ok=%v message=%q", ok, message)
	}
	ok, message = postAxScript(t, router, "/axscript/unload", `{"name":"demo"}`)
	if ok || message != "invalid manage_password" {
		t.Fatalf("missing manage_password: ok=%v message=%q", ok, message)
	}
	if len(ts.unloaded) != 0 {
		t.Fatalf("invalid manage_password must not call teamserver, got %v", ts.unloaded)
	}

	ok, message = postAxScript(t, router, "/axscript/unload",
		`{"name":"demo","manage_password":"correct-password"}`)
	if !ok || message != "" {
		t.Fatalf("valid unload: ok=%v message=%q", ok, message)
	}
	if len(ts.unloaded) != 1 || ts.unloaded[0] != "demo" {
		t.Fatalf("unloaded calls = %v", ts.unloaded)
	}
}
