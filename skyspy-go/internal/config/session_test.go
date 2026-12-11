package config

import (
	"path/filepath"
	"testing"
)

func useTempConfig(t *testing.T) {
	t.Helper()
	ensurePathsInitialized() // one-time init must run before we override the paths
	dir := t.TempDir()
	origDir, origFile, origOverlays := ConfigDir, ConfigFile, OverlaysDir
	ConfigDir = dir
	ConfigFile = filepath.Join(dir, "settings.json")
	OverlaysDir = filepath.Join(dir, "overlays")
	t.Cleanup(func() { ConfigDir, ConfigFile, OverlaysDir = origDir, origFile, origOverlays })
}

func TestDefaultConnectionIsPlainHTTP(t *testing.T) {
	if DefaultConfig().Connection.TLS {
		t.Error("TLS must default to off so a local dev server on plain HTTP works")
	}
}

// One-off command-line overrides must not be written back to settings.json.
func TestSave_DoesNotPersistSessionOverrides(t *testing.T) {
	useTempConfig(t)

	disk := DefaultConfig()
	disk.Connection.Host = "home-server"
	disk.Connection.Port = 8000
	disk.Connection.ReceiverLat = 47.5
	disk.Radar.DefaultRange = 100
	disk.Audio.Enabled = true
	disk.Overlays.Overlays = []OverlayConfig{{Path: "/saved/coast.shp", Enabled: true}}
	if err := Save(disk); err != nil {
		t.Fatal(err)
	}

	cfg, err := Load()
	if err != nil {
		t.Fatal(err)
	}
	cfg.BeginSessionOverrides()
	cfg.Connection.Host = "other-server" // --host
	cfg.Connection.Port = 9443           // --port
	cfg.Connection.TLS = true            // --tls
	cfg.Connection.ReceiverLat = 10      // --lat
	cfg.Radar.DefaultRange = 25          // --range
	cfg.Audio.Enabled = false            // --no-audio
	cfg.Overlays.Overlays = append(cfg.Overlays.Overlays, OverlayConfig{Path: "/tmp/once.geojson", Enabled: true})
	cfg.EndSessionOverrides()

	// Something the user changes inside the app during the session.
	cfg.Display.Theme = "cyberpunk"

	if err := Save(cfg); err != nil {
		t.Fatal(err)
	}
	// The live config keeps the session values...
	if cfg.Connection.Host != "other-server" || !cfg.Connection.TLS || cfg.Audio.Enabled {
		t.Error("Save must not modify the in-memory session config")
	}

	// ...but the file keeps what was on disk, plus the in-app change.
	saved, err := Load()
	if err != nil {
		t.Fatal(err)
	}
	c := saved.Connection
	if c.Host != "home-server" || c.Port != 8000 || c.TLS || c.ReceiverLat != 47.5 {
		t.Errorf("connection overrides leaked into settings.json: %+v", c)
	}
	if saved.Radar.DefaultRange != 100 {
		t.Errorf("--range leaked: %d", saved.Radar.DefaultRange)
	}
	if !saved.Audio.Enabled {
		t.Error("--no-audio leaked: audio disabled in settings.json")
	}
	if len(saved.Overlays.Overlays) != 1 || saved.Overlays.Overlays[0].Path != "/saved/coast.shp" {
		t.Errorf("--overlay leaked: %+v", saved.Overlays.Overlays)
	}
	if saved.Display.Theme != "cyberpunk" {
		t.Errorf("in-app change lost: theme=%q", saved.Display.Theme)
	}
}

// A setting the user changes in the app after overriding it on the command
// line is a deliberate change and is persisted.
func TestSave_PersistsInAppChangesToOverriddenSettings(t *testing.T) {
	useTempConfig(t)

	cfg := DefaultConfig()
	cfg.Audio.Enabled = true
	cfg.Radar.DefaultRange = 100
	cfg.BeginSessionOverrides()
	cfg.Audio.Enabled = false // --no-audio
	cfg.Radar.DefaultRange = 25
	cfg.EndSessionOverrides()

	cfg.Radar.DefaultRange = 200 // changed in the app

	if err := Save(cfg); err != nil {
		t.Fatal(err)
	}
	saved, _ := Load()
	if saved.Radar.DefaultRange != 200 {
		t.Errorf("range = %d, want the in-app value 200", saved.Radar.DefaultRange)
	}
	if !saved.Audio.Enabled {
		t.Error("untouched --no-audio override must still not be persisted")
	}
}

func TestSave_WithoutSessionOverridesIsUnchanged(t *testing.T) {
	useTempConfig(t)
	cfg := DefaultConfig()
	cfg.Connection.Host = "example"
	cfg.Connection.TLS = true
	if err := Save(cfg); err != nil {
		t.Fatal(err)
	}
	saved, _ := Load()
	if saved.Connection.Host != "example" || !saved.Connection.TLS {
		t.Errorf("plain save lost settings: %+v", saved.Connection)
	}
	// EndSessionOverrides without Begin is a no-op.
	cfg.EndSessionOverrides()
	if cfg.persistable() != cfg {
		t.Error("no session: persistable should be the config itself")
	}
}
