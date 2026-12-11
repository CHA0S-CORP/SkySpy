// Package ws provides the real-time client for the SkySpy server.
//
// The server speaks Socket.IO v4 (Engine.IO v4) at /socket.io/ - there is no
// raw WebSocket endpoint. This package implements the small subset of the
// protocol the TUI needs (WebSocket transport, default namespace, plain
// events) and translates the server's event payloads into the per-aircraft
// messages the Bubble Tea models consume.
//
//nolint:gocritic // paramTypeCombine style preference
package ws

import (
	"encoding/json"
	"fmt"
	"math/rand"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/gorilla/websocket"
)

// MessageType represents the type of a real-time message
type MessageType string

const (
	AircraftSnapshot MessageType = "aircraft:snapshot"
	AircraftUpdate   MessageType = "aircraft:update"
	AircraftNew      MessageType = "aircraft:new"
	AircraftRemove   MessageType = "aircraft:remove"
	ACARSMessage     MessageType = "acars:message"
	ACARSSnapshot    MessageType = "acars:snapshot"
)

// Socket.IO path and topics used by the client.
const (
	socketIOPath  = "/socket.io/"
	topicAircraft = "aircraft"
	topicACARS    = "acars"
)

// Engine.IO v4 packet types (first character of every frame).
const (
	eioOpen    = '0'
	eioClose   = '1'
	eioPing    = '2'
	eioPong    = '3'
	eioMessage = '4'
)

// Socket.IO v4 packet types (second character of an Engine.IO message frame).
const (
	sioConnect      = '0'
	sioDisconnect   = '1'
	sioEvent        = '2'
	sioConnectError = '4'
)

const (
	handshakeTimeout = 10 * time.Second
	writeTimeout     = 10 * time.Second
	// Defaults used when the server's open packet omits the ping settings.
	defaultPingInterval = 25 * time.Second
	defaultPingTimeout  = 20 * time.Second
	// maxReconnectDelay caps the exponential reconnect backoff.
	maxReconnectDelay = 30 * time.Second
	// maxFrameBytes bounds a single frame so a misbehaving server can't
	// exhaust memory (aircraft snapshots are well under this).
	maxFrameBytes = 64 << 20
)

// Message represents a real-time message delivered to the TUI.
//
// Type is one of the MessageType values. For aircraft:new / aircraft:update
// Data is one complete aircraft object; for aircraft:remove it is
// {"hex": "..."}; for aircraft:snapshot it is {"aircraft": [...]}; for
// acars:message it is one message and for acars:snapshot an array of them.
type Message struct {
	Type string          `json:"type"`
	Data json.RawMessage `json:"data"`
}

// Aircraft represents aircraft data from the server
type Aircraft struct {
	Hex      string   `json:"hex"`
	Flight   string   `json:"flight"`
	Lat      *float64 `json:"lat"`
	Lon      *float64 `json:"lon"`
	AltBaro  *int     `json:"alt_baro"`
	Alt      *int     `json:"alt"`
	GS       *float64 `json:"gs"`
	Track    *float64 `json:"track"`
	BaroRate *float64 `json:"baro_rate"`
	VR       *float64 `json:"vr"`
	Squawk   string   `json:"squawk"`
	RSSI     *float64 `json:"rssi"`
	Type     string   `json:"t"`
	Military bool     `json:"military"`
	Distance *float64 `json:"distance_nm"`
	Bearing  *float64 `json:"bearing"`
}

// UnmarshalJSON decodes an aircraft, tolerating the readsb convention of
// sending the string "ground" (instead of a number) for the altitude of an
// aircraft on the surface, and fractional altitudes.
func (a *Aircraft) UnmarshalJSON(data []byte) error {
	type plain Aircraft
	aux := struct {
		*plain
		AltBaro json.RawMessage `json:"alt_baro"`
		Alt     json.RawMessage `json:"alt"`
	}{plain: (*plain)(a)}
	if err := json.Unmarshal(data, &aux); err != nil {
		return err
	}
	a.AltBaro = parseAltitude(aux.AltBaro)
	a.Alt = parseAltitude(aux.Alt)
	return nil
}

// parseAltitude accepts a JSON number or the string "ground" (-> 0). Anything
// else (null, absent, unknown string) means "no altitude".
func parseAltitude(raw json.RawMessage) *int {
	if len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	var f float64
	if err := json.Unmarshal(raw, &f); err == nil {
		v := int(f)
		return &v
	}
	var s string
	if err := json.Unmarshal(raw, &s); err == nil {
		s = strings.TrimSpace(s)
		if strings.EqualFold(s, "ground") {
			v := 0
			return &v
		}
		if n, convErr := strconv.ParseFloat(s, 64); convErr == nil {
			v := int(n)
			return &v
		}
	}
	return nil
}

// AircraftSnapshotData represents snapshot data containing multiple aircraft
type AircraftSnapshotData struct {
	Aircraft map[string]Aircraft `json:"aircraft"`
}

// ACARSData represents ACARS message data
type ACARSData struct {
	Callsign string `json:"callsign"`
	Flight   string `json:"flight"`
	Label    string `json:"label"`
	Text     string `json:"text"`
}

// ClientState represents the connection state
type ClientState int

const (
	StateDisconnected ClientState = iota
	StateConnecting
	StateConnected
)

// AuthProvider is a function that returns the current auth header value
// ("Bearer <jwt>" or "ApiKey <key>"). The client sends the bare credential in
// the Socket.IO connect auth payload ({"token": ...}).
type AuthProvider func() (string, error)

// Client handles the real-time connection to the SkySpy server
type Client struct {
	host           string
	port           int
	secure         bool
	reconnectDelay time.Duration
	state          ClientState // aircraft stream state (drives IsConnected)
	acarsState     ClientState // ACARS topic state, tracked separately
	authProvider   AuthProvider
	lastErr        error
	mu             sync.RWMutex
	stopOnce       sync.Once
	stopCh         chan struct{}
	aircraftMsgCh  chan Message
	acarsMsgCh     chan Message
}

// NewClient creates a new client. reconnectDelay is the base reconnect delay in
// seconds; consecutive failures back off exponentially from it.
func NewClient(host string, port int, reconnectDelay int) *Client {
	return &Client{
		host:           host,
		port:           port,
		reconnectDelay: time.Duration(reconnectDelay) * time.Second,
		state:          StateDisconnected,
		acarsState:     StateDisconnected,
		stopCh:         make(chan struct{}),
		aircraftMsgCh:  make(chan Message, 100),
		acarsMsgCh:     make(chan Message, 100),
	}
}

// NewClientWithAuth creates a new client with authentication
func NewClientWithAuth(host string, port int, reconnectDelay int, authProvider AuthProvider) *Client {
	client := NewClient(host, port, reconnectDelay)
	client.authProvider = authProvider
	return client
}

// SetAuthProvider sets the authentication provider
func (c *Client) SetAuthProvider(provider AuthProvider) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.authProvider = provider
}

// SetSecure selects wss:// (TLS, certificate verification always on) instead
// of ws://. Call before Start.
func (c *Client) SetSecure(secure bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.secure = secure
}

// State returns the current aircraft connection state
func (c *Client) State() ClientState {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.state
}

// IsConnected returns true if the aircraft stream is established
func (c *Client) IsConnected() bool {
	return c.State() == StateConnected
}

// ACARSState returns the current ACARS stream state
func (c *Client) ACARSState() ClientState {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.acarsState
}

// IsACARSConnected returns true if the ACARS topic is subscribed
func (c *Client) IsACARSConnected() bool {
	return c.ACARSState() == StateConnected
}

// LastError returns the most recent connection/authentication error, or nil
// while connected. It never contains credentials.
func (c *Client) LastError() error {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.lastErr
}

// AircraftMessages returns the channel for aircraft messages
func (c *Client) AircraftMessages() <-chan Message {
	return c.aircraftMsgCh
}

// ACARSMessages returns the channel for ACARS messages
func (c *Client) ACARSMessages() <-chan Message {
	return c.acarsMsgCh
}

// Start begins the connection goroutine
func (c *Client) Start() {
	go c.run()
}

// Stop closes the connection. It is safe to call multiple times.
func (c *Client) Stop() {
	c.stopOnce.Do(func() {
		close(c.stopCh)
	})
}

// Done returns a channel that is closed when the client is stopped
func (c *Client) Done() <-chan struct{} {
	return c.stopCh
}

func (c *Client) setAircraftState(state ClientState) {
	c.mu.Lock()
	c.state = state
	c.mu.Unlock()
}

func (c *Client) setACARSState(state ClientState) {
	c.mu.Lock()
	c.acarsState = state
	c.mu.Unlock()
}

func (c *Client) setStates(state ClientState) {
	c.mu.Lock()
	c.state = state
	c.acarsState = state
	c.mu.Unlock()
}

func (c *Client) setLastError(err error) {
	c.mu.Lock()
	c.lastErr = err
	c.mu.Unlock()
}

func (c *Client) getAuthProvider() AuthProvider {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.authProvider
}

func (c *Client) stopped() bool {
	select {
	case <-c.stopCh:
		return true
	default:
		return false
	}
}

// endpointURL builds the Engine.IO v4 WebSocket-transport URL.
func (c *Client) endpointURL() string {
	c.mu.RLock()
	secure := c.secure
	c.mu.RUnlock()
	scheme := "ws"
	if secure {
		scheme = "wss"
	}
	u := url.URL{
		Scheme:   scheme,
		Host:     fmt.Sprintf("%s:%d", c.host, c.port),
		Path:     socketIOPath,
		RawQuery: "EIO=4&transport=websocket",
	}
	return u.String()
}

// backoffDelay returns the wait before reconnect attempt n (n = number of
// consecutive failed sessions; 0 = the previous session was healthy). It grows
// exponentially from the configured base, is capped, and carries jitter so a
// fleet of clients doesn't reconnect in lockstep.
func (c *Client) backoffDelay(failures int) time.Duration {
	base := c.reconnectDelay
	if base <= 0 {
		return 0
	}
	limit := maxReconnectDelay
	if base > limit {
		limit = base
	}
	delay := base
	for i := 1; i < failures && delay < limit; i++ {
		delay *= 2
	}
	if delay > limit {
		delay = limit
	}
	if failures > 1 {
		// +/-20% jitter (math/rand is fine: this is not security-sensitive)
		delay = time.Duration(float64(delay) * (0.8 + 0.4*rand.Float64()))
	}
	return delay
}

// run is the reconnect loop.
func (c *Client) run() {
	failures := 0
	for {
		if c.stopped() {
			return
		}

		c.setStates(StateConnecting)
		established, err := c.session()
		c.setStates(StateDisconnected)

		if c.stopped() {
			return
		}
		if err != nil {
			c.setLastError(err)
		}
		if established {
			failures = 0
		} else {
			failures++
		}

		select {
		case <-c.stopCh:
			return
		case <-time.After(c.backoffDelay(failures)):
		}
	}
}

// authToken resolves the bare credential for the Socket.IO auth payload. An
// error means an auth provider is configured but failed - the caller must not
// fall back to an anonymous connection.
func (c *Client) authToken() (token string, err error) {
	provider := c.getAuthProvider()
	if provider == nil {
		return "", nil
	}
	header, err := provider()
	if err != nil {
		return "", fmt.Errorf("authentication unavailable: %w", err)
	}
	switch {
	case strings.HasPrefix(header, "Bearer "):
		return strings.TrimPrefix(header, "Bearer "), nil
	case strings.HasPrefix(header, "ApiKey "):
		return strings.TrimPrefix(header, "ApiKey "), nil
	default:
		// Unknown scheme: don't guess, connect without a credential.
		return "", nil
	}
}

// session runs one connection until it ends. established reports whether the
// Socket.IO namespace connect succeeded (used to reset the backoff).
//
//nolint:gocyclo // protocol state machine - cohesive, splitting hurts readability
func (c *Client) session() (established bool, err error) {
	token, err := c.authToken()
	if err != nil {
		return false, err
	}

	dialer := websocket.Dialer{HandshakeTimeout: handshakeTimeout}
	conn, resp, err := dialer.Dial(c.endpointURL(), nil)
	if resp != nil && resp.Body != nil {
		_ = resp.Body.Close()
	}
	if err != nil {
		return false, fmt.Errorf("connect failed: %w", err)
	}
	conn.SetReadLimit(maxFrameBytes)

	// Unblock the read loop promptly on Stop().
	sessionDone := make(chan struct{})
	defer close(sessionDone)
	go func() {
		select {
		case <-c.stopCh:
		case <-sessionDone:
		}
		_ = conn.Close()
	}()

	// Engine.IO open packet carries the heartbeat settings.
	_ = conn.SetReadDeadline(time.Now().Add(handshakeTimeout))
	_, frame, err := conn.ReadMessage()
	if err != nil {
		return false, fmt.Errorf("handshake failed: %w", err)
	}
	if len(frame) == 0 || frame[0] != eioOpen {
		return false, fmt.Errorf("handshake failed: unexpected first packet")
	}
	var open struct {
		PingInterval int `json:"pingInterval"`
		PingTimeout  int `json:"pingTimeout"`
	}
	_ = json.Unmarshal(frame[1:], &open)
	pingInterval := time.Duration(open.PingInterval) * time.Millisecond
	if pingInterval <= 0 {
		pingInterval = defaultPingInterval
	}
	pingTimeout := time.Duration(open.PingTimeout) * time.Millisecond
	if pingTimeout <= 0 {
		pingTimeout = defaultPingTimeout
	}
	// The server pings every pingInterval; silence for longer than
	// interval+timeout means the link is dead (half-open TCP etc.).
	readWindow := pingInterval + pingTimeout

	// Socket.IO CONNECT to the default namespace, with the auth payload.
	connectPacket := "40"
	if token != "" {
		authJSON, marshalErr := json.Marshal(map[string]string{"token": token})
		if marshalErr != nil {
			return false, marshalErr
		}
		connectPacket += string(authJSON)
	}
	if err := c.write(conn, connectPacket); err != nil {
		return false, fmt.Errorf("handshake failed: %w", err)
	}

	cache := make(aircraftCache)

	for {
		_ = conn.SetReadDeadline(time.Now().Add(readWindow))
		_, frame, err := conn.ReadMessage()
		if err != nil {
			if c.stopped() {
				return established, nil
			}
			return established, fmt.Errorf("connection lost: %w", err)
		}
		if len(frame) == 0 {
			continue
		}

		switch frame[0] {
		case eioPing:
			if err := c.write(conn, string(rune(eioPong))+string(frame[1:])); err != nil {
				return established, fmt.Errorf("connection lost: %w", err)
			}
		case eioClose:
			return established, fmt.Errorf("server closed the connection")
		case eioMessage:
			pktType, payload, ok := parseSocketIOPacket(frame[1:])
			if !ok {
				continue
			}
			switch pktType {
			case sioConnect:
				established = true
				c.setLastError(nil)
				c.setAircraftState(StateConnected)
				sub, _ := json.Marshal([]interface{}{
					"subscribe",
					map[string]interface{}{"topics": []string{topicAircraft, topicACARS}},
				})
				if err := c.write(conn, "42"+string(sub)); err != nil {
					return established, fmt.Errorf("connection lost: %w", err)
				}
			case sioConnectError:
				var rejection struct {
					Message string `json:"message"`
				}
				_ = json.Unmarshal(payload, &rejection)
				if rejection.Message == "" {
					rejection.Message = "connection rejected by server"
				}
				return false, fmt.Errorf("server rejected connection: %s", rejection.Message)
			case sioDisconnect:
				return established, fmt.Errorf("server disconnected the session")
			case sioEvent:
				if !c.handleEvent(payload, cache) {
					return established, nil // stopped
				}
			}
		}
	}
}

func (c *Client) write(conn *websocket.Conn, packet string) error {
	_ = conn.SetWriteDeadline(time.Now().Add(writeTimeout))
	return conn.WriteMessage(websocket.TextMessage, []byte(packet))
}

// parseSocketIOPacket splits a Socket.IO packet into its type and JSON payload.
// Packets for a non-default namespace are ignored (ok=false).
func parseSocketIOPacket(data []byte) (pktType byte, payload []byte, ok bool) {
	if len(data) == 0 {
		return 0, nil, false
	}
	pktType = data[0]
	rest := data[1:]
	if len(rest) > 0 && rest[0] == '/' {
		// "<type>/namespace,<payload>" - we only use the default namespace.
		return 0, nil, false
	}
	// Skip an optional ack id.
	i := 0
	for i < len(rest) && rest[i] >= '0' && rest[i] <= '9' {
		i++
	}
	return pktType, rest[i:], true
}

// aircraftCache holds the last known full record per aircraft so the server's
// partial delta updates ("hex + only changed fields") can be merged into the
// complete records the TUI expects.
type aircraftCache map[string]map[string]json.RawMessage

func hexOf(fields map[string]json.RawMessage) string {
	var hex string
	if raw, ok := fields["hex"]; ok {
		_ = json.Unmarshal(raw, &hex)
	}
	return hex
}

// replace stores a full record and returns its JSON encoding.
func (ac aircraftCache) replace(raw json.RawMessage) (json.RawMessage, bool) {
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil {
		return nil, false
	}
	hex := hexOf(fields)
	if hex == "" {
		return nil, false
	}
	ac[hex] = fields
	return raw, true
}

// merge applies a partial record on top of the cached one and returns the
// merged full record.
func (ac aircraftCache) merge(raw json.RawMessage) (json.RawMessage, bool) {
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil {
		return nil, false
	}
	hex := hexOf(fields)
	if hex == "" {
		return nil, false
	}
	current, ok := ac[hex]
	if !ok {
		current = make(map[string]json.RawMessage, len(fields))
		ac[hex] = current
	}
	for k, v := range fields {
		current[k] = v
	}
	merged, err := json.Marshal(current)
	if err != nil {
		return nil, false
	}
	return merged, true
}

func (ac aircraftCache) reset(list []json.RawMessage) {
	for k := range ac {
		delete(ac, k)
	}
	for _, raw := range list {
		ac.replace(raw)
	}
}

// aircraftEvent is the union of the server's aircraft event payloads.
type aircraftEvent struct {
	Type     string            `json:"type"` // aircraft:update only: "full" | "delta"
	Aircraft json.RawMessage   `json:"aircraft"`
	Added    []json.RawMessage `json:"added"`
	Updated  []json.RawMessage `json:"updated"`
	Removed  []string          `json:"removed"`
	ICAOs    []string          `json:"icaos"`
}

// aircraftList decodes the "aircraft" field, which is a list on the real
// server (a hex-keyed object is tolerated too).
func aircraftList(raw json.RawMessage) []json.RawMessage {
	if len(raw) == 0 {
		return nil
	}
	var list []json.RawMessage
	if err := json.Unmarshal(raw, &list); err == nil {
		return list
	}
	var byHex map[string]json.RawMessage
	if err := json.Unmarshal(raw, &byHex); err == nil {
		list = make([]json.RawMessage, 0, len(byHex))
		for _, v := range byHex {
			list = append(list, v)
		}
		return list
	}
	return nil
}

// handleEvent translates one Socket.IO event into TUI messages. It returns
// false if the client was stopped while delivering.
//
//nolint:gocyclo // flat event dispatch
func (c *Client) handleEvent(payload []byte, cache aircraftCache) bool {
	var args []json.RawMessage
	if err := json.Unmarshal(payload, &args); err != nil || len(args) == 0 {
		return true
	}
	var name string
	if err := json.Unmarshal(args[0], &name); err != nil {
		return true
	}
	var data json.RawMessage
	if len(args) > 1 {
		data = args[1]
	}

	switch name {
	case "subscribed":
		var sub struct {
			Topics []string `json:"topics"`
		}
		_ = json.Unmarshal(data, &sub)
		acars := StateDisconnected
		for _, t := range sub.Topics {
			if t == topicACARS {
				acars = StateConnected
			}
		}
		c.setACARSState(acars)

	case string(AircraftSnapshot):
		var ev aircraftEvent
		if err := json.Unmarshal(data, &ev); err != nil {
			return true
		}
		return c.deliverSnapshot(aircraftList(ev.Aircraft), cache)

	case string(AircraftUpdate):
		var ev aircraftEvent
		if err := json.Unmarshal(data, &ev); err != nil {
			return true
		}
		if ev.Type == "full" {
			return c.deliverSnapshot(aircraftList(ev.Aircraft), cache)
		}
		// Removals first, mirroring the server's ordering, so an update
		// can't resurrect an aircraft removed in the same delta.
		for _, hex := range ev.Removed {
			if !c.deliverRemove(hex, cache) {
				return false
			}
		}
		for _, raw := range ev.Added {
			if full, ok := cache.replace(raw); ok {
				if !c.deliver(c.aircraftMsgCh, AircraftUpdate, full) {
					return false
				}
			}
		}
		// "updated" (delta) and an untyped "aircraft" list carry partial
		// records: merge them over what we already know.
		for _, raw := range append(ev.Updated, aircraftList(ev.Aircraft)...) {
			if full, ok := cache.merge(raw); ok {
				if !c.deliver(c.aircraftMsgCh, AircraftUpdate, full) {
					return false
				}
			}
		}

	case string(AircraftNew):
		var ev aircraftEvent
		if err := json.Unmarshal(data, &ev); err != nil {
			return true
		}
		for _, raw := range aircraftList(ev.Aircraft) {
			if full, ok := cache.merge(raw); ok {
				if !c.deliver(c.aircraftMsgCh, AircraftNew, full) {
					return false
				}
			}
		}

	case string(AircraftRemove):
		var ev aircraftEvent
		if err := json.Unmarshal(data, &ev); err != nil {
			return true
		}
		for _, hex := range append(ev.ICAOs, ev.Removed...) {
			if !c.deliverRemove(hex, cache) {
				return false
			}
		}

	case string(ACARSMessage):
		if len(data) > 0 {
			return c.deliver(c.acarsMsgCh, ACARSMessage, data)
		}

	case string(ACARSSnapshot):
		var snap struct {
			Messages []json.RawMessage `json:"messages"`
		}
		if err := json.Unmarshal(data, &snap); err != nil {
			return true
		}
		// The server sends newest first; the TUI appends, so deliver
		// oldest first.
		for i, j := 0, len(snap.Messages)-1; i < j; i, j = i+1, j-1 {
			snap.Messages[i], snap.Messages[j] = snap.Messages[j], snap.Messages[i]
		}
		list, err := json.Marshal(snap.Messages)
		if err != nil {
			return true
		}
		return c.deliver(c.acarsMsgCh, ACARSSnapshot, list)
	}
	return true
}

func (c *Client) deliverSnapshot(list []json.RawMessage, cache aircraftCache) bool {
	cache.reset(list)
	if list == nil {
		list = []json.RawMessage{}
	}
	body, err := json.Marshal(map[string]interface{}{"aircraft": list})
	if err != nil {
		return true
	}
	return c.deliver(c.aircraftMsgCh, AircraftSnapshot, body)
}

func (c *Client) deliverRemove(hex string, cache aircraftCache) bool {
	if hex == "" {
		return true
	}
	delete(cache, hex)
	body, err := json.Marshal(map[string]string{"hex": hex})
	if err != nil {
		return true
	}
	return c.deliver(c.aircraftMsgCh, AircraftRemove, body)
}

// deliver blocks (backpressure) rather than dropping: silently discarding a
// snapshot/remove message leaves ghost targets in the map. It still bails out
// promptly on shutdown (returning false).
func (c *Client) deliver(ch chan<- Message, msgType MessageType, data json.RawMessage) bool {
	select {
	case ch <- Message{Type: string(msgType), Data: data}:
		return true
	case <-c.stopCh:
		return false
	}
}

// ParseAircraftSnapshot parses aircraft snapshot data. It accepts
// {"aircraft": [...]} (the server format), {"aircraft": {hex: {...}}} and a
// bare array. Individual malformed aircraft are skipped rather than failing
// the whole snapshot.
func ParseAircraftSnapshot(data json.RawMessage) ([]Aircraft, error) {
	var wrapper struct {
		Aircraft json.RawMessage `json:"aircraft"`
	}
	var items []json.RawMessage
	if err := json.Unmarshal(data, &wrapper); err == nil && len(wrapper.Aircraft) > 0 && string(wrapper.Aircraft) != "null" {
		items = aircraftList(wrapper.Aircraft)
		if items == nil {
			return nil, fmt.Errorf("unable to parse aircraft snapshot")
		}
	} else if err := json.Unmarshal(data, &items); err != nil {
		return nil, fmt.Errorf("unable to parse aircraft snapshot")
	}

	aircraft := make([]Aircraft, 0, len(items))
	for _, raw := range items {
		var ac Aircraft
		if err := json.Unmarshal(raw, &ac); err != nil {
			continue
		}
		aircraft = append(aircraft, ac)
	}
	return aircraft, nil
}

// ParseAircraft parses single aircraft data
func ParseAircraft(data json.RawMessage) (*Aircraft, error) {
	var ac Aircraft
	if err := json.Unmarshal(data, &ac); err != nil {
		return nil, err
	}
	return &ac, nil
}

// ParseACARSData parses ACARS message data
func ParseACARSData(data json.RawMessage) ([]ACARSData, error) {
	// Try parsing as array
	var list []ACARSData
	if err := json.Unmarshal(data, &list); err == nil {
		return list, nil
	}

	// Try parsing as single message
	var single ACARSData
	if err := json.Unmarshal(data, &single); err == nil {
		return []ACARSData{single}, nil
	}

	return nil, fmt.Errorf("unable to parse ACARS data")
}
