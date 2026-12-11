package app

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/skyspy/skyspy-go/internal/config"
)

// TestMain points the config package at a throwaway directory. Many tests in
// this package exercise code paths that call config.Save (quit, theme change,
// overlay and alert toggles); without this they overwrite the developer's
// real ~/.config/skyspy/settings.json with test fixtures.
func TestMain(m *testing.M) {
	dir, err := os.MkdirTemp("", "skyspy-app-test")
	if err != nil {
		panic(err)
	}
	_ = config.GetConfigPath() // run the one-time path init before overriding it
	config.ConfigDir = dir
	config.ConfigFile = filepath.Join(dir, "settings.json")
	config.OverlaysDir = filepath.Join(dir, "overlays")
	code := m.Run()
	_ = os.RemoveAll(dir)
	os.Exit(code)
}

func TestFormatFlightLevel(t *testing.T) {
	for alt, want := range map[int]string{
		0: "GND", 35000: "350", 1000: "10", 999: "009", 800: "008", 50: "000",
		-200: "-02", -50: "-00", 12345: "123",
	} {
		if got := formatFlightLevel(alt); got != want {
			t.Errorf("formatFlightLevel(%d) = %q, want %q", alt, got, want)
		}
	}
}

// Toggling a rule / the master switch in the alert rules view must be written
// to settings.json (it used to be lost on exit).
func TestAlertRuleTogglesArePersisted(t *testing.T) {
	dir := t.TempDir()
	origDir, origFile, origOverlays := config.ConfigDir, config.ConfigFile, config.OverlaysDir
	config.ConfigDir = dir
	config.ConfigFile = filepath.Join(dir, "settings.json")
	config.OverlaysDir = filepath.Join(dir, "overlays")
	defer func() { config.ConfigDir, config.ConfigFile, config.OverlaysDir = origDir, origFile, origOverlays }()

	cfg := newTestConfig()
	m := NewModel(cfg)
	rules := m.GetAlertRules()
	if len(rules) == 0 {
		t.Fatal("no alert rules")
	}
	m.alertRuleCursor = 0
	wasEnabled := rules[0].Enabled
	ruleID := rules[0].ID

	m.handleAlertRulesKey(keyEnter)
	m.handleAlertRulesKey("a")

	if _, err := os.Stat(config.ConfigFile); err != nil {
		t.Fatalf("settings were not saved: %v", err)
	}
	loaded, err := config.Load()
	if err != nil {
		t.Fatal(err)
	}
	if loaded.Alerts.Enabled == true {
		t.Error("alerts master switch (toggled off) was not persisted")
	}
	found := false
	for _, r := range loaded.Alerts.Rules {
		if r.ID == ruleID {
			found = true
			if r.Enabled == wasEnabled {
				t.Errorf("rule %s enabled=%v was not persisted as toggled", ruleID, r.Enabled)
			}
		}
	}
	if !found {
		t.Errorf("rule %s missing from saved config", ruleID)
	}

	// The saved rules must load back into a working alert state.
	if again := NewAlertState(loaded); len(again.GetRules()) != len(rules) {
		t.Errorf("reloaded %d rules, want %d", len(again.GetRules()), len(rules))
	}
}

func TestReportConnectionError(t *testing.T) {
	cfg := newTestConfig()
	cfg.Connection.Host = "127.0.0.1"
	cfg.Connection.Port = 1 // nothing listens here
	m := NewModel(cfg)

	m.reportConnectionError()
	if m.notification != "" {
		t.Errorf("no error yet, but notified %q", m.notification)
	}

	m.wsClient.Start()
	defer m.wsClient.Stop()
	deadline := time.Now().Add(3 * time.Second)
	for m.wsClient.LastError() == nil && time.Now().Before(deadline) {
		time.Sleep(5 * time.Millisecond)
	}
	m.reportConnectionError()
	if !strings.HasPrefix(m.notification, "Connection: ") {
		t.Fatalf("notification = %q, want the connection error", m.notification)
	}

	// The same error is not re-announced on every tick.
	m.notification = ""
	m.reportConnectionError()
	if m.notification != "" {
		t.Errorf("repeated error re-notified: %q", m.notification)
	}
}
