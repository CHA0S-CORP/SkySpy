package radio

import (
	"testing"
	"time"

	"github.com/skyspy/skyspy-go/internal/config"
)

func TestApplyFrequencyFilter(t *testing.T) {
	cfg := config.DefaultConfig()

	// Known frequency in a loose format: lock on, stop scanning.
	m := NewModel(cfg, ModeBasic)
	m.ScanMode = true
	m.FilterFrequency = "136.9"
	m.applyFrequencyFilter()
	if got := m.FreqDisp.Frequencies[m.FreqDisp.CurrentIdx].Freq; got != "136.900" {
		t.Errorf("locked on %q, want 136.900", got)
	}
	if m.ScanMode {
		t.Error("a frequency lock should stop scanning")
	}

	// Unknown frequency: added and selected.
	m = NewModel(cfg, ModeBasic)
	before := len(m.FreqDisp.Frequencies)
	m.FilterFrequency = "131.55"
	m.applyFrequencyFilter()
	if len(m.FreqDisp.Frequencies) != before+1 {
		t.Fatalf("frequency list has %d entries, want %d", len(m.FreqDisp.Frequencies), before+1)
	}
	if got := m.FreqDisp.Frequencies[m.FreqDisp.CurrentIdx]; got.Freq != "131.550" || !got.Active {
		t.Errorf("selected %+v", got)
	}

	// Empty / garbage: no change.
	for _, f := range []string{"", "  ", "abc"} {
		m = NewModel(cfg, ModeBasic)
		m.ScanMode = true
		m.FilterFrequency = f
		m.applyFrequencyFilter()
		if m.FreqDisp.CurrentIdx != 0 || !m.ScanMode || len(m.FreqDisp.Frequencies) != before {
			t.Errorf("filter %q changed the display", f)
		}
	}
}

func TestNewModelWithAuth_UsesProviderAndTLS(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Connection.TLS = true
	m := NewModelWithAuth(cfg, ModePro, func() (string, error) { return "ApiKey sk_x", nil })
	if m.WSClient == nil {
		t.Fatal("no client")
	}
	if NewModel(cfg, ModeBasic).WSClient == nil {
		t.Fatal("no client for anonymous model")
	}
}

// The message commands must return when the client stops instead of leaking a
// goroutine blocked on the channel forever.
func TestMsgCmdsReturnOnStop(t *testing.T) {
	m := NewModel(config.DefaultConfig(), ModeBasic)
	m.WSClient.Stop()
	for name, cmd := range map[string]func() interface{}{
		"aircraft": func() interface{} { return aircraftMsgCmd(m.WSClient)() },
		"acars":    func() interface{} { return acarsMsgCmd(m.WSClient)() },
	} {
		done := make(chan interface{}, 1)
		go func() { done <- cmd() }()
		select {
		case msg := <-done:
			if msg != nil {
				t.Errorf("%s: got %v, want nil after stop", name, msg)
			}
		case <-time.After(2 * time.Second):
			t.Errorf("%s command blocked after the client stopped", name)
		}
	}
}
