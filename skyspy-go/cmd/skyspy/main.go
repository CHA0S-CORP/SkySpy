// Package main provides the entry point for the SkySpy CLI application
package main

import (
	"fmt"
	"os"
	"path/filepath"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/skyspy/skyspy-go/internal/app"
	"github.com/skyspy/skyspy-go/internal/config"
	"github.com/skyspy/skyspy-go/internal/theme"
	"github.com/spf13/cobra"
)

var (
	host       string
	port       int
	lat        float64
	lon        float64
	maxRange   int
	themeName  string
	overlays   []string
	listThemes bool
	apiKey     string
	exportDir  string
	noAudio    bool
)

var rootCmd = &cobra.Command{
	Use:   "skyspy",
	Short: "SkySpy Radar Pro - Full-Featured Aircraft Display",
	Long: `SkySpy Radar Pro - Full-Featured Aircraft Display

Interactive radar with overlays, VU meters, spectrum, and themes.
Settings saved to ~/.config/skyspy/settings.json

Authentication:
  skyspy --api-key sk_xxx         Use API key authentication (or SKYSPY_API_KEY)
  skyspy login                    Sign in with a username and password
  skyspy logout                   Clear stored credentials
  skyspy auth status              Show auth status

Connection:
  --host / --port                 Server address (default localhost:8000)
  --tls                           Use https:// and wss:// (default: plain HTTP)

Export:
  [P] Screenshot (HTML)           Export view as styled HTML
  [E] Export aircraft to CSV      Export current aircraft data
  [Ctrl+E] Export to JSON         Export current aircraft as JSON

Examples:
  skyspy --theme cyberpunk
  skyspy --overlay airspace.geojson --overlay coastline.shp
  skyspy --lat 40.7128 --lon -74.0060 --range 50
  skyspy --export-dir ~/exports`,
	RunE: run,
}

// SetupCommands initializes all command flags and subcommands.
// This replaces init() to satisfy gochecknoinits linter.
// Exported for testing.
func SetupCommands() {
	// Global flags (available to all commands)
	rootCmd.PersistentFlags().StringVar(&host, "host", "", "Server hostname")
	rootCmd.PersistentFlags().IntVar(&port, "port", 0, "Server port")
	rootCmd.PersistentFlags().BoolVar(&useTLS, "tls", false, "Connect with TLS (https:// and wss://)")
	rootCmd.PersistentFlags().StringVar(&apiKey, "api-key", "", "API key for authentication (or use SKYSPY_API_KEY env)")

	// Root command flags
	rootCmd.Flags().Float64Var(&lat, "lat", 0, "Receiver latitude")
	rootCmd.Flags().Float64Var(&lon, "lon", 0, "Receiver longitude")
	rootCmd.Flags().IntVar(&maxRange, "range", 0, "Initial range (nm)")
	rootCmd.Flags().StringVar(&themeName, "theme", "", "Color theme")
	rootCmd.Flags().StringSliceVar(&overlays, "overlay", []string{}, "Load overlay file (GeoJSON/Shapefile)")
	rootCmd.Flags().BoolVar(&listThemes, "list-themes", false, "List available themes")
	rootCmd.Flags().StringVar(&exportDir, "export-dir", "", "Directory for export files (default: current directory)")
	rootCmd.Flags().BoolVar(&noAudio, "no-audio", false, "Disable audio alerts")

	// Add subcommands
	RegisterAuthCommands()  // Sets up auth command hierarchy
	RegisterRadioFlags()    // Sets up radio command flags
	RegisterRadioProFlags() // Sets up radio-pro command flags
	RegisterAirbandFlags()  // Sets up airband command flags
	rootCmd.AddCommand(loginCmd)
	rootCmd.AddCommand(logoutCmd)
	rootCmd.AddCommand(authCmd)
	rootCmd.AddCommand(radioCmd)
	rootCmd.AddCommand(radioProCmd)
	rootCmd.AddCommand(configureCmd)
	rootCmd.AddCommand(airbandCmd)
	rootCmd.AddCommand(genDocsCmd)
	genDocsCmd.Flags().StringVar(&genDocsDir, "dir", "", "Output directory for generated Markdown")
}

func main() {
	// Initialize commands and flags
	SetupCommands()

	// Check for API key in environment
	if envKey := os.Getenv("SKYSPY_API_KEY"); envKey != "" && apiKey == "" {
		apiKey = envKey
	}

	if err := rootCmd.Execute(); err != nil {
		os.Exit(1)
	}
}

func run(cmd *cobra.Command, args []string) error {
	// List themes if requested
	if listThemes {
		fmt.Println("\nAvailable Themes:")
		for _, t := range theme.GetInfo() {
			fmt.Printf("  %-15s %-15s - %s\n", t.Key, t.Name, t.Description)
		}
		fmt.Println()
		return nil
	}

	// Load configuration
	cfg, err := config.Load()
	if err != nil {
		return err
	}

	// Apply command line overrides. Connection, position, range, audio and
	// overlay flags apply to this session only - they are not written back
	// to settings.json on exit.
	cfg.BeginSessionOverrides()
	applyConnectionFlags(cmd, cfg)
	if lat != 0 {
		cfg.Connection.ReceiverLat = lat
	}
	if lon != 0 {
		cfg.Connection.ReceiverLon = lon
	}
	if maxRange != 0 {
		cfg.Radar.DefaultRange = maxRange
	}
	if themeName != "" {
		cfg.Display.Theme = themeName
	}
	if exportDir != "" {
		absPath, pathErr := filepath.Abs(exportDir)
		if pathErr == nil {
			cfg.Export.Directory = absPath
		} else {
			cfg.Export.Directory = exportDir
		}
	}

	// Add command-line overlays (skipping ones already configured, so a
	// repeated --overlay doesn't load the same file twice)
	configured := make(map[string]bool, len(cfg.Overlays.Overlays))
	for _, ov := range cfg.Overlays.Overlays {
		configured[ov.Path] = true
	}
	for _, ov := range overlays {
		absPath, absErr := filepath.Abs(ov)
		if absErr != nil {
			absPath = ov
		}
		if configured[absPath] {
			continue
		}
		if _, statErr := os.Stat(absPath); statErr == nil {
			configured[absPath] = true
			cfg.Overlays.Overlays = append(cfg.Overlays.Overlays, config.OverlayConfig{
				Path:    absPath,
				Enabled: true,
			})
		}
	}

	// --no-audio: applied to the config the alert player reads, as a
	// session-only override.
	if noAudio {
		cfg.Audio.Enabled = false
	}
	cfg.EndSessionOverrides()

	// Check authentication (applies --api-key / SKYSPY_API_KEY)
	authMgr, err := newAuthManager(cfg)
	if err != nil {
		fmt.Printf("⚠ Warning: Could not connect to server for auth check: %v\n", err)
	}

	// Check if authentication is required
	if authMgr != nil && authMgr.RequiresAuth() && !authMgr.IsAuthenticated() {
		authCfg := authMgr.GetAuthConfig()
		fmt.Printf("⚠ Server requires authentication\n")
		if authCfg.LocalAuthEnabled {
			fmt.Printf("  Run 'skyspy login' to sign in with a username and password\n")
		}
		fmt.Printf("  Use --api-key <key> (or SKYSPY_API_KEY) for API key authentication\n")
		if authCfg.OIDCEnabled && !authCfg.LocalAuthEnabled {
			fmt.Printf("  (%s single sign-on is only available in the web UI; create an API key there)\n",
				providerLabel(authCfg.OIDCProviderName))
		}
		fmt.Println()
		return fmt.Errorf("authentication required")
	}

	// Show startup banner
	t := theme.Get(cfg.Display.Theme)
	fmt.Printf("\033[38;5;%dm", colorToANSI(string(t.PrimaryBright)))
	fmt.Println("  ╔════════════════════════════════════════════╗")
	fmt.Println("  ║     SKYSPY RADAR PRO - INITIALIZING...     ║")
	fmt.Println("  ╚════════════════════════════════════════════╝")
	fmt.Print("\033[0m")
	fmt.Printf("  Theme: %s\n", t.Name)

	// Show auth status
	if authMgr != nil && authMgr.IsAuthenticated() {
		if username := authMgr.GetUsername(); username != "" {
			fmt.Printf("  User: %s\n", username)
		} else if apiKey != "" {
			fmt.Printf("  Auth: API Key\n")
		}
	}

	fmt.Printf("  Connecting to %s...\n\n", serverURL(cfg))

	// Create and run the Bubble Tea program
	model := app.NewModelWithAuth(cfg, authMgr)

	p := tea.NewProgram(model,
		tea.WithAltScreen(),
		tea.WithMouseCellMotion(),
	)

	if _, err := p.Run(); err != nil {
		return err
	}

	// Save config on exit
	_ = config.Save(cfg)
	fmt.Printf("\n  Settings saved. Clear skies!\n\n")

	return nil
}

// colorToANSI converts a color to an ANSI code (simplified)
func colorToANSI(color string) int {
	// Handle ANSI 256 colors
	switch color {
	case "28":
		return 28 // green
	case "46":
		return 46 // bright_green
	case "51":
		return 51 // bright_cyan
	case "201":
		return 201 // bright_magenta
	case "226":
		return 226 // bright_yellow
	default:
		return 46 // default to bright green
	}
}
