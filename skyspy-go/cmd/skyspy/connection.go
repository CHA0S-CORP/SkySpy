package main

import (
	"errors"

	"github.com/skyspy/skyspy-go/internal/auth"
	"github.com/skyspy/skyspy-go/internal/config"
	"github.com/spf13/cobra"
)

// errAuthRequired is returned when the server needs credentials we don't have.
var errAuthRequired = errors.New(
	"server requires authentication: use --api-key <key> (or SKYSPY_API_KEY), or run 'skyspy login'")

// useTLS is the --tls persistent flag: connect with https:// and wss://.
var useTLS bool

// applyConnectionFlags overlays the persistent --host / --port / --tls flags
// on the loaded configuration.
func applyConnectionFlags(cmd *cobra.Command, cfg *config.Config) {
	if host != "" {
		cfg.Connection.Host = host
	}
	if port != 0 {
		cfg.Connection.Port = port
	}
	switch {
	case cmd != nil && cmd.Flags().Lookup("tls") != nil && cmd.Flags().Changed("tls"):
		// Explicit --tls or --tls=false wins over the saved setting.
		cfg.Connection.TLS = useTLS
	case useTLS:
		cfg.Connection.TLS = true
	}
}

// newAuthManager builds the auth manager for the configured server (honoring
// the TLS setting) and applies --api-key / SKYSPY_API_KEY.
func newAuthManager(cfg *config.Config) (*auth.Manager, error) {
	authMgr, err := auth.NewManagerWithTLS(cfg.Connection.Host, cfg.Connection.Port, cfg.Connection.TLS)
	if authMgr != nil && apiKey != "" {
		authMgr.SetAPIKey(apiKey)
	}
	return authMgr, err
}

// serverURL is the display form of the configured server address.
func serverURL(cfg *config.Config) string {
	return auth.BaseURL(cfg.Connection.Host, cfg.Connection.Port, cfg.Connection.TLS)
}

// radioAuthProvider resolves credentials for the radio commands. It returns a
// nil provider when the server needs none, and an error when the server
// requires authentication but no credentials are available.
func radioAuthProvider(cfg *config.Config) (func() (string, error), error) {
	authMgr, err := newAuthManager(cfg)
	if err != nil || authMgr == nil {
		// Token store unavailable: continue anonymously, like the radar does.
		return nil, nil //nolint:nilerr // intentional: auth is best-effort when the store is unavailable
	}
	if authMgr.IsAuthenticated() {
		return authMgr.GetAuthHeader, nil
	}
	if authMgr.RequiresAuth() {
		return nil, errAuthRequired
	}
	return nil, nil
}

// providerLabel returns a display name for the OIDC provider.
func providerLabel(name string) string {
	if name == "" {
		return "OIDC"
	}
	return name
}
