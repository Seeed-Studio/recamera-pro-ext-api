package rtc

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/pion/webrtc/v4"
	"github.com/pion/webrtc/v4/pkg/media"

	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/aihub"
	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/audio"
	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/codec"
	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/config"
	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/video"
)

func newTestClientAPI(t *testing.T, fmtps ...string) *webrtc.API {
	t.Helper()
	m := &webrtc.MediaEngine{}
	if len(fmtps) == 0 {
		if err := registerCodecs(m); err != nil {
			t.Fatalf("registerCodecs: %v", err)
		}
	} else {
		for idx, fmtp := range fmtps {
			if err := m.RegisterCodec(webrtc.RTPCodecParameters{
				RTPCodecCapability: webrtc.RTPCodecCapability{
					MimeType:    webrtc.MimeTypeH264,
					ClockRate:   90000,
					SDPFmtpLine: fmtp,
				},
				PayloadType: webrtc.PayloadType(102 + idx*2),
			}, webrtc.RTPCodecTypeVideo); err != nil {
				t.Fatalf("register H264 codec: %v", err)
			}
		}
		if err := m.RegisterCodec(webrtc.RTPCodecParameters{
			RTPCodecCapability: webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypePCMU, ClockRate: 8000, Channels: 1},
			PayloadType:        0,
		}, webrtc.RTPCodecTypeAudio); err != nil {
			t.Fatalf("register PCMU: %v", err)
		}
	}
	se := webrtc.SettingEngine{}
	se.SetIncludeLoopbackCandidate(true)
	se.SetInterfaceFilter(func(iface string) bool { return iface == "lo" })
	return webrtc.NewAPI(
		webrtc.WithMediaEngine(m),
		webrtc.WithSettingEngine(se),
	)
}

func makeClientOffer(t *testing.T, clientAPI *webrtc.API) (*webrtc.PeerConnection, *webrtc.TrackLocalStaticSample, *webrtc.DataChannel, webrtc.SessionDescription) {
	t.Helper()
	clientPC, err := clientAPI.NewPeerConnection(webrtc.Configuration{})
	if err != nil {
		t.Fatalf("client NewPeerConnection: %v", err)
	}
	if _, err := clientPC.AddTransceiverFromKind(webrtc.RTPCodecTypeVideo, webrtc.RTPTransceiverInit{
		Direction: webrtc.RTPTransceiverDirectionRecvonly,
	}); err != nil {
		t.Fatalf("add video transceiver: %v", err)
	}
	clientMic, err := webrtc.NewTrackLocalStaticSample(
		webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypePCMU, ClockRate: 8000, Channels: 1},
		"client-mic",
		"browser",
	)
	if err != nil {
		t.Fatalf("create client mic track: %v", err)
	}
	if _, err := clientPC.AddTrack(clientMic); err != nil {
		t.Fatalf("add client mic track: %v", err)
	}
	dc, err := clientPC.CreateDataChannel(AIDataChannelLabel, nil)
	if err != nil {
		t.Fatalf("create datachannel: %v", err)
	}
	offer, err := clientPC.CreateOffer(nil)
	if err != nil {
		t.Fatalf("create offer: %v", err)
	}
	gatherDone := webrtc.GatheringCompletePromise(clientPC)
	if err := clientPC.SetLocalDescription(offer); err != nil {
		t.Fatalf("set local desc: %v", err)
	}
	<-gatherDone
	return clientPC, clientMic, dc, *clientPC.LocalDescription()
}

func TestPeerConnectionDataChannelTalkbackAndCleanup(t *testing.T) {
	cfg := config.Default()
	cfg.DisableAudio = true
	cfg.AIWSURL = ""
	cfg.MaxPeers = 1

	vid := video.NewBroadcaster(cfg.RTSPURL)
	capMgr := audio.NewCapture(cfg.CaptureDevice, cfg.BufferTimeUS, cfg.PeriodTimeUS, true)
	spk := audio.NewSpeaker(cfg.PlaybackDevice, cfg.BufferTimeUS, cfg.PeriodTimeUS, true)
	hub := aihub.NewBridge("")
	defer vid.Close()
	defer capMgr.Close()
	defer spk.Close()
	defer hub.Close()

	mgr, err := NewManager(cfg, vid, capMgr, spk, hub)
	if err != nil {
		t.Fatalf("NewManager failed: %v", err)
	}
	defer mgr.CloseAll()

	clientAPI := newTestClientAPI(t)
	clientPC, clientMic, dc, offer := makeClientOffer(t, clientAPI)
	defer clientPC.Close()

	dcOpen := make(chan struct{})
	dcMsg := make(chan string, 4)
	dc.OnOpen(func() { close(dcOpen) })
	dc.OnMessage(func(msg webrtc.DataChannelMessage) {
		dcMsg <- string(msg.Data)
	})

	res, err := mgr.HandleOffer(context.Background(), offer)
	if err != nil {
		t.Fatalf("HandleOffer failed: %v", err)
	}
	if mgr.ActivePeers() != 1 {
		t.Fatalf("expected 1 active peer, got %d", mgr.ActivePeers())
	}

	if _, err := mgr.HandleOffer(context.Background(), offer); !errors.Is(err, ErrTooManyPeers) {
		t.Fatalf("expected ErrTooManyPeers, got %v", err)
	}

	if err := clientPC.SetRemoteDescription(webrtc.SessionDescription{
		Type: webrtc.SDPTypeAnswer,
		SDP:  res.SDP,
	}); err != nil {
		t.Fatalf("client SetRemoteDescription: %v", err)
	}

	select {
	case <-dcOpen:
	case <-time.After(10 * time.Second):
		t.Fatal("timed out waiting for ai-results DataChannel to open")
	}

	activePCM := make([]int16, 160)
	for i := range activePCM {
		activePCM[i] = 4000
	}
	pcmuTone := codec.EncodeULaw(activePCM)
	speakerDeadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(speakerDeadline) && spk.Owner() != res.PeerID {
		_ = clientMic.WriteSample(media.Sample{Data: pcmuTone, Duration: audio.PCMUFrameDuration})
		time.Sleep(25 * time.Millisecond)
	}
	if spk.Owner() != res.PeerID {
		t.Fatalf("expected speaker owner %q, got %q", res.PeerID, spk.Owner())
	}

	payload := `{"schema":"recamera.ai.result","schema_version":2,"type":"event","seq":0,"events":[{"kind":"fall","score":0.97}]}`
	msgDeadline := time.Now().Add(3 * time.Second)
	var received string
	for time.Now().Before(msgDeadline) {
		hub.Broadcast([]byte(payload))
		select {
		case received = <-dcMsg:
		case <-time.After(50 * time.Millisecond):
		}
		if received != "" {
			break
		}
	}
	if received == "" {
		t.Fatal("timed out waiting for AI JSON over DataChannel")
	}
	var parsed map[string]any
	if err := json.Unmarshal([]byte(received), &parsed); err != nil {
		t.Fatalf("received invalid JSON: %v", err)
	}
	if parsed["type"] != "event" {
		t.Fatalf("expected type=event, got %v", parsed["type"])
	}

	if !mgr.RemovePeer(res.PeerID) {
		t.Fatal("expected RemovePeer to return true")
	}
	if mgr.ActivePeers() != 0 {
		t.Fatalf("expected 0 active peers after RemovePeer, got %d", mgr.ActivePeers())
	}
	if spk.Owner() != "" {
		t.Fatalf("expected speaker to be released after RemovePeer, owner=%q", spk.Owner())
	}
}

func TestH264MixedProfileBindingAndPostConnectSPSChange(t *testing.T) {
	cfg := config.Default()
	cfg.DisableAudio = true
	cfg.AIWSURL = ""
	cfg.MaxPeers = 2

	vid := video.NewBroadcaster(cfg.RTSPURL)
	defer vid.Close()

	// Source runs High L4.0.
	highSPS := []byte{0x67, 0x64, 0x00, 0x28}
	pps := []byte{0x68, 0xCE, 0x3C, 0x80}
	idr := []byte{0x65, 0x88, 0x84, 0x21}
	vid.SetParameterSets(highSPS, pps)

	mgr, err := NewManager(cfg, vid, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.CloseAll()

	// 1a. High L4.0 source vs High L3.1-only offer MUST be rejected.
	highL31API := newTestClientAPI(t, "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=64001f")
	highL31PC, _, _, highL31Offer := makeClientOffer(t, highL31API)
	defer highL31PC.Close()
	if _, err := mgr.HandleOffer(context.Background(), highL31Offer); err == nil {
		t.Fatal("expected High L4.0 source to be rejected against High L3.1-only offer")
	}

	// 1b. High L4.0 source vs Baseline-only offer MUST be rejected.
	blOnlyAPI := newTestClientAPI(t, "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f")
	blOnlyPC, _, _, blOnlyOffer := makeClientOffer(t, blOnlyAPI)
	defer blOnlyPC.Close()
	if _, err := mgr.HandleOffer(context.Background(), blOnlyOffer); err == nil {
		t.Fatal("expected High L4.0 source to be rejected against Baseline-only offer")
	}

	// 1c. Mixed-profile offer (Baseline PT 102, High L4.0 PT 104): answer must preserve
	// remote PT 104 for High L4.0 AND actually deliver received video RTP on PT 104.
	mixedAPI := newTestClientAPI(
		t,
		"level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f",
		"level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=640028",
	)
	mixedPC, _, mixedDC, mixedOffer := makeClientOffer(t, mixedAPI)
	defer mixedPC.Close()

	gotVideoPT := make(chan webrtc.PayloadType, 1)
	mixedPC.OnTrack(func(remote *webrtc.TrackRemote, _ *webrtc.RTPReceiver) {
		if remote.Kind() != webrtc.RTPCodecTypeVideo {
			return
		}
		pkt, _, err := remote.ReadRTP()
		if err == nil {
			select {
			case gotVideoPT <- webrtc.PayloadType(pkt.PayloadType):
			default:
			}
		}
	})
	mixedDCOpen := make(chan struct{})
	mixedDC.OnOpen(func() { close(mixedDCOpen) })

	res, err := mgr.HandleOffer(context.Background(), mixedOffer)
	if err != nil {
		t.Fatalf("mixed-profile offer should bind High cleanly, got: %v", err)
	}
	if !strings.Contains(res.SDP, "a=fmtp:104 ") || !strings.Contains(res.SDP, "profile-level-id=640028") {
		t.Fatalf("expected answer to preserve remote PT 104 for 640028, SDP:\n%s", res.SDP)
	}
	if err := mixedPC.SetRemoteDescription(webrtc.SessionDescription{Type: webrtc.SDPTypeAnswer, SDP: res.SDP}); err != nil {
		t.Fatalf("mixedPC SetRemoteDescription: %v", err)
	}
	select {
	case <-mixedDCOpen:
	case <-time.After(10 * time.Second):
		t.Fatal("timed out waiting for mixedPC connection")
	}

	// Pump High L4.0 keyframes and assert client actually receives RTP on PT 104.
	rtpDeadline := time.Now().Add(3 * time.Second)
	var receivedPT webrtc.PayloadType
	for time.Now().Before(rtpDeadline) && receivedPT == 0 {
		vid.PublishAU([][]byte{highSPS, pps, idr}, 33*time.Millisecond)
		select {
		case receivedPT = <-gotVideoPT:
		case <-time.After(30 * time.Millisecond):
		}
	}
	if receivedPT != 104 {
		t.Fatalf("expected received video RTP on remote High PT 104, got PT %d", receivedPT)
	}
	mgr.RemovePeer(res.PeerID)

	// 2. Post-connect SPS profile upgrade: peer starts with Constrained Baseline only;
	// after RTSP reconnect upgrades source to High L4.0, manager must close incompatible peer.
	vid.ResetSession()
	cbSPS := []byte{0x67, 0x42, 0xE0, 0x1F}
	vid.SetParameterSets(cbSPS, pps)

	cbAPI := newTestClientAPI(t, "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f")
	cbPC, _, dc, cbOffer := makeClientOffer(t, cbAPI)
	defer cbPC.Close()

	dcOpen := make(chan struct{})
	dc.OnOpen(func() { close(dcOpen) })

	res2, err := mgr.HandleOffer(context.Background(), cbOffer)
	if err != nil {
		t.Fatalf("Baseline offer should succeed against Baseline source: %v", err)
	}
	if err := cbPC.SetRemoteDescription(webrtc.SessionDescription{Type: webrtc.SDPTypeAnswer, SDP: res2.SDP}); err != nil {
		t.Fatalf("SetRemoteDescription: %v", err)
	}
	select {
	case <-dcOpen:
	case <-time.After(10 * time.Second):
		t.Fatal("timed out waiting for peer to connect")
	}

	vid.ResetSession()
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) && mgr.ActivePeers() > 0 {
		vid.PublishAU([][]byte{highSPS, pps, idr}, 33*time.Millisecond)
		time.Sleep(25 * time.Millisecond)
	}
	if mgr.ActivePeers() != 0 {
		t.Fatalf("expected incompatible peer to be closed after SPS profile change to High L4.0; active=%d", mgr.ActivePeers())
	}
}

func TestH264PacketizationModeFiltering(t *testing.T) {
	cfg := config.Default()
	cfg.DisableAudio = true
	cfg.AIWSURL = ""
	cfg.MaxPeers = 2

	vid := video.NewBroadcaster(cfg.RTSPURL)
	defer vid.Close()

	mgr, err := NewManager(cfg, vid, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.CloseAll()

	// 1. Mode-0-only offer MUST be rejected even when source SPS is not yet known.
	mode0API := newTestClientAPI(t, "level-asymmetry-allowed=1;packetization-mode=0;profile-level-id=42e01f")
	mode0PC, _, _, mode0Offer := makeClientOffer(t, mode0API)
	defer mode0PC.Close()
	if _, err := mgr.HandleOffer(context.Background(), mode0Offer); err == nil {
		t.Fatal("expected packetization-mode=0-only offer to be rejected (SPS unknown)")
	}

	// Same rejection when source SPS IS known and matches profile/level.
	cbSPS := []byte{0x67, 0x42, 0xE0, 0x1F}
	pps := []byte{0x68, 0xCE, 0x3C, 0x80}
	idr := []byte{0x65, 0x88, 0x84, 0x21}
	vid.SetParameterSets(cbSPS, pps)
	if _, err := mgr.HandleOffer(context.Background(), mode0Offer); err == nil {
		t.Fatal("expected packetization-mode=0-only offer to be rejected (SPS known)")
	}

	// 2. Mixed-mode offer (mode-0 PT 102, mode-1 PT 104): answer must bind PT 104 and deliver RTP on PT 104.
	mixedModeAPI := newTestClientAPI(
		t,
		"level-asymmetry-allowed=1;packetization-mode=0;profile-level-id=42e01f",
		"level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f",
	)
	mixedPC, _, mixedDC, mixedOffer := makeClientOffer(t, mixedModeAPI)
	defer mixedPC.Close()

	gotPT := make(chan webrtc.PayloadType, 1)
	mixedPC.OnTrack(func(remote *webrtc.TrackRemote, _ *webrtc.RTPReceiver) {
		if remote.Kind() != webrtc.RTPCodecTypeVideo {
			return
		}
		if pkt, _, err := remote.ReadRTP(); err == nil {
			select {
			case gotPT <- webrtc.PayloadType(pkt.PayloadType):
			default:
			}
		}
	})
	dcOpen := make(chan struct{})
	mixedDC.OnOpen(func() { close(dcOpen) })

	res, err := mgr.HandleOffer(context.Background(), mixedOffer)
	if err != nil {
		t.Fatalf("mixed mode-0/mode-1 offer should select mode-1 PT 104, got: %v", err)
	}
	if !strings.Contains(res.SDP, "a=fmtp:104 ") || strings.Contains(res.SDP, "packetization-mode=0") {
		t.Fatalf("expected answer to select mode-1 PT 104 only, SDP:\n%s", res.SDP)
	}
	if err := mixedPC.SetRemoteDescription(webrtc.SessionDescription{Type: webrtc.SDPTypeAnswer, SDP: res.SDP}); err != nil {
		t.Fatalf("SetRemoteDescription: %v", err)
	}
	select {
	case <-dcOpen:
	case <-time.After(10 * time.Second):
		t.Fatal("timed out waiting for mixed-mode peer to connect")
	}

	deadline := time.Now().Add(3 * time.Second)
	var receivedPT webrtc.PayloadType
	for time.Now().Before(deadline) && receivedPT == 0 {
		vid.PublishAU([][]byte{cbSPS, pps, idr}, 33*time.Millisecond)
		select {
		case receivedPT = <-gotPT:
		case <-time.After(30 * time.Millisecond):
		}
	}
	if receivedPT != 104 {
		t.Fatalf("expected RTP delivered on mode-1 PT 104, got PT %d", receivedPT)
	}
	mgr.RemovePeer(res.PeerID)
}

func TestEstablishmentDeadlineExpiresUnconnectedPeer(t *testing.T) {
	cfg := config.Default()
	cfg.DisableAudio = true
	cfg.AIWSURL = ""
	cfg.MaxPeers = 1

	mgr, err := NewManager(cfg, nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	mgr.connectTimeout = 120 * time.Millisecond
	defer mgr.CloseAll()

	clientAPI := newTestClientAPI(t)
	clientPC, _, _, offer := makeClientOffer(t, clientAPI)
	defer clientPC.Close()

	if _, err := mgr.HandleOffer(context.Background(), offer); err != nil {
		t.Fatalf("HandleOffer: %v", err)
	}
	if mgr.ActivePeers() != 1 {
		t.Fatalf("expected 1 active peer, got %d", mgr.ActivePeers())
	}

	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if mgr.ActivePeers() == 0 {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("expected unconnected peer to expire after connectTimeout; active=%d", mgr.ActivePeers())
}

func TestConcurrentHandleOfferAndCloseAllWaitsForPendingOffers(t *testing.T) {
	cfg := config.Default()
	cfg.DisableAudio = true
	cfg.AIWSURL = ""
	cfg.MaxPeers = 4

	mgr, err := NewManager(cfg, nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	// Deterministically hold an admitted offer in flight until CloseAll cancels shutdownCtx,
	// then pause briefly so we prove CloseAll() genuinely blocks until HandleOffer finishes.
	admitted := make(chan struct{})
	var offerBodyExited atomic.Bool
	mgr.onOfferAdmitted = func(ctx context.Context) {
		close(admitted)
		<-ctx.Done()
		time.Sleep(40 * time.Millisecond)
		offerBodyExited.Store(true)
	}

	clientAPI := newTestClientAPI(t)
	clientPC, _, _, offer := makeClientOffer(t, clientAPI)
	defer clientPC.Close()

	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		_, _ = mgr.HandleOffer(context.Background(), offer)
	}()

	<-admitted
	// CloseAll() must wait until the held admitted offer finishes its body and exits.
	mgr.CloseAll()
	if !offerBodyExited.Load() {
		t.Fatal("CloseAll() returned before admitted in-flight HandleOffer completed")
	}
	if mgr.ActivePeers() != 0 {
		t.Fatalf("expected 0 active peers immediately after CloseAll, got %d", mgr.ActivePeers())
	}
	wg.Wait()

	if _, err := mgr.HandleOffer(context.Background(), offer); !errors.Is(err, ErrManagerClosed) {
		t.Fatalf("expected ErrManagerClosed after CloseAll, got %v", err)
	}
}

type fakeDCWriter struct {
	buffered    atomic.Uint64
	addPerSend  uint64
	sent        []string
	closed      atomic.Bool
	mu          sync.Mutex
}

func (f *fakeDCWriter) SendText(s string) error {
	f.mu.Lock()
	f.sent = append(f.sent, s)
	f.mu.Unlock()
	if f.addPerSend > 0 {
		f.buffered.Add(f.addPerSend)
	}
	return nil
}

func (f *fakeDCWriter) BufferedAmount() uint64 { return f.buffered.Load() }
func (f *fakeDCWriter) Close() error {
	f.closed.Store(true)
	return nil
}

func TestPumpAIDataChannelIndependentStallTimerWithoutNewMessages(t *testing.T) {
	cfg := config.Default()
	mgr, err := NewManager(cfg, nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	mgr.dcHighWater = 100
	mgr.dcMaxWater = 200
	mgr.dcStallWait = 60 * time.Millisecond
	defer mgr.CloseAll()

	hub := aihub.NewBridge("")
	defer hub.Close()
	sub := hub.Subscribe()
	defer sub.Close()

	// Start BELOW high-water (0); single SendText crosses high-water (0 -> 150),
	// followed by COMPLETE upstream silence. Stall timer must still arm and close dc.
	dc := &fakeDCWriter{addPerSend: 150}
	peerDone := make(chan struct{})
	dcDone := make(chan struct{})

	hub.Broadcast([]byte(`{"type":"event"}`))

	done := make(chan struct{})
	go func() {
		defer close(done)
		mgr.pumpAIDataChannel("peer-slow", dc, sub, peerDone, dcDone)
	}()

	select {
	case <-done:
	case <-time.After(1 * time.Second):
		t.Fatal("expected independent stall timer to close DataChannel after below->above send with no subsequent messages")
	}

	if !dc.closed.Load() {
		t.Fatal("expected stalled DataChannel to be closed")
	}
	dc.mu.Lock()
	defer dc.mu.Unlock()
	if len(dc.sent) != 1 || dc.sent[0] != `{"type":"event"}` {
		t.Fatalf("expected initial event sent before stall close, got %v", dc.sent)
	}
}

func TestPumpAIDataChannelClosesRatherThanDroppingControlAboveMaxWater(t *testing.T) {
	cfg := config.Default()
	mgr, err := NewManager(cfg, nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	mgr.dcHighWater = 100
	mgr.dcMaxWater = 200
	mgr.dcStallWait = 5 * time.Second
	defer mgr.CloseAll()

	hub := aihub.NewBridge("")
	defer hub.Close()
	sub := hub.Subscribe()
	defer sub.Close()

	dc := &fakeDCWriter{}
	dc.buffered.Store(250) // above dcMaxWater
	hub.Broadcast([]byte(`{"type":"source_invalidated"}`))

	done := make(chan struct{})
	go func() {
		defer close(done)
		mgr.pumpAIDataChannel("peer-over", dc, sub, make(chan struct{}), make(chan struct{}))
	}()

	select {
	case <-done:
	case <-time.After(1 * time.Second):
		t.Fatal("expected DataChannel to close immediately when control message cannot be sent above maxWater")
	}
	if !dc.closed.Load() {
		t.Fatal("expected dc.Close() to be called rather than silently dropping source_invalidated")
	}
}
