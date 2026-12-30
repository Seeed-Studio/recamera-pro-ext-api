package signaling

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/pion/webrtc/v4"

	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/rtc"
)

type stubPeers struct {
	lastOffer webrtc.SessionDescription
	removed   string
	active    int
	err       error
}

func (s *stubPeers) HandleOffer(_ context.Context, offer webrtc.SessionDescription) (rtc.OfferResult, error) {
	s.lastOffer = offer
	if s.err != nil {
		return rtc.OfferResult{}, s.err
	}
	s.active++
	return rtc.OfferResult{PeerID: "peer-abc", Type: "answer", SDP: "v=0\r\n"}, nil
}

func (s *stubPeers) RemovePeer(peerID string) bool {
	s.removed = peerID
	if s.active > 0 {
		s.active--
		return true
	}
	return false
}

func (s *stubPeers) ActivePeers() int { return s.active }

func TestSignalingBearerAuthAndValidation(t *testing.T) {
	peers := &stubPeers{}
	srv := NewServer("top-secret-token", "", peers, HealthProvider{
		RTSPConnected:  func() bool { return true },
		AIHubConnected: func() bool { return false },
		SpeakerOwner:   func() string { return "" },
	})

	// 1. Missing token -> 401
	req := httptest.NewRequest(http.MethodPost, "/api/webrtc/offer", strings.NewReader(`{"type":"offer","sdp":"v=0"}`))
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	srv.ServeHTTP(rec, req)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401 without token, got %d", rec.Code)
	}

	// 2. Wrong token -> 401
	req = httptest.NewRequest(http.MethodPost, "/api/webrtc/offer", strings.NewReader(`{"type":"offer","sdp":"v=0"}`))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer wrong-token")
	rec = httptest.NewRecorder()
	srv.ServeHTTP(rec, req)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401 with wrong token, got %d", rec.Code)
	}

	// 3. Invalid payload -> 400
	req = httptest.NewRequest(http.MethodPost, "/api/webrtc/offer", strings.NewReader(`{"type":"answer","sdp":"v=0"}`))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer top-secret-token")
	rec = httptest.NewRecorder()
	srv.ServeHTTP(rec, req)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for non-offer type, got %d", rec.Code)
	}

	// 4. Valid offer -> 200
	req = httptest.NewRequest(http.MethodPost, "/api/webrtc/offer", strings.NewReader(`{"type":"offer","sdp":"v=0\r\n"}`))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer top-secret-token")
	rec = httptest.NewRecorder()
	srv.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 for valid offer, got %d (%s)", rec.Code, rec.Body.String())
	}
	var out rtc.OfferResult
	if err := json.NewDecoder(rec.Body).Decode(&out); err != nil {
		t.Fatalf("decode answer: %v", err)
	}
	if out.PeerID != "peer-abc" || out.Type != "answer" {
		t.Fatalf("unexpected answer: %+v", out)
	}

	// 5. Hangup releases peer
	req = httptest.NewRequest(http.MethodPost, "/api/webrtc/hangup", bytes.NewBufferString(`{"peer_id":"peer-abc"}`))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer top-secret-token")
	rec = httptest.NewRecorder()
	srv.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK || peers.removed != "peer-abc" {
		t.Fatalf("expected hangup to remove peer-abc, code=%d removed=%q", rec.Code, peers.removed)
	}

	// 6. Health endpoint reports status without leaking secrets
	req = httptest.NewRequest(http.MethodGet, "/healthz", nil)
	rec = httptest.NewRecorder()
	srv.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 on /healthz, got %d", rec.Code)
	}
	if strings.Contains(rec.Body.String(), "top-secret-token") {
		t.Fatal("/healthz leaked auth token")
	}
}

type failingResponseWriter struct {
	hdr http.Header
}

func (f *failingResponseWriter) Header() http.Header {
	if f.hdr == nil {
		f.hdr = make(http.Header)
	}
	return f.hdr
}
func (f *failingResponseWriter) WriteHeader(int) {}
func (f *failingResponseWriter) Write([]byte) (int, error) {
	return 0, errors.New("broken pipe")
}

func TestSignalingRemovesPeerOnFailedResponseWrite(t *testing.T) {
	peers := &stubPeers{}
	srv := NewServer("", "", peers, HealthProvider{})

	req := httptest.NewRequest(http.MethodPost, "/api/webrtc/offer", strings.NewReader(`{"type":"offer","sdp":"v=0"}`))
	req.Header.Set("Content-Type", "application/json")
	srv.ServeHTTP(&failingResponseWriter{}, req)

	if peers.removed != "peer-abc" || peers.ActivePeers() != 0 {
		t.Fatalf("expected peer removed on failed response write, removed=%q active=%d", peers.removed, peers.ActivePeers())
	}
}

func TestSignalingTooManyPeersReturns429(t *testing.T) {
	peers := &stubPeers{err: rtc.ErrTooManyPeers}
	srv := NewServer("", "", peers, HealthProvider{})

	req := httptest.NewRequest(http.MethodPost, "/api/webrtc/offer", strings.NewReader(`{"type":"offer","sdp":"v=0"}`))
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	srv.ServeHTTP(rec, req)
	if rec.Code != http.StatusTooManyRequests {
		t.Fatalf("expected 429 on ErrTooManyPeers, got %d", rec.Code)
	}
}
