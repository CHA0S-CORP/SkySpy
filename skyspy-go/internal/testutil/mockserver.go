// Package testutil provides testing utilities for SkySpy Go CLI E2E tests
//
//nolint:errcheck // Test utilities: best-effort writes to test connections
package testutil

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/gorilla/websocket"
)

// AuthMode represents the authentication mode for the mock server
type AuthMode string

const (
	AuthModePublic AuthMode = "public"
	AuthModeOIDC   AuthMode = "oidc"
	AuthModeAPIKey AuthMode = "apikey"
)

// SocketIOPath is the Engine.IO endpoint, as on the real server.
const SocketIOPath = "/socket.io/"

// Endpoint names accepted by SendRawMessage. The server has a single
// Socket.IO endpoint; these select the audience (everyone connected to the
// default namespace vs. clients subscribed to the "acars" topic).
const (
	EndpointAircraft = "aircraft"
	EndpointACARS    = "acars"
)

// sioClient is one connected Socket.IO session. gorilla/websocket allows a
// single concurrent writer, so every write goes through send().
type sioClient struct {
	conn      *websocket.Conn
	writeMu   sync.Mutex
	sid       string
	connected bool            // Socket.IO CONNECT accepted on "/"
	topics    map[string]bool // joined topics
	token     string          // credential presented in the connect auth payload
}

func (c *sioClient) send(frame string) error {
	c.writeMu.Lock()
	defer c.writeMu.Unlock()
	_ = c.conn.SetWriteDeadline(time.Now().Add(5 * time.Second))
	return c.conn.WriteMessage(websocket.TextMessage, []byte(frame))
}

// MockServer implements a fake SkySpy server for E2E testing. Its real-time
// endpoint speaks the same protocol as the Django server: Socket.IO v4 over
// the Engine.IO v4 WebSocket transport at /socket.io/, default namespace.
type MockServer struct {
	port     int
	server   *http.Server
	upgrader websocket.Upgrader

	// Configuration
	authMode         AuthMode
	authEnabled      bool
	localAuth        bool
	oidcProviderName string
	validAPIKeys     map[string]bool
	validTokens      map[string]*MockUser
	validRefresh     map[string]bool
	users            map[string]string // username -> password
	pingInterval     time.Duration
	pingTimeout      time.Duration

	// Socket.IO sessions
	clients map[*sioClient]bool
	nextSID int

	// Tracking
	receivedMessages []ReceivedMessage
	pongs            int

	mu      sync.RWMutex
	running bool
	stopCh  chan struct{}
}

// MockUser represents a mock authenticated user
type MockUser struct {
	ID          int      `json:"id"`
	Username    string   `json:"username"`
	Email       string   `json:"email"`
	DisplayName string   `json:"display_name"`
	Roles       []string `json:"roles"`
}

// ReceivedMessage tracks frames received from Socket.IO clients
type ReceivedMessage struct {
	Endpoint  string
	Message   []byte
	Timestamp time.Time
}

// Aircraft represents aircraft data for the mock server
type Aircraft struct {
	Hex      string   `json:"hex"`
	Flight   string   `json:"flight,omitempty"`
	Lat      *float64 `json:"lat,omitempty"`
	Lon      *float64 `json:"lon,omitempty"`
	AltBaro  *int     `json:"alt_baro,omitempty"`
	Alt      *int     `json:"alt,omitempty"`
	GS       *float64 `json:"gs,omitempty"`
	Track    *float64 `json:"track,omitempty"`
	BaroRate *float64 `json:"baro_rate,omitempty"`
	VR       *float64 `json:"vr,omitempty"`
	Squawk   string   `json:"squawk,omitempty"`
	RSSI     *float64 `json:"rssi,omitempty"`
	Type     string   `json:"t,omitempty"`
	Military bool     `json:"military,omitempty"`
	Distance *float64 `json:"distance_nm,omitempty"`
	Bearing  *float64 `json:"bearing,omitempty"`
}

// ACARSMessage represents an ACARS message for the mock server
type ACARSMessage struct {
	Callsign  string `json:"callsign"`
	Flight    string `json:"flight,omitempty"`
	Label     string `json:"label"`
	Text      string `json:"text"`
	Timestamp string `json:"timestamp,omitempty"`
}

// NewMockServer creates a new mock server instance
func NewMockServer() *MockServer {
	return &MockServer{
		authMode:         AuthModePublic,
		authEnabled:      false,
		oidcProviderName: "MockOIDC",
		validAPIKeys:     make(map[string]bool),
		validTokens:      make(map[string]*MockUser),
		validRefresh:     make(map[string]bool),
		users:            make(map[string]string),
		pingInterval:     25 * time.Second,
		pingTimeout:      20 * time.Second,
		clients:          make(map[*sioClient]bool),
		receivedMessages: make([]ReceivedMessage, 0),
		upgrader: websocket.Upgrader{
			ReadBufferSize:  1024,
			WriteBufferSize: 1024,
			CheckOrigin: func(r *http.Request) bool {
				return true
			},
		},
		stopCh: make(chan struct{}),
	}
}

// MakeJWT builds an unsigned JWT-shaped token whose payload carries the given
// expiry, so clients that derive expiry from the "exp" claim can be tested.
func MakeJWT(tokenType string, exp time.Time) string {
	enc := base64.RawURLEncoding
	header := enc.EncodeToString([]byte(`{"alg":"HS256","typ":"JWT"}`))
	payload, _ := json.Marshal(map[string]interface{}{
		"token_type": tokenType,
		"exp":        exp.Unix(),
		"jti":        fmt.Sprintf("%d", time.Now().UnixNano()),
	})
	return header + "." + enc.EncodeToString(payload) + "." + enc.EncodeToString([]byte("mock-signature"))
}

// SetAuthMode configures the authentication mode
func (s *MockServer) SetAuthMode(mode AuthMode) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.authMode = mode
	s.authEnabled = mode != AuthModePublic
}

// SetLocalAuthEnabled toggles username/password login (POST /api/v1/auth/login)
func (s *MockServer) SetLocalAuthEnabled(enabled bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.localAuth = enabled
}

// AddUser registers a username/password pair for local login
func (s *MockServer) AddUser(username, password string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.users[username] = password
}

// SetOIDCProviderName sets the OIDC provider name
func (s *MockServer) SetOIDCProviderName(name string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.oidcProviderName = name
}

// SetHeartbeat overrides the Engine.IO ping interval/timeout advertised in
// the open packet (and used for the server's ping loop). Call before clients
// connect.
func (s *MockServer) SetHeartbeat(interval, timeout time.Duration) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.pingInterval = interval
	s.pingTimeout = timeout
}

// AddValidAPIKey adds a valid API key for testing
func (s *MockServer) AddValidAPIKey(key string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.validAPIKeys[key] = true
}

// AddValidToken adds a valid token with associated user
func (s *MockServer) AddValidToken(token string, user *MockUser) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.validTokens[token] = user
}

// AddValidRefreshToken registers a refresh token accepted by /auth/refresh
func (s *MockServer) AddValidRefreshToken(token string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.validRefresh[token] = true
}

// Handler returns the server's HTTP handler (for use with httptest.Server).
func (s *MockServer) Handler() http.Handler {
	mux := http.NewServeMux()

	// HTTP endpoints
	mux.HandleFunc("/api/v1/auth/config", s.handleAuthConfig)
	mux.HandleFunc("/api/v1/auth/login", s.handleLogin)
	mux.HandleFunc("/api/v1/auth/oidc/authorize", s.handleOIDCAuthorize)
	mux.HandleFunc("/api/v1/auth/oidc/callback", s.handleOIDCCallback)
	mux.HandleFunc("/api/v1/auth/refresh", s.handleRefresh)
	mux.HandleFunc("/api/v1/user/profile", s.handleUserProfile)
	mux.HandleFunc("/api/v1/auth/profile", s.handleUserProfile)

	// Real-time endpoint (Socket.IO v4 / Engine.IO v4)
	mux.HandleFunc(SocketIOPath, s.handleSocketIO)

	return mux
}

// Start starts the mock server on the specified port (0 picks a free port)
func (s *MockServer) Start(port int) error {
	s.mu.Lock()
	if s.running {
		s.mu.Unlock()
		return fmt.Errorf("server already running")
	}
	s.mu.Unlock()

	listener, err := net.Listen("tcp", fmt.Sprintf(":%d", port))
	if err != nil {
		return fmt.Errorf("failed to start server: %w", err)
	}

	s.mu.Lock()
	s.port = listener.Addr().(*net.TCPAddr).Port
	s.running = true
	s.stopCh = make(chan struct{})
	s.server = &http.Server{Handler: s.Handler()}
	server := s.server
	s.mu.Unlock()

	go func() {
		_ = server.Serve(listener)
	}()
	return nil
}

// Stop stops the mock server
func (s *MockServer) Stop() error {
	s.mu.Lock()
	if !s.running {
		s.mu.Unlock()
		return nil
	}
	s.running = false

	// Close the stop channel to signal shutdown
	select {
	case <-s.stopCh:
		// Already closed
	default:
		close(s.stopCh)
	}
	server := s.server
	s.mu.Unlock()

	s.DisconnectClients()

	if server != nil {
		return server.Close()
	}
	return nil
}

// DisconnectClients drops every Socket.IO session (simulates a server
// restart / network drop) without stopping the HTTP server.
func (s *MockServer) DisconnectClients() {
	s.mu.Lock()
	clients := make([]*sioClient, 0, len(s.clients))
	for c := range s.clients {
		clients = append(clients, c)
	}
	s.clients = make(map[*sioClient]bool)
	s.mu.Unlock()
	for _, c := range clients {
		c.conn.Close()
	}
}

// Port returns the port the server is running on
func (s *MockServer) Port() int {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.port
}

// BaseURL returns the base URL of the mock server
func (s *MockServer) BaseURL() string {
	return fmt.Sprintf("http://localhost:%d", s.Port())
}

func (s *MockServer) countClients(topic string) int {
	s.mu.RLock()
	defer s.mu.RUnlock()
	n := 0
	for c := range s.clients {
		if c.connected && (topic == "" || c.topics[topic]) {
			n++
		}
	}
	return n
}

// ConnectedClients returns the number of connected Socket.IO sessions
func (s *MockServer) ConnectedClients() int {
	return s.countClients("")
}

// AircraftClientCount returns the number of sessions in the aircraft topic
// (auto-joined on connect, as on the real server)
func (s *MockServer) AircraftClientCount() int {
	return s.countClients(EndpointAircraft)
}

// ACARSClientCount returns the number of sessions subscribed to "acars"
func (s *MockServer) ACARSClientCount() int {
	return s.countClients(EndpointACARS)
}

// PongCount returns how many Engine.IO pongs clients have sent
func (s *MockServer) PongCount() int {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.pongs
}

// ClientTokens returns the credential each connected session presented in
// its Socket.IO connect auth payload ("" for anonymous).
func (s *MockServer) ClientTokens() []string {
	s.mu.RLock()
	defer s.mu.RUnlock()
	tokens := make([]string, 0, len(s.clients))
	for c := range s.clients {
		if c.connected {
			tokens = append(tokens, c.token)
		}
	}
	return tokens
}

// ReceivedMessages returns all frames received from clients
func (s *MockServer) ReceivedMessages() []ReceivedMessage {
	s.mu.RLock()
	defer s.mu.RUnlock()
	messages := make([]ReceivedMessage, len(s.receivedMessages))
	copy(messages, s.receivedMessages)
	return messages
}

// ClearReceivedMessages clears all tracked received messages
func (s *MockServer) ClearReceivedMessages() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.receivedMessages = make([]ReceivedMessage, 0)
}

// handleAuthConfig handles GET /api/v1/auth/config
func (s *MockServer) handleAuthConfig(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
		return
	}

	s.mu.RLock()
	config := map[string]interface{}{
		"auth_mode":          string(s.authMode),
		"auth_enabled":       s.authEnabled,
		"oidc_enabled":       s.authMode == AuthModeOIDC,
		"oidc_provider_name": s.oidcProviderName,
		"local_auth_enabled": s.localAuth,
		"api_key_enabled":    s.authMode == AuthModeAPIKey,
		"features": map[string]interface{}{
			"aircraft": map[string]interface{}{
				"read_access":  "public",
				"write_access": "authenticated",
				"is_enabled":   true,
			},
			"acars": map[string]interface{}{
				"read_access":  "authenticated",
				"write_access": "authenticated",
				"is_enabled":   true,
			},
		},
	}
	s.mu.RUnlock()

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(config)
}

func writeJSON(w http.ResponseWriter, status int, v interface{}) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	json.NewEncoder(w).Encode(v)
}

// issueTokens mints an access/refresh pair in the server's response shape
// ({"access": ..., "refresh": ...}, as simplejwt returns).
func (s *MockServer) issueTokens(user *MockUser) map[string]interface{} {
	access := MakeJWT("access", time.Now().Add(time.Hour))
	refresh := MakeJWT("refresh", time.Now().Add(48*time.Hour))
	s.AddValidToken(access, user)
	s.AddValidRefreshToken(refresh)
	return map[string]interface{}{"access": access, "refresh": refresh}
}

func defaultMockUser() *MockUser {
	return &MockUser{
		ID:          1,
		Username:    "testuser",
		Email:       "testuser@example.com",
		DisplayName: "Test User",
		Roles:       []string{"user"},
	}
}

// handleLogin handles POST /api/v1/auth/login (username/password)
func (s *MockServer) handleLogin(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
		return
	}
	s.mu.RLock()
	localAuth := s.localAuth
	s.mu.RUnlock()
	if !localAuth {
		writeJSON(w, http.StatusForbidden, map[string]string{"error": "Local authentication is disabled"})
		return
	}

	var body struct {
		Username string `json:"username"`
		Password string `json:"password"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.Username == "" || body.Password == "" {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "username and password required"})
		return
	}

	s.mu.RLock()
	want, ok := s.users[body.Username]
	s.mu.RUnlock()
	if !ok || want != body.Password {
		writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "Invalid credentials"})
		return
	}

	user := defaultMockUser()
	user.Username = body.Username
	resp := s.issueTokens(user)
	resp["user"] = user
	writeJSON(w, http.StatusOK, resp)
}

// handleOIDCAuthorize handles GET /api/v1/auth/oidc/authorize. Like the real
// server it returns only the provider URL: redirect_uri is ignored (the
// server's own callback is always used) and the state lives in the browser
// session, so it is not exposed to the caller.
func (s *MockServer) handleOIDCAuthorize(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
		return
	}
	writeJSON(w, http.StatusOK, map[string]string{
		"authorization_url": fmt.Sprintf("%s/mock-oidc/authorize?state=server-session-state", s.BaseURL()),
	})
}

// handleOIDCCallback handles GET /api/v1/auth/oidc/callback
func (s *MockServer) handleOIDCCallback(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
		return
	}
	if r.URL.Query().Get("code") == "" {
		http.Error(w, "Missing authorization code", http.StatusBadRequest)
		return
	}
	user := defaultMockUser()
	resp := s.issueTokens(user)
	resp["user"] = user
	writeJSON(w, http.StatusOK, resp)
}

// handleRefresh handles POST /api/v1/auth/refresh. Contract (simplejwt):
// body {"refresh": "<token>"} -> {"access": "...", "refresh": "..."}.
func (s *MockServer) handleRefresh(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
		return
	}

	var body struct {
		Refresh string `json:"refresh"`
	}
	_ = json.NewDecoder(r.Body).Decode(&body)
	if body.Refresh == "" {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "Refresh token required"})
		return
	}

	s.mu.RLock()
	valid := s.validRefresh[body.Refresh]
	s.mu.RUnlock()
	if !valid {
		writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "Invalid or expired refresh token"})
		return
	}

	writeJSON(w, http.StatusOK, s.issueTokens(defaultMockUser()))
}

// handleUserProfile handles GET /api/v1/user/profile and /api/v1/auth/profile
func (s *MockServer) handleUserProfile(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
		return
	}

	user, err := s.authenticateRequest(r)
	if err != nil {
		http.Error(w, "Unauthorized", http.StatusUnauthorized)
		return
	}

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(user)
}

// authenticateRequest validates the request's authentication
func (s *MockServer) authenticateRequest(r *http.Request) (*MockUser, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()

	if !s.authEnabled {
		return &MockUser{
			ID:          0,
			Username:    "anonymous",
			Email:       "",
			DisplayName: "Anonymous User",
			Roles:       []string{"anonymous"},
		}, nil
	}

	authHeader := r.Header.Get("Authorization")
	if authHeader == "" {
		return nil, fmt.Errorf("missing authorization header")
	}

	// Check for Bearer token
	if len(authHeader) > 7 && authHeader[:7] == "Bearer " {
		token := authHeader[7:]
		if user, ok := s.validTokens[token]; ok {
			return user, nil
		}
	}

	// Check for API key
	if len(authHeader) > 7 && authHeader[:7] == "ApiKey " {
		key := authHeader[7:]
		if s.validAPIKeys[key] {
			return &MockUser{
				ID:          99,
				Username:    "api_user",
				Email:       "api@example.com",
				DisplayName: "API User",
				Roles:       []string{"api"},
			}, nil
		}
	}

	return nil, fmt.Errorf("invalid credentials")
}

// authenticateToken validates the credential from a Socket.IO connect auth
// payload ({"token": "<JWT or sk_ API key>"}).
func (s *MockServer) authenticateToken(token string) bool {
	s.mu.RLock()
	defer s.mu.RUnlock()
	if !s.authEnabled {
		return true
	}
	if token == "" {
		return false
	}
	if strings.HasPrefix(token, "sk_") {
		return s.validAPIKeys[token]
	}
	_, ok := s.validTokens[token]
	return ok
}

func nowISO() string {
	return time.Now().UTC().Format("2006-01-02T15:04:05.000000Z")
}

func encodeEvent(event string, data interface{}) (string, error) {
	body, err := json.Marshal([]interface{}{event, data})
	if err != nil {
		return "", fmt.Errorf("failed to marshal event: %w", err)
	}
	return "42" + string(body), nil
}

// handleSocketIO serves the Engine.IO v4 WebSocket transport.
func (s *MockServer) handleSocketIO(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	if q.Get("EIO") != "4" || q.Get("transport") != "websocket" {
		http.Error(w, `{"code":0,"message":"Transport unknown"}`, http.StatusBadRequest)
		return
	}

	conn, err := s.upgrader.Upgrade(w, r, nil)
	if err != nil {
		return
	}

	s.mu.Lock()
	s.nextSID++
	client := &sioClient{conn: conn, sid: fmt.Sprintf("mock-sid-%d", s.nextSID), topics: make(map[string]bool)}
	s.clients[client] = true
	pingInterval, pingTimeout := s.pingInterval, s.pingTimeout
	stopCh := s.stopCh
	s.mu.Unlock()

	done := make(chan struct{})
	defer func() {
		close(done)
		s.mu.Lock()
		delete(s.clients, client)
		s.mu.Unlock()
		conn.Close()
	}()

	// Engine.IO open packet
	open, _ := json.Marshal(map[string]interface{}{
		"sid":          client.sid,
		"upgrades":     []string{},
		"pingInterval": pingInterval.Milliseconds(),
		"pingTimeout":  pingTimeout.Milliseconds(),
		"maxPayload":   1000000,
	})
	if err := client.send("0" + string(open)); err != nil {
		return
	}

	// Server-driven heartbeat (Engine.IO v4: the server pings).
	go func() {
		ticker := time.NewTicker(pingInterval)
		defer ticker.Stop()
		for {
			select {
			case <-done:
				return
			case <-stopCh:
				return
			case <-ticker.C:
				if client.send("2") != nil {
					return
				}
			}
		}
	}()

	for {
		_, message, err := conn.ReadMessage()
		if err != nil {
			return
		}

		s.mu.Lock()
		s.receivedMessages = append(s.receivedMessages, ReceivedMessage{
			Endpoint:  SocketIOPath,
			Message:   message,
			Timestamp: time.Now(),
		})
		s.mu.Unlock()

		frame := string(message)
		switch {
		case frame == "3" || strings.HasPrefix(frame, "3"):
			s.mu.Lock()
			s.pongs++
			s.mu.Unlock()
		case strings.HasPrefix(frame, "40"):
			if !s.handleSIOConnect(client, frame[2:]) {
				return
			}
		case strings.HasPrefix(frame, "41"):
			return
		case strings.HasPrefix(frame, "42"):
			s.handleSIOEvent(client, frame[2:])
		}
	}
}

// handleSIOConnect processes the Socket.IO CONNECT packet for the default
// namespace. Returns false when the connection was rejected.
func (s *MockServer) handleSIOConnect(client *sioClient, payload string) bool {
	var auth struct {
		Token string `json:"token"`
	}
	if payload != "" {
		_ = json.Unmarshal([]byte(payload), &auth)
	}
	if !s.authenticateToken(auth.Token) {
		client.send(`44{"message":"Connection rejected by server"}`)
		return false
	}

	s.mu.Lock()
	client.connected = true
	client.token = auth.Token
	client.topics[EndpointAircraft] = true // auto-joined, like the real server
	s.mu.Unlock()

	ack, _ := json.Marshal(map[string]string{"sid": client.sid})
	if client.send("40"+string(ack)) != nil {
		return false
	}

	// Initial aircraft snapshot is pushed on connect.
	frame, _ := encodeEvent("aircraft:snapshot", map[string]interface{}{
		"aircraft": []Aircraft{}, "count": 0, "timestamp": nowISO(),
	})
	return client.send(frame) == nil
}

// handleSIOEvent processes client events (subscribe / unsubscribe / ping).
func (s *MockServer) handleSIOEvent(client *sioClient, payload string) {
	var args []json.RawMessage
	if err := json.Unmarshal([]byte(payload), &args); err != nil || len(args) == 0 {
		return
	}
	var name string
	if err := json.Unmarshal(args[0], &name); err != nil {
		return
	}
	var data struct {
		Topics []string `json:"topics"`
	}
	if len(args) > 1 {
		_ = json.Unmarshal(args[1], &data)
	}

	switch name {
	case "subscribe":
		s.mu.Lock()
		for _, t := range data.Topics {
			client.topics[t] = true
		}
		joined := make([]string, 0, len(client.topics))
		for t := range client.topics {
			joined = append(joined, t)
		}
		s.mu.Unlock()
		if frame, err := encodeEvent("subscribed", map[string]interface{}{
			"topics": joined, "joined": data.Topics, "denied": []string{},
		}); err == nil {
			client.send(frame)
		}
		for _, t := range data.Topics {
			if t == EndpointACARS {
				if frame, err := encodeEvent("acars:snapshot", map[string]interface{}{
					"messages": []ACARSMessage{}, "count": 0, "timestamp": nowISO(),
				}); err == nil {
					client.send(frame)
				}
			}
		}
	case "unsubscribe":
		s.mu.Lock()
		for _, t := range data.Topics {
			delete(client.topics, t)
		}
		s.mu.Unlock()
	case "ping":
		if frame, err := encodeEvent("pong", map[string]string{"timestamp": nowISO()}); err == nil {
			client.send(frame)
		}
	}
}

// audience returns the connected sessions in a topic.
func (s *MockServer) audience(topic string) []*sioClient {
	s.mu.RLock()
	defer s.mu.RUnlock()
	clients := make([]*sioClient, 0, len(s.clients))
	for c := range s.clients {
		if c.connected && c.topics[topic] {
			clients = append(clients, c)
		}
	}
	return clients
}

func (s *MockServer) broadcastFrame(topic, frame string) error {
	var lastErr error
	for _, c := range s.audience(topic) {
		if err := c.send(frame); err != nil {
			lastErr = err
		}
	}
	return lastErr
}

// SendEvent emits a Socket.IO event to every session in the given topic
// ("aircraft" or "acars"), exactly as the server's room broadcast would.
func (s *MockServer) SendEvent(topic, event string, data interface{}) error {
	frame, err := encodeEvent(event, data)
	if err != nil {
		return err
	}
	return s.broadcastFrame(topic, frame)
}

// SendAircraftSnapshot emits aircraft:snapshot ({"aircraft": [...], "count", "timestamp"})
func (s *MockServer) SendAircraftSnapshot(aircraft []Aircraft) error {
	if aircraft == nil {
		aircraft = []Aircraft{}
	}
	return s.SendEvent(EndpointAircraft, "aircraft:snapshot", map[string]interface{}{
		"aircraft": aircraft, "count": len(aircraft), "timestamp": nowISO(),
	})
}

// SendAircraftUpdate emits an aircraft:update delta carrying one changed aircraft
func (s *MockServer) SendAircraftUpdate(aircraft Aircraft) error {
	return s.SendEvent(EndpointAircraft, "aircraft:update", map[string]interface{}{
		"type": "delta", "added": []Aircraft{}, "updated": []Aircraft{aircraft}, "removed": []string{},
		"timestamp": nowISO(), "stream": true,
	})
}

// SendAircraftNew emits aircraft:new ({"aircraft": [...], "count", "timestamp"})
func (s *MockServer) SendAircraftNew(aircraft Aircraft) error {
	return s.SendEvent(EndpointAircraft, "aircraft:new", map[string]interface{}{
		"aircraft": []Aircraft{aircraft}, "count": 1, "timestamp": nowISO(),
	})
}

// SendAircraftRemove emits aircraft:remove ({"icaos": [...], "count", "timestamp"})
func (s *MockServer) SendAircraftRemove(hex string) error {
	return s.SendEvent(EndpointAircraft, "aircraft:remove", map[string]interface{}{
		"icaos": []string{hex}, "count": 1, "timestamp": nowISO(),
	})
}

// SendACARSMessage emits acars:message (the message object itself)
func (s *MockServer) SendACARSMessage(acars ACARSMessage) error {
	if acars.Timestamp == "" {
		acars.Timestamp = time.Now().UTC().Format(time.RFC3339)
	}
	return s.SendEvent(EndpointACARS, "acars:message", acars)
}

// SendACARSSnapshot emits acars:snapshot ({"messages": [...], "count", "timestamp"})
func (s *MockServer) SendACARSSnapshot(messages []ACARSMessage) error {
	if messages == nil {
		messages = []ACARSMessage{}
	}
	return s.SendEvent(EndpointACARS, "acars:snapshot", map[string]interface{}{
		"messages": messages, "count": len(messages), "timestamp": nowISO(),
	})
}

// SendRawMessage sends a raw WebSocket text frame (it must already carry the
// Engine.IO/Socket.IO prefix, e.g. `42["event",{...}]`) - for edge-case tests.
// endpoint is EndpointAircraft or EndpointACARS.
func (s *MockServer) SendRawMessage(endpoint string, data []byte) error {
	return s.broadcastFrame(endpoint, string(data))
}

// Reset clears all state (useful between tests)
func (s *MockServer) Reset() {
	s.mu.Lock()
	defer s.mu.Unlock()

	s.receivedMessages = make([]ReceivedMessage, 0)
	s.validAPIKeys = make(map[string]bool)
	s.validTokens = make(map[string]*MockUser)
	s.validRefresh = make(map[string]bool)
	s.users = make(map[string]string)
	s.authMode = AuthModePublic
	s.authEnabled = false
	s.localAuth = false
	s.pongs = 0
}

// WaitForClients waits until the expected number of sessions are in the
// aircraft and acars topics.
func (s *MockServer) WaitForClients(aircraftClients, acarsClients int, timeout time.Duration) error {
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if s.AircraftClientCount() >= aircraftClients && s.ACARSClientCount() >= acarsClients {
			return nil
		}
		time.Sleep(10 * time.Millisecond)
	}
	return fmt.Errorf("timeout waiting for clients: got %d aircraft, %d acars; want %d, %d",
		s.AircraftClientCount(), s.ACARSClientCount(), aircraftClients, acarsClients)
}
