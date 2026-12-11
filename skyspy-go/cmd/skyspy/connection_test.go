package main

import (
	"errors"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/skyspy/skyspy-go/internal/auth"
	"github.com/skyspy/skyspy-go/internal/config"
	"github.com/skyspy/skyspy-go/internal/testutil"
)

func withGlobals(t *testing.T) {
	t.Helper()
	oh, op, ot, ok, ou, ops := host, port, useTLS, apiKey, loginUsername, loginPasswordStdin
	t.Cleanup(func() { host, port, useTLS, apiKey, loginUsername, loginPasswordStdin = oh, op, ot, ok, ou, ops })
}

func startMockServer(t *testing.T) *testutil.MockServer {
	t.Helper()
	server := testutil.NewMockServer()
	if err := server.Start(0); err != nil {
		t.Fatalf("start mock server: %v", err)
	}
	t.Cleanup(func() { _ = server.Stop() })
	return server
}

// --api-key and --tls must be accepted by every subcommand, not just the root.
func TestConnectionFlagsArePersistent(t *testing.T) {
	for _, name := range []string{"api-key", "tls", "host", "port"} {
		if rootCmd.PersistentFlags().Lookup(name) == nil {
			t.Errorf("--%s is not a persistent flag", name)
		}
	}
	for _, sub := range []string{"radio", "radio-pro", "airband", "login", "logout"} {
		cmd, _, err := rootCmd.Find([]string{sub})
		if err != nil || cmd == nil {
			t.Fatalf("subcommand %s not found", sub)
		}
		for _, name := range []string{"api-key", "tls"} {
			if cmd.InheritedFlags().Lookup(name) == nil {
				t.Errorf("%s does not accept --%s", sub, name)
			}
		}
	}
	if def := rootCmd.PersistentFlags().Lookup("tls").DefValue; def != "false" {
		t.Errorf("--tls default = %s, want false (plain HTTP dev server)", def)
	}
}

func TestApplyConnectionFlags(t *testing.T) {
	withGlobals(t)

	cfg := config.DefaultConfig()
	host, port, useTLS = "", 0, false
	applyConnectionFlags(nil, cfg)
	if cfg.Connection.Host != "localhost" || cfg.Connection.Port != 8000 || cfg.Connection.TLS {
		t.Errorf("no flags should leave defaults: %+v", cfg.Connection)
	}
	if got := serverURL(cfg); got != "http://localhost:8000" {
		t.Errorf("serverURL = %q", got)
	}

	host, port, useTLS = "radar.example.com", 443, true
	applyConnectionFlags(nil, cfg)
	if got := serverURL(cfg); got != "https://radar.example.com:443" {
		t.Errorf("serverURL = %q", got)
	}

	// A saved tls=true stays on when the flag is absent.
	saved := config.DefaultConfig()
	saved.Connection.TLS = true
	host, port, useTLS = "", 0, false
	applyConnectionFlags(nil, saved)
	if !saved.Connection.TLS {
		t.Error("saved TLS setting was dropped")
	}
}

func TestRadioAuthProvider(t *testing.T) {
	withGlobals(t)
	_, cleanup := testutil.TempConfigDirWithEnv()
	defer cleanup()

	server := startMockServer(t)
	cfg := config.DefaultConfig()
	cfg.Connection.Host = "localhost"
	cfg.Connection.Port = server.Port()

	// Public server, no credentials: anonymous.
	apiKey = ""
	provider, err := radioAuthProvider(cfg)
	if err != nil || provider != nil {
		t.Errorf("public: provider=%v err=%v", provider != nil, err)
	}

	// Auth required, no credentials: clear error instead of a silent dead feed.
	server.SetAuthMode(testutil.AuthModeAPIKey)
	if _, err := radioAuthProvider(cfg); !errors.Is(err, errAuthRequired) {
		t.Errorf("auth required: err = %v", err)
	}

	// --api-key is honored by the radio commands.
	apiKey = "sk_radio_key"
	provider, err = radioAuthProvider(cfg)
	if err != nil || provider == nil {
		t.Fatalf("with api key: provider=%v err=%v", provider != nil, err)
	}
	if header, _ := provider(); header != "ApiKey sk_radio_key" {
		t.Errorf("header = %q", header)
	}
}

// `skyspy login` against an SSO-only server must return immediately with
// guidance pointing at API keys - it used to wait 5 minutes for a browser
// callback the server can never deliver.
func TestRunLogin_OIDCOnlyFailsFast(t *testing.T) {
	withGlobals(t)
	_, cleanup := testutil.TempConfigDirWithEnv()
	defer cleanup()

	server := startMockServer(t)
	server.SetAuthMode(testutil.AuthModeOIDC)
	server.SetOIDCProviderName("MyCompany SSO")
	host, port, useTLS, apiKey = "localhost", server.Port(), false, ""

	var err error
	done := make(chan struct{})
	var output string
	go func() {
		output = testutil.CaptureOutput(func() { err = runLogin(loginCmd, nil) })
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("login hung on an OIDC-only server")
	}

	if !errors.Is(err, auth.ErrOIDCLoginUnsupported) {
		t.Fatalf("err = %v", err)
	}
	if !strings.Contains(output, "MyCompany SSO") || !strings.Contains(output, "--api-key") {
		t.Errorf("output lacks guidance:\n%s", output)
	}
}

func TestRunLogin_UsernamePassword(t *testing.T) {
	withGlobals(t)
	_, cleanup := testutil.TempConfigDirWithEnv()
	defer cleanup()

	server := startMockServer(t)
	server.SetAuthMode(testutil.AuthModeOIDC)
	server.SetLocalAuthEnabled(true)
	server.AddUser("alice", "correct-horse")
	host, port, useTLS, apiKey = "localhost", server.Port(), false, ""
	loginUsername, loginPasswordStdin = "alice", false

	// Wrong password: error from the server, nothing stored, password not echoed.
	t.Setenv("SKYSPY_PASSWORD", "wrong-password")
	var err error
	output := testutil.CaptureOutput(func() { err = runLogin(loginCmd, nil) })
	if err == nil || !strings.Contains(err.Error(), "Invalid credentials") {
		t.Fatalf("wrong password: err = %v", err)
	}
	if strings.Contains(output+err.Error(), "wrong-password") {
		t.Error("password leaked into output")
	}

	t.Setenv("SKYSPY_PASSWORD", "correct-horse")
	output = testutil.CaptureOutput(func() { err = runLogin(loginCmd, nil) })
	if err != nil {
		t.Fatalf("login failed: %v\n%s", err, output)
	}
	if !strings.Contains(output, "Successfully authenticated as alice") {
		t.Errorf("output:\n%s", output)
	}
	if strings.Contains(output, "correct-horse") {
		t.Error("password leaked into output")
	}

	// The stored token file must be private.
	home, _ := os.UserHomeDir()
	entries, readErr := os.ReadDir(home + "/.config/skyspy/credentials")
	if readErr != nil || len(entries) == 0 {
		t.Fatalf("no stored credentials: %v", readErr)
	}
	for _, e := range entries {
		info, _ := e.Info()
		if perm := info.Mode().Perm(); perm&0o077 != 0 {
			t.Errorf("credential file %s has mode %o, want 0600", e.Name(), perm)
		}
	}

	// A second login reports the existing session.
	output = testutil.CaptureOutput(func() { err = runLogin(loginCmd, nil) })
	if err != nil || !strings.Contains(output, "Already authenticated as alice") {
		t.Errorf("second login: err=%v output:\n%s", err, output)
	}
}

func TestReadCredentials_NonInteractive(t *testing.T) {
	withGlobals(t)

	pipe := func(content string) *os.File {
		r, w, err := os.Pipe()
		if err != nil {
			t.Fatal(err)
		}
		_, _ = w.WriteString(content)
		_ = w.Close()
		t.Cleanup(func() { _ = r.Close() })
		return r
	}

	t.Setenv("SKYSPY_PASSWORD", "")

	loginUsername, loginPasswordStdin = "", false
	if _, _, err := readCredentials(pipe("")); err == nil || !strings.Contains(err.Error(), "--username") {
		t.Errorf("missing username: %v", err)
	}

	loginUsername, loginPasswordStdin = "bob", false
	if _, _, err := readCredentials(pipe("")); err == nil || !strings.Contains(err.Error(), "--password-stdin") {
		t.Errorf("missing password source: %v", err)
	}

	loginUsername, loginPasswordStdin = "bob", true
	u, p, err := readCredentials(pipe("pa ss\r\n"))
	if err != nil || u != "bob" || p != "pa ss" {
		t.Errorf("stdin password: %q %q %v", u, p, err)
	}
	if _, _, err := readCredentials(pipe("\n")); !errors.Is(err, auth.ErrPasswordRequired) {
		t.Errorf("empty password: %v", err)
	}
	if _, _, err := readCredentials(pipe("")); err == nil {
		t.Error("EOF on stdin should be an error")
	}
}
