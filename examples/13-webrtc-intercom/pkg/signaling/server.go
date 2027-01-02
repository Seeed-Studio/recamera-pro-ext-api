package signaling

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"log"
	"net/http"
	"path/filepath"
	"strings"

	"github.com/pion/webrtc/v4"

	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/rtc"
)

const maxOfferBodyBytes = 256 * 1024

// PeerHandler defines the WebRTC session lifecycle operations exposed over HTTP.
type PeerHandler interface {
	HandleOffer(ctx context.Context, offer webrtc.SessionDescription) (rtc.OfferResult, error)
	RemovePeer(peerID string) bool
	ActivePeers() int
}

// HealthProvider supplies runtime status for GET /healthz.
type HealthProvider struct {
	RTSPConnected       func() bool
	AIHubConnected      func() bool
	SpeakerOwner        func() string
	PlaybackUnavailable func() bool
}

// Server serves minimal HTTP/JSON WebRTC SDP offer/answer signaling.
type Server struct {
	authToken string
	webDir    string
	peers     PeerHandler
	health    HealthProvider
	mux       *http.ServeMux
}

// NewServer constructs the signaling HTTP handler.
func NewServer(authToken, webDir string, peers PeerHandler, health HealthProvider) *Server {
	s := &Server{
		authToken: authToken,
		webDir:    webDir,
		peers:     peers,
		health:    health,
		mux:       http.NewServeMux(),
	}
	s.mux.HandleFunc("GET /healthz", s.handleHealth)
	s.mux.HandleFunc("POST /api/webrtc/offer", s.requireAuth(s.handleOffer))
	s.mux.HandleFunc("POST /api/webrtc/hangup", s.requireAuth(s.handleHangup))
	if webDir != "" {
		s.mux.HandleFunc("GET /", s.handleIndex)
	}
	return s
}

func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	s.mux.ServeHTTP(w, r)
}

func (s *Server) requireAuth(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if s.authToken != "" {
			if !s.validBearer(r.Header.Get("Authorization")) {
				w.Header().Set("WWW-Authenticate", `Bearer realm="recamera-webrtc-intercom"`)
				_ = writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "unauthorized"})
				return
			}
		}
		next(w, r)
	}
}

func (s *Server) validBearer(header string) bool {
	const prefix = "Bearer "
	if !strings.HasPrefix(header, prefix) {
		return false
	}
	token := strings.TrimSpace(header[len(prefix):])
	if len(token) != len(s.authToken) {
		return false
	}
	return subtle.ConstantTimeCompare([]byte(token), []byte(s.authToken)) == 1
}

type offerRequest struct {
	Type string `json:"type"`
	SDP  string `json:"sdp"`
}

func (s *Server) handleOffer(w http.ResponseWriter, r *http.Request) {
	if ct := r.Header.Get("Content-Type"); ct != "" && !strings.HasPrefix(strings.ToLower(ct), "application/json") {
		_ = writeJSON(w, http.StatusUnsupportedMediaType, map[string]string{"error": "Content-Type must be application/json"})
		return
	}

	r.Body = http.MaxBytesReader(w, r.Body, maxOfferBodyBytes)
	dec := json.NewDecoder(r.Body)
	dec.DisallowUnknownFields()

	var req offerRequest
	if err := dec.Decode(&req); err != nil {
		_ = writeJSON(w, http.StatusBadRequest, map[string]string{"error": "invalid JSON offer payload"})
		return
	}
	if !strings.EqualFold(req.Type, "offer") || strings.TrimSpace(req.SDP) == "" {
		_ = writeJSON(w, http.StatusBadRequest, map[string]string{"error": "type must be 'offer' and sdp must be non-empty"})
		return
	}

	res, err := s.peers.HandleOffer(r.Context(), webrtc.SessionDescription{
		Type: webrtc.SDPTypeOffer,
		SDP:  req.SDP,
	})
	if err != nil {
		status := http.StatusBadRequest
		if errors.Is(err, rtc.ErrTooManyPeers) {
			status = http.StatusTooManyRequests
		} else if errors.Is(err, rtc.ErrManagerClosed) {
			status = http.StatusServiceUnavailable
		}
		_ = writeJSON(w, status, map[string]string{"error": err.Error()})
		return
	}

	if r.Context().Err() != nil {
		s.peers.RemovePeer(res.PeerID)
		return
	}
	if err := writeJSON(w, http.StatusOK, res); err != nil {
		log.Printf("[signaling] failed delivering answer for %s (%v); removing peer", res.PeerID, err)
		s.peers.RemovePeer(res.PeerID)
	}
}

type hangupRequest struct {
	PeerID string `json:"peer_id"`
}

func (s *Server) handleHangup(w http.ResponseWriter, r *http.Request) {
	r.Body = http.MaxBytesReader(w, r.Body, 4096)
	dec := json.NewDecoder(r.Body)
	dec.DisallowUnknownFields()

	var req hangupRequest
	if err := dec.Decode(&req); err != nil || strings.TrimSpace(req.PeerID) == "" {
		_ = writeJSON(w, http.StatusBadRequest, map[string]string{"error": "peer_id is required"})
		return
	}
	removed := s.peers.RemovePeer(req.PeerID)
	_ = writeJSON(w, http.StatusOK, map[string]any{"removed": removed})
}

func (s *Server) handleHealth(w http.ResponseWriter, _ *http.Request) {
	resp := map[string]any{
		"status":               "ok",
		"active_peers":         s.peers.ActivePeers(),
		"rtsp_connected":       s.health.RTSPConnected != nil && s.health.RTSPConnected(),
		"ai_connected":         s.health.AIHubConnected != nil && s.health.AIHubConnected(),
		"speaker_busy":         s.health.SpeakerOwner != nil && s.health.SpeakerOwner() != "",
		"playback_unavailable": s.health.PlaybackUnavailable != nil && s.health.PlaybackUnavailable(),
	}
	_ = writeJSON(w, http.StatusOK, resp)
}

func (s *Server) handleIndex(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path != "/" && r.URL.Path != "/index.html" {
		http.NotFound(w, r)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	http.ServeFile(w, r, filepath.Join(s.webDir, "index.html"))
}

func writeJSON(w http.ResponseWriter, code int, v any) error {
	payload, err := json.Marshal(v)
	if err != nil {
		return err
	}
	payload = append(payload, '\n')
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(code)
	_, err = w.Write(payload)
	return err
}
