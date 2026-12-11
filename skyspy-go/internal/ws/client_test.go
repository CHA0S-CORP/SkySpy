package ws

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gorilla/websocket"

	"github.com/skyspy/skyspy-go/internal/testutil"
)

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

func hostPort(t *testing.T, rawURL string) (string, int) {
	t.Helper()
	u, err := url.Parse(rawURL)
	if err != nil {
		t.Fatalf("parse url: %v", err)
	}
	port, err := strconv.Atoi(u.Port())
	if err != nil {
		t.Fatalf("parse port: %v", err)
	}
	return u.Hostname(), port
}

// startMock runs the Socket.IO mock server behind an httptest server.
func startMock(t *testing.T) (*testutil.MockServer, string, int) {
	t.Helper()
	mock := testutil.NewMockServer()
	srv := httptest.NewServer(mock.Handler())
	t.Cleanup(func() {
		mock.DisconnectClients()
		srv.Close()
	})
	host, port := hostPort(t, srv.URL)
	return mock, host, port
}

// newFastClient returns a client with a short reconnect delay for tests.
func newFastClient(t *testing.T, host string, port int, auth AuthProvider) *Client {
	t.Helper()
	c := NewClientWithAuth(host, port, 1, auth)
	c.reconnectDelay = 20 * time.Millisecond
	t.Cleanup(c.Stop)
	return c
}

func waitFor(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s", what)
}

func nextMsg(t *testing.T, ch <-chan Message) Message {
	t.Helper()
	select {
	case m := <-ch:
		return m
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for message")
		return Message{}
	}
}

// connect starts the client and consumes the initial (empty) snapshots the
// server pushes on connect / subscribe.
func connect(t *testing.T, mock *testutil.MockServer, c *Client) {
	t.Helper()
	c.Start()
	if err := mock.WaitForClients(1, 1, 3*time.Second); err != nil {
		t.Fatal(err)
	}
	if m := nextMsg(t, c.AircraftMessages()); m.Type != string(AircraftSnapshot) {
		t.Fatalf("first aircraft message = %q, want snapshot", m.Type)
	}
	if m := nextMsg(t, c.ACARSMessages()); m.Type != string(ACARSSnapshot) {
		t.Fatalf("first acars message = %q, want snapshot", m.Type)
	}
	waitFor(t, "acars subscribed", c.IsACARSConnected)
}

func f64(v float64) *float64 { return &v }
func i(v int) *int           { return &v }

// ---------------------------------------------------------------------------
// Connection / protocol
// ---------------------------------------------------------------------------

func TestClient_ConnectAndSubscribe(t *testing.T) {
	mock, host, port := startMock(t)
	c := newFastClient(t, host, port, nil)

	if c.State() != StateDisconnected || c.IsConnected() || c.IsACARSConnected() {
		t.Fatal("client should start disconnected")
	}

	connect(t, mock, c)

	if !c.IsConnected() || c.State() != StateConnected {
		t.Error("aircraft stream should be connected")
	}
	if c.ACARSState() != StateConnected {
		t.Error("acars stream should be connected")
	}
	if c.LastError() != nil {
		t.Errorf("LastError = %v, want nil", c.LastError())
	}
	// One Socket.IO session carries both streams.
	if n := mock.ConnectedClients(); n != 1 {
		t.Errorf("ConnectedClients = %d, want 1", n)
	}

	// The client must speak real Socket.IO framing: CONNECT then a
	// subscribe event naming both topics.
	var sawConnect, sawSubscribe bool
	for _, m := range mock.ReceivedMessages() {
		frame := string(m.Message)
		if frame == "40" {
			sawConnect = true
		}
		if strings.HasPrefix(frame, `42["subscribe",`) &&
			strings.Contains(frame, `"aircraft"`) && strings.Contains(frame, `"acars"`) {
			sawSubscribe = true
		}
	}
	if !sawConnect || !sawSubscribe {
		t.Errorf("connect=%v subscribe=%v, want both", sawConnect, sawSubscribe)
	}
}

func TestClient_AuthTokenInConnectPayload(t *testing.T) {
	cases := []struct {
		name, header, token string
	}{
		{"bearer", "Bearer jwt-token-123", "jwt-token-123"},
		{"api key", "ApiKey sk_test_key", "sk_test_key"},
		{"unknown scheme sends nothing", "Basic abc", ""},
		{"empty", "", ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			mock, host, port := startMock(t)
			c := newFastClient(t, host, port, func() (string, error) { return tc.header, nil })
			connect(t, mock, c)

			tokens := mock.ClientTokens()
			if len(tokens) != 1 || tokens[0] != tc.token {
				t.Errorf("tokens = %v, want [%q]", tokens, tc.token)
			}
		})
	}
}

func TestClient_AuthAccepted(t *testing.T) {
	mock, host, port := startMock(t)
	mock.SetAuthMode(testutil.AuthModeAPIKey)
	mock.AddValidAPIKey("sk_good")

	c := newFastClient(t, host, port, func() (string, error) { return "ApiKey sk_good", nil })
	connect(t, mock, c)
	if !c.IsConnected() {
		t.Error("expected connected with a valid API key")
	}
}

func TestClient_AuthRejectedSurfacesError(t *testing.T) {
	mock, host, port := startMock(t)
	mock.SetAuthMode(testutil.AuthModeAPIKey)
	mock.AddValidAPIKey("sk_good")

	c := newFastClient(t, host, port, func() (string, error) { return "ApiKey sk_bad", nil })
	c.Start()

	waitFor(t, "rejection error", func() bool { return c.LastError() != nil })
	if c.IsConnected() {
		t.Error("client must not report connected after a rejected connect")
	}
	msg := c.LastError().Error()
	if !strings.Contains(msg, "rejected") {
		t.Errorf("LastError = %q, want a rejection message", msg)
	}
	if strings.Contains(msg, "sk_bad") {
		t.Errorf("error leaks the credential: %q", msg)
	}
}

func TestClient_AuthProviderErrorDoesNotConnectAnonymously(t *testing.T) {
	mock, host, port := startMock(t)
	c := newFastClient(t, host, port, func() (string, error) { return "", errors.New("token expired") })
	c.Start()

	waitFor(t, "auth error", func() bool { return c.LastError() != nil })
	if !strings.Contains(c.LastError().Error(), "token expired") {
		t.Errorf("LastError = %v, want provider error", c.LastError())
	}
	time.Sleep(60 * time.Millisecond) // a few retry cycles
	if n := len(mock.ReceivedMessages()); n != 0 {
		t.Errorf("client connected without credentials (%d frames received)", n)
	}
	if c.IsConnected() {
		t.Error("client must not be connected")
	}
}

func TestClient_SetAuthProvider(t *testing.T) {
	mock, host, port := startMock(t)
	c := newFastClient(t, host, port, nil)
	c.SetAuthProvider(func() (string, error) { return "Bearer later", nil })
	connect(t, mock, c)
	if tokens := mock.ClientTokens(); len(tokens) != 1 || tokens[0] != "later" {
		t.Errorf("tokens = %v", tokens)
	}
}

func TestClient_RespondsToEnginePing(t *testing.T) {
	mock, host, port := startMock(t)
	mock.SetHeartbeat(30*time.Millisecond, 200*time.Millisecond)
	c := newFastClient(t, host, port, nil)
	connect(t, mock, c)

	waitFor(t, "pongs", func() bool { return mock.PongCount() >= 3 })
	if !c.IsConnected() {
		t.Error("connection should stay up while heartbeats flow")
	}
	if n := mock.ConnectedClients(); n != 1 {
		t.Errorf("ConnectedClients = %d, want 1 (no reconnect churn)", n)
	}
}

// silentServer completes the handshake, advertises a tiny heartbeat window and
// then never pings: a half-open connection from the client's point of view.
func silentServer(t *testing.T, connections *int32) *httptest.Server {
	t.Helper()
	upgrader := websocket.Upgrader{CheckOrigin: func(*http.Request) bool { return true }}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()
		atomic.AddInt32(connections, 1)
		_ = conn.WriteMessage(websocket.TextMessage, []byte(`0{"sid":"x","pingInterval":40,"pingTimeout":40}`))
		for {
			_, msg, err := conn.ReadMessage()
			if err != nil {
				return
			}
			if string(msg) == "40" {
				_ = conn.WriteMessage(websocket.TextMessage, []byte(`40{"sid":"y"}`))
			}
		}
	}))
	t.Cleanup(srv.Close)
	return srv
}

func TestClient_ReadDeadlineDetectsDeadConnection(t *testing.T) {
	var connections int32
	srv := silentServer(t, &connections)
	host, port := hostPort(t, srv.URL)
	c := newFastClient(t, host, port, nil)
	c.Start()

	// Without a read deadline the client would sit on the first connection
	// forever; with one it notices the silence and reconnects.
	waitFor(t, "reconnect after heartbeat timeout", func() bool {
		return atomic.LoadInt32(&connections) >= 2
	})
}

func TestClient_ReconnectsAfterDrop(t *testing.T) {
	mock, host, port := startMock(t)
	c := newFastClient(t, host, port, nil)
	connect(t, mock, c)

	mock.DisconnectClients()
	waitFor(t, "disconnect noticed", func() bool { return !c.IsConnected() || mock.ConnectedClients() == 1 })

	if err := mock.WaitForClients(1, 1, 3*time.Second); err != nil {
		t.Fatalf("client did not reconnect and resubscribe: %v", err)
	}
	waitFor(t, "reconnected", c.IsConnected)
	// A fresh snapshot arrives after reconnect.
	if m := nextMsg(t, c.AircraftMessages()); m.Type != string(AircraftSnapshot) {
		t.Errorf("after reconnect got %q, want snapshot", m.Type)
	}
}

func TestClient_ConnectFailureSetsError(t *testing.T) {
	// Nothing listens on this port.
	srv := httptest.NewServer(http.NotFoundHandler())
	host, port := hostPort(t, srv.URL)
	srv.Close()

	c := newFastClient(t, host, port, nil)
	c.Start()
	waitFor(t, "connect error", func() bool { return c.LastError() != nil })
	if c.IsConnected() {
		t.Error("should not be connected")
	}
}

func TestClient_NonSocketIOServerIsAnError(t *testing.T) {
	upgrader := websocket.Upgrader{CheckOrigin: func(*http.Request) bool { return true }}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()
		_ = conn.WriteMessage(websocket.TextMessage, []byte(`{"type":"hello"}`))
		time.Sleep(50 * time.Millisecond)
	}))
	defer srv.Close()
	host, port := hostPort(t, srv.URL)

	c := newFastClient(t, host, port, nil)
	c.Start()
	waitFor(t, "handshake error", func() bool {
		return c.LastError() != nil && strings.Contains(c.LastError().Error(), "handshake")
	})
}

func TestClient_ServerDisconnectPacket(t *testing.T) {
	mock, host, port := startMock(t)
	c := newFastClient(t, host, port, nil)
	connect(t, mock, c)

	if err := mock.SendRawMessage(testutil.EndpointAircraft, []byte("41")); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "disconnect error", func() bool {
		return c.LastError() != nil && strings.Contains(c.LastError().Error(), "disconnected")
	})
}

func TestClient_StopIsIdempotentAndUnblocks(t *testing.T) {
	mock, host, port := startMock(t)
	c := newFastClient(t, host, port, nil)
	connect(t, mock, c)

	c.Stop()
	c.Stop() // must not panic

	select {
	case <-c.Done():
	case <-time.After(time.Second):
		t.Fatal("Done not closed after Stop")
	}
	waitFor(t, "server sees disconnect", func() bool { return mock.ConnectedClients() == 0 })
	waitFor(t, "state disconnected", func() bool { return !c.IsConnected() })
}

func TestClient_StopBeforeStartAndDuringBackoff(t *testing.T) {
	c := NewClient("127.0.0.1", 1, 5)
	c.Stop()
	c.Start() // returns immediately because the client is stopped
	select {
	case <-c.Done():
	default:
		t.Fatal("Done should be closed")
	}

	// Stop while waiting out a long reconnect delay.
	c2 := NewClient("127.0.0.1", 1, 30)
	c2.Start()
	waitFor(t, "first failure", func() bool { return c2.LastError() != nil })
	c2.Stop()
}

func TestClient_StopWhileDeliveryBlocked(t *testing.T) {
	mock, host, port := startMock(t)
	c := newFastClient(t, host, port, nil)
	c.Start()
	if err := mock.WaitForClients(1, 1, 3*time.Second); err != nil {
		t.Fatal(err)
	}
	// Flood without draining so delivery blocks on the full channel.
	for n := 0; n < 300; n++ {
		_ = mock.SendAircraftNew(testutil.Aircraft{Hex: "A" + strconv.Itoa(n)})
	}
	time.Sleep(50 * time.Millisecond)
	c.Stop()
	waitFor(t, "session ends", func() bool { return mock.ConnectedClients() == 0 })
}

// ---------------------------------------------------------------------------
// Event translation
// ---------------------------------------------------------------------------

func TestClient_AircraftSnapshot(t *testing.T) {
	mock, host, port := startMock(t)
	c := newFastClient(t, host, port, nil)
	connect(t, mock, c)

	err := mock.SendAircraftSnapshot([]testutil.Aircraft{
		{Hex: "ABC123", Flight: "UAL1", Lat: f64(37.5), Lon: f64(-122.1), AltBaro: i(35000)},
		{Hex: "DEF456", Flight: "DAL2"},
	})
	if err != nil {
		t.Fatal(err)
	}

	m := nextMsg(t, c.AircraftMessages())
	if m.Type != string(AircraftSnapshot) {
		t.Fatalf("type = %q", m.Type)
	}
	aircraft, err := ParseAircraftSnapshot(m.Data)
	if err != nil {
		t.Fatal(err)
	}
	if len(aircraft) != 2 || aircraft[0].Hex != "ABC123" || aircraft[1].Hex != "DEF456" {
		t.Errorf("aircraft = %+v", aircraft)
	}
	if aircraft[0].AltBaro == nil || *aircraft[0].AltBaro != 35000 {
		t.Errorf("alt_baro = %v", aircraft[0].AltBaro)
	}
}

func TestClient_SnapshotWithGroundAltitude(t *testing.T) {
	mock, host, port := startMock(t)
	c := newFastClient(t, host, port, nil)
	connect(t, mock, c)

	// readsb reports alt_baro as the string "ground" for surface targets;
	// one such aircraft must not wipe out the whole snapshot.
	raw := `42["aircraft:snapshot",{"aircraft":[` +
		`{"hex":"aaa111","flight":"TAXI1","alt_baro":"ground","alt":"ground"},` +
		`{"hex":"bbb222","flight":"FLY2","alt_baro":12000.0,"alt":12000}` +
		`],"count":2,"timestamp":"2026-01-01T00:00:00Z"}]`
	if err := mock.SendRawMessage(testutil.EndpointAircraft, []byte(raw)); err != nil {
		t.Fatal(err)
	}

	m := nextMsg(t, c.AircraftMessages())
	aircraft, err := ParseAircraftSnapshot(m.Data)
	if err != nil {
		t.Fatal(err)
	}
	if len(aircraft) != 2 {
		t.Fatalf("got %d aircraft, want 2", len(aircraft))
	}
	if aircraft[0].AltBaro == nil || *aircraft[0].AltBaro != 0 {
		t.Errorf("ground alt_baro = %v, want 0", aircraft[0].AltBaro)
	}
	if aircraft[1].AltBaro == nil || *aircraft[1].AltBaro != 12000 {
		t.Errorf("airborne alt_baro = %v, want 12000", aircraft[1].AltBaro)
	}
}

func TestClient_DeltaUpdateMergesPartialRecord(t *testing.T) {
	mock, host, port := startMock(t)
	c := newFastClient(t, host, port, nil)
	connect(t, mock, c)

	if err := mock.SendAircraftSnapshot([]testutil.Aircraft{
		{Hex: "ABC123", Flight: "UAL1", Squawk: "1200", Lat: f64(37.0), Lon: f64(-122.0), AltBaro: i(10000)},
	}); err != nil {
		t.Fatal(err)
	}
	nextMsg(t, c.AircraftMessages())

	// The server's delta carries only hex + changed fields.
	if err := mock.SendAircraftUpdate(testutil.Aircraft{Hex: "ABC123", Lat: f64(37.5), AltBaro: i(11000)}); err != nil {
		t.Fatal(err)
	}
	m := nextMsg(t, c.AircraftMessages())
	if m.Type != string(AircraftUpdate) {
		t.Fatalf("type = %q", m.Type)
	}
	ac, err := ParseAircraft(m.Data)
	if err != nil {
		t.Fatal(err)
	}
	if ac.Flight != "UAL1" || ac.Squawk != "1200" {
		t.Errorf("unchanged fields lost by the delta: flight=%q squawk=%q", ac.Flight, ac.Squawk)
	}
	if ac.Lat == nil || *ac.Lat != 37.5 || ac.Lon == nil || *ac.Lon != -122.0 {
		t.Errorf("position = %v,%v", ac.Lat, ac.Lon)
	}
	if ac.AltBaro == nil || *ac.AltBaro != 11000 {
		t.Errorf("alt = %v", ac.AltBaro)
	}
}

func TestClient_DeltaAddedAndRemoved(t *testing.T) {
	mock, host, port := startMock(t)
	c := newFastClient(t, host, port, nil)
	connect(t, mock, c)

	err := mock.SendEvent(testutil.EndpointAircraft, "aircraft:update", map[string]interface{}{
		"type":    "delta",
		"added":   []testutil.Aircraft{{Hex: "NEW001", Flight: "NEW1"}},
		"updated": []testutil.Aircraft{},
		"removed": []string{"OLD001"},
	})
	if err != nil {
		t.Fatal(err)
	}

	// Removal is delivered first.
	m := nextMsg(t, c.AircraftMessages())
	if m.Type != string(AircraftRemove) {
		t.Fatalf("first = %q, want remove", m.Type)
	}
	if ac, _ := ParseAircraft(m.Data); ac == nil || ac.Hex != "OLD001" {
		t.Errorf("removed = %+v", ac)
	}
	m = nextMsg(t, c.AircraftMessages())
	if ac, _ := ParseAircraft(m.Data); m.Type != string(AircraftUpdate) || ac == nil || ac.Hex != "NEW001" {
		t.Errorf("added: type=%q ac=%+v", m.Type, ac)
	}
}

func TestClient_FullUpdateIsASnapshot(t *testing.T) {
	mock, host, port := startMock(t)
	c := newFastClient(t, host, port, nil)
	connect(t, mock, c)

	err := mock.SendEvent(testutil.EndpointAircraft, "aircraft:update", map[string]interface{}{
		"type":     "full",
		"aircraft": []testutil.Aircraft{{Hex: "F00001"}, {Hex: "F00002"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	m := nextMsg(t, c.AircraftMessages())
	if m.Type != string(AircraftSnapshot) {
		t.Fatalf("type = %q, want snapshot (authoritative)", m.Type)
	}
	if aircraft, _ := ParseAircraftSnapshot(m.Data); len(aircraft) != 2 {
		t.Errorf("aircraft = %+v", aircraft)
	}
}

func TestClient_UntypedUpdateList(t *testing.T) {
	mock, host, port := startMock(t)
	c := newFastClient(t, host, port, nil)
	connect(t, mock, c)

	err := mock.SendEvent(testutil.EndpointAircraft, "aircraft:update", map[string]interface{}{
		"aircraft": []testutil.Aircraft{{Hex: "U00001", Flight: "ONE"}, {Hex: "U00002", Flight: "TWO"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{"U00001", "U00002"} {
		m := nextMsg(t, c.AircraftMessages())
		if ac, _ := ParseAircraft(m.Data); m.Type != string(AircraftUpdate) || ac == nil || ac.Hex != want {
			t.Errorf("type=%q ac=%+v want %s", m.Type, ac, want)
		}
	}
}

func TestClient_AircraftNewAndRemove(t *testing.T) {
	mock, host, port := startMock(t)
	c := newFastClient(t, host, port, nil)
	connect(t, mock, c)

	if err := mock.SendAircraftNew(testutil.Aircraft{Hex: "NEW123", Flight: "NEW1", Military: true}); err != nil {
		t.Fatal(err)
	}
	m := nextMsg(t, c.AircraftMessages())
	ac, err := ParseAircraft(m.Data)
	if err != nil || m.Type != string(AircraftNew) || ac.Hex != "NEW123" || !ac.Military {
		t.Errorf("new: type=%q ac=%+v err=%v", m.Type, ac, err)
	}

	if err := mock.SendAircraftRemove("NEW123"); err != nil {
		t.Fatal(err)
	}
	m = nextMsg(t, c.AircraftMessages())
	ac, err = ParseAircraft(m.Data)
	if err != nil || m.Type != string(AircraftRemove) || ac.Hex != "NEW123" {
		t.Errorf("remove: type=%q ac=%+v err=%v", m.Type, ac, err)
	}
}

func TestClient_ACARSMessageAndSnapshot(t *testing.T) {
	mock, host, port := startMock(t)
	c := newFastClient(t, host, port, nil)
	connect(t, mock, c)

	if err := mock.SendACARSMessage(testutil.ACARSMessage{Callsign: "UAL1", Label: "H1", Text: "hello"}); err != nil {
		t.Fatal(err)
	}
	m := nextMsg(t, c.ACARSMessages())
	if m.Type != string(ACARSMessage) {
		t.Fatalf("type = %q", m.Type)
	}
	list, err := ParseACARSData(m.Data)
	if err != nil || len(list) != 1 || list[0].Callsign != "UAL1" || list[0].Text != "hello" {
		t.Errorf("acars = %+v err=%v", list, err)
	}

	// Server snapshot is newest-first; the client hands it over oldest-first.
	if err := mock.SendACARSSnapshot([]testutil.ACARSMessage{
		{Callsign: "NEWEST", Label: "A"}, {Callsign: "MIDDLE", Label: "B"}, {Callsign: "OLDEST", Label: "C"},
	}); err != nil {
		t.Fatal(err)
	}
	m = nextMsg(t, c.ACARSMessages())
	if m.Type != string(ACARSSnapshot) {
		t.Fatalf("type = %q", m.Type)
	}
	list, err = ParseACARSData(m.Data)
	if err != nil || len(list) != 3 || list[0].Callsign != "OLDEST" || list[2].Callsign != "NEWEST" {
		t.Errorf("snapshot = %+v err=%v", list, err)
	}
}

func TestClient_IgnoresMalformedAndForeignFrames(t *testing.T) {
	mock, host, port := startMock(t)
	c := newFastClient(t, host, port, nil)
	connect(t, mock, c)

	for _, frame := range []string{
		`42not json`,
		`42[]`,
		`42[123]`,
		`42["aircraft:snapshot","not an object"]`,
		`42["aircraft:update",5]`,
		`42["aircraft:new",5]`,
		`42["aircraft:remove",5]`,
		`42["acars:snapshot",5]`,
		`42["acars:message"]`,
		`42["aircraft:update",{"updated":[{"flight":"no hex"},"garbage"]}]`,
		`42["aircraft:remove",{"icaos":[""]}]`,
		`42/audio,["aircraft:new",{"aircraft":[{"hex":"WRONGNS"}]}]`,
		`42["some:other:event",{"x":1}]`,
		`4`,
		``,
		`6`,
	} {
		if err := mock.SendRawMessage(testutil.EndpointAircraft, []byte(frame)); err != nil {
			t.Fatal(err)
		}
	}
	// A valid event after the junk still arrives, and nothing else did.
	if err := mock.SendAircraftNew(testutil.Aircraft{Hex: "GOOD01"}); err != nil {
		t.Fatal(err)
	}
	m := nextMsg(t, c.AircraftMessages())
	if ac, _ := ParseAircraft(m.Data); ac == nil || ac.Hex != "GOOD01" {
		t.Errorf("got %q %s, want GOOD01", m.Type, m.Data)
	}
	if !c.IsConnected() {
		t.Error("junk frames must not drop the connection")
	}
}

func TestClient_AckIDIsSkipped(t *testing.T) {
	mock, host, port := startMock(t)
	c := newFastClient(t, host, port, nil)
	connect(t, mock, c)

	if err := mock.SendRawMessage(testutil.EndpointAircraft,
		[]byte(`4217["aircraft:remove",{"icaos":["ACK001"]}]`)); err != nil {
		t.Fatal(err)
	}
	m := nextMsg(t, c.AircraftMessages())
	if ac, _ := ParseAircraft(m.Data); m.Type != string(AircraftRemove) || ac == nil || ac.Hex != "ACK001" {
		t.Errorf("type=%q data=%s", m.Type, m.Data)
	}
}

// ---------------------------------------------------------------------------
// Unit tests
// ---------------------------------------------------------------------------

func TestEndpointURL(t *testing.T) {
	c := NewClient("example.com", 8443, 2)
	if got, want := c.endpointURL(), "ws://example.com:8443/socket.io/?EIO=4&transport=websocket"; got != want {
		t.Errorf("plain: %q, want %q", got, want)
	}
	c.SetSecure(true)
	if got, want := c.endpointURL(), "wss://example.com:8443/socket.io/?EIO=4&transport=websocket"; got != want {
		t.Errorf("tls: %q, want %q", got, want)
	}
}

func TestBackoffDelay(t *testing.T) {
	c := NewClient("h", 1, 2)
	if d := c.backoffDelay(0); d != 2*time.Second {
		t.Errorf("after healthy session: %v, want base", d)
	}
	if d := c.backoffDelay(1); d != 2*time.Second {
		t.Errorf("first failure: %v, want base", d)
	}
	prevMax := time.Duration(0)
	for n := 2; n <= 12; n++ {
		d := c.backoffDelay(n)
		if d > time.Duration(float64(maxReconnectDelay)*1.2)+time.Millisecond {
			t.Errorf("failures=%d delay %v exceeds cap", n, d)
		}
		if d < 2*time.Second {
			t.Errorf("failures=%d delay %v below base", n, d)
		}
		if d > prevMax {
			prevMax = d
		}
	}
	if prevMax < 10*time.Second {
		t.Errorf("backoff never grew (max %v)", prevMax)
	}

	// A base above the cap is honored rather than shortened.
	big := NewClient("h", 1, 120)
	if d := big.backoffDelay(5); d < 96*time.Second {
		t.Errorf("large base shortened to %v", d)
	}
	zero := NewClient("h", 1, 0)
	if d := zero.backoffDelay(3); d != 0 {
		t.Errorf("zero base: %v", d)
	}
}

func TestParseSocketIOPacket(t *testing.T) {
	typ, payload, ok := parseSocketIOPacket([]byte(`2["e",1]`))
	if !ok || typ != sioEvent || string(payload) != `["e",1]` {
		t.Errorf("event: %c %s %v", typ, payload, ok)
	}
	typ, payload, ok = parseSocketIOPacket([]byte(`0{"sid":"a"}`))
	if !ok || typ != sioConnect || string(payload) != `{"sid":"a"}` {
		t.Errorf("connect: %c %s %v", typ, payload, ok)
	}
	if _, _, ok = parseSocketIOPacket([]byte(`2/audio,["e"]`)); ok {
		t.Error("namespaced packet should be ignored")
	}
	if _, _, ok = parseSocketIOPacket(nil); ok {
		t.Error("empty packet should be ignored")
	}
}

func TestParseAltitude(t *testing.T) {
	cases := []struct {
		in   string
		want *int
	}{
		{`35000`, i(35000)},
		{`1200.7`, i(1200)},
		{`-150`, i(-150)},
		{`"ground"`, i(0)},
		{`"GROUND"`, i(0)},
		{`"4500"`, i(4500)},
		{`"n/a"`, nil},
		{`null`, nil},
		{``, nil},
		{`{}`, nil},
	}
	for _, tc := range cases {
		got := parseAltitude(json.RawMessage(tc.in))
		switch {
		case got == nil && tc.want == nil:
		case got == nil || tc.want == nil || *got != *tc.want:
			t.Errorf("parseAltitude(%s) = %v, want %v", tc.in, got, tc.want)
		}
	}
}

func TestParseAircraft_AllFields(t *testing.T) {
	data := json.RawMessage(`{
		"hex":"ABC123","flight":"UAL123","lat":37.7749,"lon":-122.4194,
		"alt_baro":35000,"alt":35100,"gs":450.5,"track":270.0,"baro_rate":-500.0,
		"vr":-480.0,"squawk":"1200","rssi":-10.5,"t":"B738","military":true,
		"distance_nm":25.5,"bearing":180.0,"unknown_field":{"x":1}}`)
	ac, err := ParseAircraft(data)
	if err != nil {
		t.Fatal(err)
	}
	if ac.Hex != "ABC123" || ac.Flight != "UAL123" || ac.Squawk != "1200" || ac.Type != "B738" || !ac.Military {
		t.Errorf("strings: %+v", ac)
	}
	if *ac.Lat != 37.7749 || *ac.Lon != -122.4194 || *ac.GS != 450.5 || *ac.Track != 270.0 {
		t.Errorf("position: %+v", ac)
	}
	if *ac.AltBaro != 35000 || *ac.Alt != 35100 || *ac.BaroRate != -500.0 || *ac.VR != -480.0 {
		t.Errorf("vertical: %+v", ac)
	}
	if *ac.RSSI != -10.5 || *ac.Distance != 25.5 || *ac.Bearing != 180.0 {
		t.Errorf("misc: %+v", ac)
	}
}

func TestParseAircraft_PartialAndInvalid(t *testing.T) {
	ac, err := ParseAircraft(json.RawMessage(`{"hex":"ABC123"}`))
	if err != nil {
		t.Fatal(err)
	}
	if ac.Lat != nil || ac.AltBaro != nil || ac.Alt != nil || ac.Flight != "" {
		t.Errorf("absent fields should be zero: %+v", ac)
	}
	if _, err := ParseAircraft(json.RawMessage(`not json`)); err == nil {
		t.Error("expected error for invalid JSON")
	}
	if _, err := ParseAircraft(json.RawMessage(`{"hex":123}`)); err == nil {
		t.Error("expected error for wrong field type")
	}
}

func TestParseAircraftSnapshot_Formats(t *testing.T) {
	list, err := ParseAircraftSnapshot(json.RawMessage(`{"aircraft":[{"hex":"A"},{"hex":"B"}],"count":2}`))
	if err != nil || len(list) != 2 || list[0].Hex != "A" {
		t.Errorf("list form: %+v %v", list, err)
	}
	byHex, err := ParseAircraftSnapshot(json.RawMessage(`{"aircraft":{"A":{"hex":"A"},"B":{"hex":"B"}}}`))
	if err != nil || len(byHex) != 2 {
		t.Errorf("map form: %+v %v", byHex, err)
	}
	bare, err := ParseAircraftSnapshot(json.RawMessage(`[{"hex":"A"}]`))
	if err != nil || len(bare) != 1 {
		t.Errorf("bare array: %+v %v", bare, err)
	}
	empty, err := ParseAircraftSnapshot(json.RawMessage(`{"aircraft":[]}`))
	if err != nil || len(empty) != 0 {
		t.Errorf("empty: %+v %v", empty, err)
	}
	// One malformed aircraft is skipped, not fatal.
	mixed, err := ParseAircraftSnapshot(json.RawMessage(`{"aircraft":[{"hex":"A"},{"hex":5},"x",{"hex":"B"}]}`))
	if err != nil || len(mixed) != 2 {
		t.Errorf("mixed: %+v %v", mixed, err)
	}
	for _, bad := range []string{`not json`, `{"aircraft":"nope"}`, `{"other":1}`, `"str"`} {
		if _, err := ParseAircraftSnapshot(json.RawMessage(bad)); err == nil {
			t.Errorf("expected error for %s", bad)
		}
	}
}

func TestParseACARSData(t *testing.T) {
	single, err := ParseACARSData(json.RawMessage(`{"callsign":"UAL1","flight":"UA1","label":"H1","text":"hi"}`))
	if err != nil || len(single) != 1 || single[0].Flight != "UA1" || single[0].Label != "H1" {
		t.Errorf("single: %+v %v", single, err)
	}
	list, err := ParseACARSData(json.RawMessage(`[{"callsign":"A"},{"callsign":"B"}]`))
	if err != nil || len(list) != 2 || list[1].Callsign != "B" {
		t.Errorf("list: %+v %v", list, err)
	}
	if _, err := ParseACARSData(json.RawMessage(`not json`)); err == nil {
		t.Error("expected error")
	}
}

func TestNewClientDefaults(t *testing.T) {
	c := NewClient("localhost", 8080, 5)
	if c.host != "localhost" || c.port != 8080 || c.reconnectDelay != 5*time.Second {
		t.Errorf("fields: %+v", c)
	}
	if c.AircraftMessages() == nil || c.ACARSMessages() == nil || c.Done() == nil {
		t.Error("channels must be initialized")
	}
	if cap(c.aircraftMsgCh) != 100 || cap(c.acarsMsgCh) != 100 {
		t.Error("unexpected channel capacity")
	}
	if c.authProvider != nil || c.secure {
		t.Error("unexpected defaults")
	}
	withAuth := NewClientWithAuth("localhost", 8080, 5, func() (string, error) { return "Bearer t", nil })
	if withAuth.getAuthProvider() == nil {
		t.Error("auth provider not set")
	}
}

func TestMessageTypeConstants(t *testing.T) {
	want := map[MessageType]string{
		AircraftSnapshot: "aircraft:snapshot",
		AircraftUpdate:   "aircraft:update",
		AircraftNew:      "aircraft:new",
		AircraftRemove:   "aircraft:remove",
		ACARSMessage:     "acars:message",
		ACARSSnapshot:    "acars:snapshot",
	}
	for got, w := range want {
		if string(got) != w {
			t.Errorf("%q != %q", got, w)
		}
	}
	if StateDisconnected != 0 || StateConnecting != 1 || StateConnected != 2 {
		t.Error("state values changed")
	}
}
