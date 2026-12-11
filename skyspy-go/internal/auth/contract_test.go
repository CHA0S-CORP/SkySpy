package auth

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/skyspy/skyspy-go/internal/testutil"
)

// These tests pin the client to the server's real auth contract
// (simplejwt: {"refresh"} in, {"access","refresh"} out; JWT exp for expiry).

func mockAPI(t *testing.T) (*testutil.MockServer, string) {
	t.Helper()
	mock := testutil.NewMockServer()
	srv := httptest.NewServer(mock.Handler())
	t.Cleanup(srv.Close)
	return mock, srv.URL
}

func TestRefreshAccessToken_SendsRefreshInBody(t *testing.T) {
	var gotBody map[string]string
	var gotAuth, gotContentType string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("Authorization")
		gotContentType = r.Header.Get("Content-Type")
		raw, _ := io.ReadAll(r.Body)
		_ = json.Unmarshal(raw, &gotBody)
		_, _ = w.Write([]byte(`{"access":"new-access","refresh":"new-refresh"}`))
	}))
	defer srv.Close()

	resp, err := RefreshAccessToken(srv.URL, "the-refresh-token")
	if err != nil {
		t.Fatal(err)
	}
	if gotBody["refresh"] != "the-refresh-token" {
		t.Errorf("body = %v, want refresh token in JSON body", gotBody)
	}
	if gotAuth != "" {
		t.Errorf("refresh token must not be sent as an Authorization header (got %q)", gotAuth)
	}
	if gotContentType != "application/json" {
		t.Errorf("Content-Type = %q", gotContentType)
	}
	if resp.AccessToken != "new-access" || resp.RefreshToken != "new-refresh" {
		t.Errorf("resp = %+v", resp)
	}
}

func TestRefreshAccessToken_AgainstMockServer(t *testing.T) {
	mock, base := mockAPI(t)
	mock.AddValidRefreshToken("good-refresh")

	resp, err := RefreshAccessToken(base, "good-refresh")
	if err != nil {
		t.Fatal(err)
	}
	if _, ok := TokenExpiry(resp.AccessToken); !ok {
		t.Error("issued access token should carry a readable exp claim")
	}
	if resp.RefreshToken == "" || resp.RefreshToken == "good-refresh" {
		t.Errorf("expected a rotated refresh token, got %q", resp.RefreshToken)
	}

	if _, err := RefreshAccessToken(base, "bogus"); err == nil ||
		!strings.Contains(err.Error(), "401") || !strings.Contains(err.Error(), "Invalid or expired") {
		t.Errorf("bad refresh token: err = %v", err)
	}
}

func TestRefreshAccessToken_Errors(t *testing.T) {
	cases := map[string]http.HandlerFunc{
		"invalid json": func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte("not json")) },
		"no access":    func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte(`{"refresh":"r"}`)) },
		"legacy shape": func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte(`{"access_token":"a"}`)) },
		"status": func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusInternalServerError)
		},
		"detail": func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte(`{"detail":"Token is blacklisted"}`))
		},
	}
	for name, handler := range cases {
		t.Run(name, func(t *testing.T) {
			srv := httptest.NewServer(handler)
			defer srv.Close()
			if _, err := RefreshAccessToken(srv.URL, "r"); err == nil {
				t.Error("expected error")
			} else if name == "detail" && !strings.Contains(err.Error(), "blacklisted") {
				t.Errorf("server detail not surfaced: %v", err)
			}
		})
	}
	if _, err := RefreshAccessToken("http://127.0.0.1:1", "r"); err == nil {
		t.Error("expected connection error")
	}
	if _, err := RefreshAccessToken("http://bad\x00host", "r"); err == nil {
		t.Error("expected request construction error")
	}
}

func TestTokenExpiry(t *testing.T) {
	want := time.Now().Add(42 * time.Minute).Truncate(time.Second)
	got, ok := TokenExpiry(testutil.MakeJWT("access", want))
	if !ok || !got.Equal(want) {
		t.Errorf("TokenExpiry = %v %v, want %v", got, ok, want)
	}
	for _, bad := range []string{
		"", "opaque-token", "a.b", "a.!!!.c",
		"a.bm90IGpzb24.c",     // payload "not json"
		"a.eyJzdWIiOiJ4In0.c", // {"sub":"x"} - no exp
		"a.eyJleHAiOjB9.c",    // {"exp":0}
	} {
		if _, ok := TokenExpiry(bad); ok {
			t.Errorf("TokenExpiry(%q) ok, want false", bad)
		}
	}
}

func TestManager_RefreshUsesJWTExpiry(t *testing.T) {
	mock, base := mockAPI(t)
	mock.AddValidRefreshToken("r1")

	store := newMockTokenStore()
	m := &Manager{
		baseURL:    base,
		host:       "h:1",
		config:     &AuthConfig{AuthMode: "hybrid", AuthEnabled: true},
		tokenStore: store,
		tokens: &TokenSet{
			AccessToken: "stale", RefreshToken: "r1",
			ExpiresAt: time.Now().Add(-time.Hour), Host: "h:1",
		},
	}

	token, err := m.GetAccessToken()
	if err != nil {
		t.Fatal(err)
	}
	if token == "stale" {
		t.Fatal("token was not refreshed")
	}
	// The mock issues 1h access tokens; expiry must come from the JWT.
	if d := time.Until(m.tokens.ExpiresAt); d < 55*time.Minute || d > 65*time.Minute {
		t.Errorf("expiry in %v, want ~1h from the exp claim", d)
	}
	if saved := store.tokens["h:1"]; saved == nil || saved.RefreshToken == "r1" {
		t.Error("rotated refresh token must be persisted")
	}
}

func TestManager_LoginWithPassword(t *testing.T) {
	mock, base := mockAPI(t)
	mock.SetAuthMode(testutil.AuthModeOIDC)
	mock.SetLocalAuthEnabled(true)
	mock.AddUser("alice", "s3cret")

	store := newMockTokenStore()
	m := &Manager{
		baseURL:    base,
		host:       "h:1",
		config:     &AuthConfig{AuthMode: "hybrid", AuthEnabled: true, LocalAuthEnabled: true},
		tokenStore: store,
	}

	err := m.LoginWithPassword(context.Background(), "alice", "wrong")
	if err == nil || !strings.Contains(err.Error(), "Invalid credentials") {
		t.Fatalf("wrong password: err = %v", err)
	}
	if strings.Contains(err.Error(), "wrong") {
		t.Errorf("error leaks the password: %v", err)
	}
	if m.IsAuthenticated() {
		t.Error("must not be authenticated after a failed login")
	}

	if err := m.LoginWithPassword(context.Background(), "alice", "s3cret"); err != nil {
		t.Fatal(err)
	}
	if !m.IsAuthenticated() || m.GetUsername() != "alice" {
		t.Errorf("authenticated=%v username=%q", m.IsAuthenticated(), m.GetUsername())
	}
	saved := store.tokens["h:1"]
	if saved == nil || saved.AccessToken == "" || saved.RefreshToken == "" {
		t.Fatalf("tokens not saved: %+v", saved)
	}
	if d := time.Until(saved.ExpiresAt); d < 55*time.Minute || d > 65*time.Minute {
		t.Errorf("expiry in %v, want ~1h", d)
	}
	header, err := m.GetAuthHeader()
	if err != nil || header != "Bearer "+saved.AccessToken {
		t.Errorf("header = %q err=%v", header, err)
	}
}

func TestManager_LoginWithPassword_Preconditions(t *testing.T) {
	ctx := context.Background()

	oidcOnly := createTestManager(&AuthConfig{AuthEnabled: true, OIDCEnabled: true}, nil, "")
	if err := oidcOnly.LoginWithPassword(ctx, "u", "p"); !errors.Is(err, ErrOIDCLoginUnsupported) {
		t.Errorf("oidc only: %v", err)
	}
	none := createTestManager(&AuthConfig{AuthEnabled: true}, nil, "")
	if err := none.LoginWithPassword(ctx, "u", "p"); err == nil {
		t.Error("expected error when local auth is disabled")
	}
	local := createTestManager(&AuthConfig{AuthEnabled: true, LocalAuthEnabled: true}, nil, "")
	if err := local.LoginWithPassword(ctx, "", "p"); !errors.Is(err, ErrPasswordRequired) {
		t.Errorf("empty username: %v", err)
	}
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	if err := local.LoginWithPassword(canceled, "u", "p"); !errors.Is(err, context.Canceled) {
		t.Errorf("canceled ctx: %v", err)
	}
	if err := local.Login(canceled); !errors.Is(err, context.Canceled) {
		t.Errorf("Login canceled ctx: %v", err)
	}
}

func TestManager_LoginWithPassword_SaveError(t *testing.T) {
	mock, base := mockAPI(t)
	mock.SetLocalAuthEnabled(true)
	mock.AddUser("alice", "pw")
	m := &Manager{
		baseURL:    base,
		host:       "h:1",
		config:     &AuthConfig{AuthEnabled: true, LocalAuthEnabled: true},
		tokenStore: &errorTokenStore{},
	}
	if err := m.LoginWithPassword(context.Background(), "alice", "pw"); err == nil ||
		!strings.Contains(err.Error(), "failed to save tokens") {
		t.Errorf("err = %v", err)
	}
}

// The OIDC-only case must fail immediately with actionable guidance instead
// of opening a browser and waiting minutes for a callback that cannot arrive.
func TestManager_Login_OIDCFailsFast(t *testing.T) {
	m := createTestManager(&AuthConfig{AuthMode: "hybrid", AuthEnabled: true, OIDCEnabled: true}, nil, "")

	done := make(chan error, 1)
	go func() { done <- m.Login(context.Background()) }()

	select {
	case err := <-done:
		if !errors.Is(err, ErrOIDCLoginUnsupported) {
			t.Fatalf("err = %v", err)
		}
		if !strings.Contains(err.Error(), "--api-key") {
			t.Errorf("message should point to API-key auth: %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("Login blocked for an OIDC-only server")
	}
}

func TestBaseURLAndTLSManager(t *testing.T) {
	if got := BaseURL("example.com", 443, true); got != "https://example.com:443" {
		t.Errorf("tls: %q", got)
	}
	if got := BaseURL("localhost", 8000, false); got != "http://localhost:8000" {
		t.Errorf("plain: %q", got)
	}

	t.Setenv("HOME", t.TempDir())

	// A TLS server is reachable only through the https scheme. The test
	// server's certificate is self-signed and verification stays on, so the
	// config fetch fails closed (public-mode fallback) rather than trusting it.
	tlsSrv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"auth_mode":"private","auth_enabled":true}`))
	}))
	defer tlsSrv.Close()
	u, _ := url.Parse(tlsSrv.URL)
	port, _ := strconv.Atoi(u.Port())

	m, err := NewManagerWithTLS(u.Hostname(), port, true)
	if err != nil {
		t.Fatal(err)
	}
	if m.baseURL != "https://"+u.Host {
		t.Errorf("baseURL = %q", m.baseURL)
	}
	if m.GetAuthConfig().AuthEnabled {
		t.Error("an unverifiable certificate must not be trusted")
	}

	plain, err := NewManager("localhost", 1)
	if err != nil {
		t.Fatal(err)
	}
	if plain.baseURL != "http://localhost:1" {
		t.Errorf("default scheme changed: %q", plain.baseURL)
	}
}

// The provider-supplied error text is attacker-controllable (it arrives in the
// callback URL) and must be HTML-escaped on the error page.
func TestCallbackErrorPageEscapesHTML(t *testing.T) {
	s := &CallbackServer{resultCh: make(chan CallbackResult, 1)}
	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodGet,
		"/callback?error=access_denied&error_description="+url.QueryEscape(`<script>alert(1)</script>`), http.NoBody)
	s.handleCallback(rec, req)

	body := rec.Body.String()
	if strings.Contains(body, "<script>alert(1)</script>") {
		t.Error("error description was written to the page unescaped")
	}
	if !strings.Contains(body, "&lt;script&gt;alert(1)&lt;/script&gt;") {
		t.Error("escaped error description not found on the page")
	}
}
