package auth

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strings"
	"sync"
	"time"
)

// Auth mode and type constants
const (
	authModePublic = "public"
	authTypeOIDC   = "oidc"
	authTypeAPIKey = "api_key"
	authTypeNone   = "none"

	// fallbackTokenLifetime is assumed for access tokens whose expiry can't
	// be read from a JWT "exp" claim.
	fallbackTokenLifetime = 5 * time.Minute
)

// Manager handles authentication for the CLI
type Manager struct {
	baseURL    string
	host       string
	config     *AuthConfig
	tokenStore TokenStore
	tokens     *TokenSet
	apiKey     string
	mu         sync.RWMutex
}

// NewManager creates a new authentication manager for a plain-HTTP server
func NewManager(host string, port int) (*Manager, error) {
	return NewManagerWithTLS(host, port, false)
}

// BaseURL builds the server base URL; useTLS selects https (certificates are
// always verified).
func BaseURL(host string, port int, useTLS bool) string {
	scheme := "http"
	if useTLS {
		scheme = "https"
	}
	return fmt.Sprintf("%s://%s:%d", scheme, host, port)
}

// NewManagerWithTLS creates a new authentication manager; useTLS selects
// https:// for every API call.
func NewManagerWithTLS(host string, port int, useTLS bool) (*Manager, error) {
	baseURL := BaseURL(host, port, useTLS)
	hostKey := fmt.Sprintf("%s:%d", host, port)

	// Fetch auth configuration
	config, err := FetchAuthConfig(baseURL)
	if err != nil {
		// If we can't fetch config, assume public mode
		config = &AuthConfig{
			AuthMode:    authModePublic,
			AuthEnabled: false,
		}
	}

	// Initialize token store
	tokenStore, err := NewFileTokenStore()
	if err != nil {
		return nil, fmt.Errorf("failed to initialize token store: %w", err)
	}

	m := &Manager{
		baseURL:    baseURL,
		host:       hostKey,
		config:     config,
		tokenStore: tokenStore,
	}

	// Load existing tokens
	tokens, err := tokenStore.Load(hostKey)
	if err == nil && tokens != nil {
		m.tokens = tokens
	}

	return m, nil
}

// SetAPIKey sets an API key for authentication
func (m *Manager) SetAPIKey(key string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.apiKey = key
}

// RequiresAuth returns true if authentication is required
func (m *Manager) RequiresAuth() bool {
	return m.config.AuthEnabled && m.config.AuthMode != authModePublic
}

// IsAuthenticated returns true if we have valid credentials
func (m *Manager) IsAuthenticated() bool {
	m.mu.RLock()
	defer m.mu.RUnlock()

	// API key takes precedence
	if m.apiKey != "" {
		return true
	}

	// Check tokens
	if m.tokens == nil {
		return false
	}

	// If token is expired but we have refresh token, we can refresh
	if m.tokens.RefreshToken != "" {
		return true
	}

	return !m.tokens.IsExpired()
}

// GetAuthConfig returns the auth configuration
func (m *Manager) GetAuthConfig() *AuthConfig {
	return m.config
}

// GetUsername returns the authenticated user's username
func (m *Manager) GetUsername() string {
	m.mu.RLock()
	defer m.mu.RUnlock()
	if m.tokens != nil {
		return m.tokens.Username
	}
	return ""
}

// ErrOIDCLoginUnsupported is returned when the server only offers OIDC/SSO
// sign-in. The server's OIDC flow is browser-session bound (it always
// redirects to its own callback and keeps the state in a session cookie), so
// a CLI cannot complete it.
var ErrOIDCLoginUnsupported = errors.New(
	"OIDC/SSO login is not available from the CLI: the server's OIDC flow only works in a browser session. " +
		"Create an API key in the web UI and pass it with --api-key (or SKYSPY_API_KEY)")

// ErrPasswordRequired is returned by Login when the server offers local
// username/password login; use LoginWithPassword.
var ErrPasswordRequired = errors.New("username and password are required for local login")

// Login reports how to authenticate. It never blocks: there is no
// non-interactive flow it can run by itself. Callers that have credentials
// use LoginWithPassword; API keys need no login step.
func (m *Manager) Login(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if !m.config.AuthEnabled {
		return fmt.Errorf("server does not require authentication")
	}
	if m.config.LocalAuthEnabled {
		return ErrPasswordRequired
	}
	if m.config.OIDCEnabled {
		return ErrOIDCLoginUnsupported
	}
	return fmt.Errorf("no supported authentication method available")
}

// LoginWithPassword signs in with a local username/password
// (POST /api/v1/auth/login) and stores the resulting tokens.
func (m *Manager) LoginWithPassword(ctx context.Context, username, password string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if !m.config.LocalAuthEnabled {
		if m.config.OIDCEnabled {
			return ErrOIDCLoginUnsupported
		}
		return fmt.Errorf("server does not offer username/password login")
	}
	if username == "" || password == "" {
		return ErrPasswordRequired
	}

	tokenResp, err := LoginWithPassword(m.baseURL, username, password)
	if err != nil {
		return err
	}

	tokens := &TokenSet{
		AccessToken:  tokenResp.AccessToken,
		RefreshToken: tokenResp.RefreshToken,
		ExpiresAt:    accessTokenExpiry(tokenResp.AccessToken),
		TokenType:    "Bearer",
		Host:         m.host,
		Username:     username,
	}

	m.mu.Lock()
	m.tokens = tokens
	m.mu.Unlock()

	if err := m.tokenStore.Save(m.host, tokens); err != nil {
		return fmt.Errorf("failed to save tokens: %w", err)
	}
	return nil
}

// accessTokenExpiry derives the expiry from the JWT "exp" claim. If the token
// is opaque, assume a short lifetime so it is refreshed rather than trusted
// past its real expiry.
func accessTokenExpiry(accessToken string) time.Time {
	if exp, ok := TokenExpiry(accessToken); ok {
		return exp
	}
	return time.Now().Add(fallbackTokenLifetime)
}

// GetAccessToken returns a valid access token, refreshing if needed
func (m *Manager) GetAccessToken() (string, error) {
	m.mu.Lock()
	defer m.mu.Unlock()

	// API key takes precedence
	if m.apiKey != "" {
		return m.apiKey, nil
	}

	if m.tokens == nil {
		return "", fmt.Errorf("not authenticated")
	}

	// Check if refresh is needed
	if m.tokens.NeedsRefresh() && m.tokens.RefreshToken != "" {
		if err := m.refreshTokenLocked(); err != nil {
			// If refresh fails and token is expired, return error
			if m.tokens.IsExpired() {
				return "", fmt.Errorf("token expired and refresh failed: %w", err)
			}
			// Token not yet expired, use existing one
		}
	}

	if m.tokens.IsExpired() {
		return "", fmt.Errorf("token expired")
	}

	return m.tokens.AccessToken, nil
}

// GetAuthHeader returns the appropriate authorization header value
func (m *Manager) GetAuthHeader() (string, error) {
	m.mu.RLock()
	apiKey := m.apiKey
	m.mu.RUnlock()

	if apiKey != "" {
		// Check if it's an API key format
		if strings.HasPrefix(apiKey, "sk_") {
			return "ApiKey " + apiKey, nil
		}
		return "Bearer " + apiKey, nil
	}

	token, err := m.GetAccessToken()
	if err != nil {
		return "", err
	}

	return "Bearer " + token, nil
}

// refreshTokenLocked refreshes the access token (must be called with lock held)
func (m *Manager) refreshTokenLocked() error {
	tokenResp, err := RefreshAccessToken(m.baseURL, m.tokens.RefreshToken)
	if err != nil {
		return err
	}

	m.tokens.AccessToken = tokenResp.AccessToken
	if tokenResp.RefreshToken != "" {
		m.tokens.RefreshToken = tokenResp.RefreshToken
	}

	m.tokens.ExpiresAt = accessTokenExpiry(tokenResp.AccessToken)

	// Save updated tokens
	if err := m.tokenStore.Save(m.host, m.tokens); err != nil {
		// Warn but don't fail. The server rotates refresh tokens, so an
		// unsaved one means the next run has to log in again.
		fmt.Fprintf(os.Stderr, "Warning: failed to save refreshed tokens: %v\n", err)
	}

	return nil
}

// Logout clears stored credentials
func (m *Manager) Logout() error {
	m.mu.Lock()
	defer m.mu.Unlock()

	m.tokens = nil
	m.apiKey = ""

	return m.tokenStore.Delete(m.host)
}

// GetTokenInfo returns information about the current token (for debugging)
func (m *Manager) GetTokenInfo() map[string]interface{} {
	m.mu.RLock()
	defer m.mu.RUnlock()

	info := make(map[string]interface{})
	info["host"] = m.host
	info["auth_enabled"] = m.config.AuthEnabled
	info["auth_mode"] = m.config.AuthMode
	info["oidc_enabled"] = m.config.OIDCEnabled
	info["oidc_provider"] = m.config.OIDCProviderName

	switch {
	case m.apiKey != "":
		info["auth_type"] = authTypeAPIKey
		info["api_key_prefix"] = m.apiKey[:minInt(10, len(m.apiKey))] + "..."
	case m.tokens != nil:
		info["auth_type"] = authTypeOIDC
		info["username"] = m.tokens.Username
		info["expires_at"] = m.tokens.ExpiresAt.Format(time.RFC3339)
		info["expired"] = m.tokens.IsExpired()
		info["has_refresh_token"] = m.tokens.RefreshToken != ""
	default:
		info["auth_type"] = authTypeNone
	}

	return info
}

func minInt(a, b int) int {
	if a < b {
		return a
	}
	return b
}
