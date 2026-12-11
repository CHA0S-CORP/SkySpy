// Package auth provides authentication functionality for SkySpy CLI
package auth

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

// AuthConfig represents the authentication configuration from the API
//
//nolint:revive // AuthConfig name is intentional for clarity
type AuthConfig struct {
	AuthMode         string                   `json:"auth_mode"`
	AuthEnabled      bool                     `json:"auth_enabled"`
	OIDCEnabled      bool                     `json:"oidc_enabled"`
	OIDCProviderName string                   `json:"oidc_provider_name"`
	LocalAuthEnabled bool                     `json:"local_auth_enabled"`
	APIKeyEnabled    bool                     `json:"api_key_enabled"`
	Features         map[string]FeatureAccess `json:"features,omitempty"`
}

// FeatureAccess represents access configuration for a feature
type FeatureAccess struct {
	ReadAccess  string `json:"read_access"`
	WriteAccess string `json:"write_access"`
	IsEnabled   bool   `json:"is_enabled"`
}

// TokenResponse represents tokens received from the API. The server
// (djangorestframework-simplejwt) names them "access" and "refresh"; there is
// no expires_in - the expiry is the access token's JWT "exp" claim.
type TokenResponse struct {
	AccessToken  string `json:"access"`
	RefreshToken string `json:"refresh"`
}

// UserProfile represents the authenticated user
type UserProfile struct {
	ID          int      `json:"id"`
	Username    string   `json:"username"`
	Email       string   `json:"email"`
	DisplayName string   `json:"display_name"`
	Roles       []string `json:"roles"`
}

// FetchAuthConfig retrieves authentication configuration from the API
func FetchAuthConfig(baseURL string) (*AuthConfig, error) {
	client := &http.Client{Timeout: 10 * time.Second}

	resp, err := client.Get(baseURL + "/api/v1/auth/config")
	if err != nil {
		return nil, fmt.Errorf("failed to fetch auth config: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("auth config returned status %d", resp.StatusCode)
	}

	var config AuthConfig
	if err := json.NewDecoder(resp.Body).Decode(&config); err != nil {
		return nil, fmt.Errorf("failed to decode auth config: %w", err)
	}

	return &config, nil
}

// apiError extracts the server's {"error": ...} / {"detail": ...} message
// from a non-2xx response, falling back to the status code.
func apiError(action string, resp *http.Response) error {
	var body struct {
		Error  string `json:"error"`
		Detail string `json:"detail"`
	}
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
	_ = json.Unmarshal(raw, &body)
	msg := body.Error
	if msg == "" {
		msg = body.Detail
	}
	if msg != "" {
		return fmt.Errorf("%s returned status %d: %s", action, resp.StatusCode, msg)
	}
	return fmt.Errorf("%s returned status %d", action, resp.StatusCode)
}

// postTokens POSTs a JSON body and decodes an {"access","refresh"} response.
func postTokens(action, endpoint string, payload interface{}) (*TokenResponse, error) {
	body, err := json.Marshal(payload)
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequest("POST", endpoint, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")

	client := &http.Client{Timeout: 10 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		return nil, fmt.Errorf("%s failed: %w", action, err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, apiError(action, resp)
	}

	var tokenResp TokenResponse
	if err := json.NewDecoder(resp.Body).Decode(&tokenResp); err != nil {
		return nil, fmt.Errorf("failed to decode token response: %w", err)
	}
	if tokenResp.AccessToken == "" {
		return nil, fmt.Errorf("%s response did not contain an access token", action)
	}
	return &tokenResp, nil
}

// RefreshAccessToken exchanges a refresh token for a new access token:
// POST /api/v1/auth/refresh {"refresh": "<token>"} -> {"access", "refresh"}.
// The server rotates refresh tokens, so the returned one must be persisted.
func RefreshAccessToken(baseURL, refreshToken string) (*TokenResponse, error) {
	return postTokens("token refresh", baseURL+"/api/v1/auth/refresh",
		map[string]string{"refresh": refreshToken})
}

// LoginWithPassword performs local username/password login:
// POST /api/v1/auth/login {"username", "password"} -> {"access", "refresh", "user"}.
func LoginWithPassword(baseURL, username, password string) (*TokenResponse, error) {
	return postTokens("login", baseURL+"/api/v1/auth/login",
		map[string]string{"username": username, "password": password})
}

// TokenExpiry reads the "exp" claim of a JWT without verifying it (the server
// verifies; the client only needs to know when to refresh). ok is false when
// the token is not a JWT or carries no expiry.
func TokenExpiry(token string) (expiry time.Time, ok bool) {
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		return time.Time{}, false
	}
	payload, err := base64.RawURLEncoding.DecodeString(strings.TrimRight(parts[1], "="))
	if err != nil {
		return time.Time{}, false
	}
	var claims struct {
		Exp *float64 `json:"exp"`
	}
	if err := json.Unmarshal(payload, &claims); err != nil || claims.Exp == nil || *claims.Exp <= 0 {
		return time.Time{}, false
	}
	return time.Unix(int64(*claims.Exp), 0), true
}

// FetchUserProfile retrieves the current user's profile
func FetchUserProfile(baseURL, accessToken string) (*UserProfile, error) {
	client := &http.Client{Timeout: 10 * time.Second}

	req, err := http.NewRequest("GET", baseURL+"/api/v1/auth/profile", http.NoBody)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+accessToken)

	resp, err := client.Do(req)
	if err != nil {
		return nil, fmt.Errorf("failed to fetch profile: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("profile request returned status %d", resp.StatusCode)
	}

	var profile UserProfile
	if err := json.NewDecoder(resp.Body).Decode(&profile); err != nil {
		return nil, fmt.Errorf("failed to decode profile: %w", err)
	}

	return &profile, nil
}
