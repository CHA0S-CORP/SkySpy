package main

import (
	"bufio"
	"context"
	"fmt"
	"os"
	"os/signal"
	"strings"
	"syscall"

	"github.com/charmbracelet/x/term"

	"github.com/skyspy/skyspy-go/internal/auth"
	"github.com/skyspy/skyspy-go/internal/config"
	"github.com/spf13/cobra"
)

var authCmd = &cobra.Command{
	Use:   "auth",
	Short: "Authentication commands",
	Long:  `Manage authentication for the SkySpy server.`,
}

var (
	loginUsername      string
	loginPasswordStdin bool
)

var loginCmd = &cobra.Command{
	Use:   "login",
	Short: "Sign in to the SkySpy server with a username and password",
	Long: `Sign in to the SkySpy server with a local username and password.

The tokens are stored (mode 0600) under ~/.config/skyspy/credentials and are
refreshed automatically.

The password is read from the terminal without echo, from the
SKYSPY_PASSWORD environment variable, or from stdin with --password-stdin.

Single sign-on (OIDC) is not available from the CLI: the server's OIDC flow
only works in a browser session. For SSO-only servers create an API key in
the web UI and use --api-key (or SKYSPY_API_KEY) instead of logging in.

Examples:
  skyspy login
  skyspy login --username alice
  echo "$PASSWORD" | skyspy login --username alice --password-stdin
  skyspy login --host myserver.com --port 443 --tls`,
	RunE: runLogin,
}

var logoutCmd = &cobra.Command{
	Use:   "logout",
	Short: "Log out from the SkySpy server",
	Long: `Clear stored credentials for the SkySpy server.

Examples:
  skyspy logout
  skyspy logout --host myserver.com --port 443`,
	RunE: runLogout,
}

var statusCmd = &cobra.Command{
	Use:   "status",
	Short: "Show authentication status",
	Long: `Display current authentication status and configuration.

Examples:
  skyspy auth status
  skyspy auth status --host myserver.com --port 443`,
	RunE: runStatus,
}

// RegisterAuthCommands sets up the auth command hierarchy.
// Call this from the main command initialization.
func RegisterAuthCommands() {
	// Add subcommands to auth
	authCmd.AddCommand(statusCmd)

	// Login and logout are registered as top-level commands by SetupCommands.
	loginCmd.Flags().StringVar(&loginUsername, "username", "", "Username (prompted when omitted)")
	loginCmd.Flags().BoolVar(&loginPasswordStdin, "password-stdin", false, "Read the password from stdin")
}

func runLogin(cmd *cobra.Command, args []string) error {
	// Load configuration
	cfg, err := config.Load()
	if err != nil {
		return err
	}

	// Apply command line overrides
	applyConnectionFlags(cmd, cfg)

	fmt.Printf("🔐 Connecting to %s...\n", serverURL(cfg))

	// Create auth manager
	authMgr, err := auth.NewManagerWithTLS(cfg.Connection.Host, cfg.Connection.Port, cfg.Connection.TLS)
	if err != nil {
		return fmt.Errorf("failed to initialize auth: %w", err)
	}

	authCfg := authMgr.GetAuthConfig()

	// Check if auth is required
	if !authMgr.RequiresAuth() {
		fmt.Println("✓ Server does not require authentication (public mode)")
		return nil
	}

	// Check if already authenticated
	if authMgr.IsAuthenticated() {
		username := authMgr.GetUsername()
		if username != "" {
			fmt.Printf("✓ Already authenticated as %s\n", username)
		} else {
			fmt.Println("✓ Already authenticated")
		}
		fmt.Println("  Use 'skyspy logout' to sign out first.")
		return nil
	}

	// Pick the login method. Fail fast with guidance when the server has
	// nothing the CLI can use - never wait on a browser flow that can't
	// complete.
	if !authCfg.LocalAuthEnabled {
		if authCfg.OIDCEnabled {
			fmt.Printf("✗ This server signs in through %s (single sign-on), which the CLI cannot use.\n",
				providerLabel(authCfg.OIDCProviderName))
			fmt.Println("  Create an API key in the web UI, then run:")
			fmt.Println("    skyspy --api-key sk_...        (or export SKYSPY_API_KEY=sk_...)")
			return fmt.Errorf("authentication failed: %w", auth.ErrOIDCLoginUnsupported)
		}
		return fmt.Errorf("no supported authentication method available on server " +
			"(use --api-key or SKYSPY_API_KEY if you have an API key)")
	}

	// Set up context with signal handling
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, os.Interrupt, syscall.SIGTERM)
	defer signal.Stop(sigCh)
	go func() {
		select {
		case <-sigCh:
			fmt.Println("\n⚠ Authentication canceled")
			cancel()
		case <-ctx.Done():
		}
	}()

	username, password, err := readCredentials(os.Stdin)
	if err != nil {
		return fmt.Errorf("authentication failed: %w", err)
	}

	// Perform login
	if err := authMgr.LoginWithPassword(ctx, username, password); err != nil {
		return fmt.Errorf("authentication failed: %w", err)
	}

	fmt.Printf("✅ Successfully authenticated as %s\n", authMgr.GetUsername())
	return nil
}

// readCredentials gathers the username and password for local login without
// ever echoing or logging the password. Sources, in order: --username flag /
// prompt for the username; SKYSPY_PASSWORD, --password-stdin, or a no-echo
// terminal prompt for the password.
func readCredentials(stdin *os.File) (username, password string, err error) {
	reader := bufio.NewReader(stdin)
	interactive := term.IsTerminal(stdin.Fd())

	username = strings.TrimSpace(loginUsername)
	if username == "" {
		if !interactive {
			return "", "", fmt.Errorf("--username is required when not running in a terminal")
		}
		fmt.Print("Username: ")
		line, readErr := reader.ReadString('\n')
		if readErr != nil && line == "" {
			return "", "", fmt.Errorf("could not read username: %w", readErr)
		}
		username = strings.TrimSpace(line)
	}
	if username == "" {
		return "", "", auth.ErrPasswordRequired
	}

	switch {
	case loginPasswordStdin:
		line, readErr := reader.ReadString('\n')
		if readErr != nil && line == "" {
			return "", "", fmt.Errorf("could not read password from stdin: %w", readErr)
		}
		password = strings.TrimRight(line, "\r\n")
	case os.Getenv("SKYSPY_PASSWORD") != "":
		password = os.Getenv("SKYSPY_PASSWORD")
	case interactive:
		fmt.Print("Password: ")
		raw, readErr := term.ReadPassword(stdin.Fd())
		fmt.Println()
		if readErr != nil {
			return "", "", fmt.Errorf("could not read password: %w", readErr)
		}
		password = string(raw)
	default:
		return "", "", fmt.Errorf("no password supplied: use --password-stdin or SKYSPY_PASSWORD when not running in a terminal")
	}
	if password == "" {
		return "", "", auth.ErrPasswordRequired
	}
	return username, password, nil
}

func runLogout(cmd *cobra.Command, args []string) error {
	// Load configuration
	cfg, err := config.Load()
	if err != nil {
		return err
	}

	// Apply command line overrides
	applyConnectionFlags(cmd, cfg)

	// Create auth manager
	authMgr, err := newAuthManager(cfg)
	if err != nil {
		return fmt.Errorf("failed to initialize auth: %w", err)
	}

	// Check if authenticated
	if !authMgr.IsAuthenticated() {
		fmt.Printf("Not logged in to %s:%d\n", cfg.Connection.Host, cfg.Connection.Port)
		return nil
	}

	// Logout
	if err := authMgr.Logout(); err != nil {
		return fmt.Errorf("logout failed: %w", err)
	}

	fmt.Printf("✓ Successfully logged out from %s:%d\n", cfg.Connection.Host, cfg.Connection.Port)
	return nil
}

func runStatus(cmd *cobra.Command, args []string) error {
	// Load configuration
	cfg, err := config.Load()
	if err != nil {
		return err
	}

	// Apply command line overrides
	applyConnectionFlags(cmd, cfg)

	fmt.Printf("Server: %s:%d\n", cfg.Connection.Host, cfg.Connection.Port)
	fmt.Println()

	// Create auth manager
	authMgr, err := newAuthManager(cfg)
	if err != nil {
		fmt.Printf("Status: ⚠ Cannot connect to server\n")
		fmt.Printf("Error: %v\n", err)
		return nil
	}

	info := authMgr.GetTokenInfo()

	// Auth configuration
	fmt.Println("Server Configuration:")
	fmt.Printf("  Auth Mode: %s\n", info["auth_mode"])
	fmt.Printf("  Auth Required: %v\n", info["auth_enabled"])

	if oidcEnabled, ok := info["oidc_enabled"].(bool); ok && oidcEnabled {
		provider := info["oidc_provider"]
		if provider == nil || provider == "" {
			provider = "OIDC"
		}
		fmt.Printf("  OIDC: enabled (via %s)\n", provider)
	} else {
		fmt.Printf("  OIDC: disabled\n")
	}

	fmt.Println()

	// Current auth status
	fmt.Println("Authentication Status:")
	authType, _ := info["auth_type"].(string)

	switch authType {
	case "oidc":
		fmt.Printf("  Status: ✓ Authenticated (stored login)\n")
		if username := info["username"]; username != nil && username != "" {
			fmt.Printf("  User: %s\n", username)
		}
		if expiresAt := info["expires_at"]; expiresAt != nil {
			fmt.Printf("  Token Expires: %s\n", expiresAt)
		}
		if expired, ok := info["expired"].(bool); ok && expired {
			fmt.Printf("  ⚠ Token is expired\n")
			if hasRefresh, ok := info["has_refresh_token"].(bool); ok && hasRefresh {
				fmt.Printf("  Token will be refreshed on next request\n")
			}
		}
	case "api_key":
		fmt.Printf("  Status: ✓ Authenticated (API Key)\n")
		if prefix := info["api_key_prefix"]; prefix != nil {
			fmt.Printf("  Key: %s\n", prefix)
		}
	default:
		fmt.Printf("  Status: ✗ Not authenticated\n")
		if authEnabled, ok := info["auth_enabled"].(bool); ok && authEnabled {
			fmt.Printf("\n  Use --api-key <key> (or SKYSPY_API_KEY), or run 'skyspy login' for username/password\n")
		}
	}

	return nil
}
