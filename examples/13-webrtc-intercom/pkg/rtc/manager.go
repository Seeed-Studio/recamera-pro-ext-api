package rtc

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"log"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/pion/interceptor"
	"github.com/pion/sdp/v3"
	"github.com/pion/webrtc/v4"
	"github.com/pion/webrtc/v4/pkg/media"

	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/aihub"
	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/audio"
	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/config"
	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/video"
)

const (
	AIDataChannelLabel    = "ai-results"
	defaultGatherTimeout  = 10 * time.Second
	defaultConnectTimeout = 20 * time.Second
	defaultDisconnectWait = 5 * time.Second

	aiDCLowWater  uint64 = 16 * 1024
	aiDCHighWater uint64 = 64 * 1024
	aiDCMaxWater  uint64 = 256 * 1024
	aiDCStallWait        = 5 * time.Second
)

var (
	// ErrTooManyPeers is returned when MaxPeers is reached.
	ErrTooManyPeers = errors.New("maximum concurrent WebRTC peers reached")
	// ErrManagerClosed is returned when HandleOffer is called after CloseAll.
	ErrManagerClosed = errors.New("WebRTC manager is closed")

	registeredH264Fmtps = []string{
		"level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f",
		"level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42001f",
		"level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=4d0028",
		"level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=640028",
	}
)

// OfferResult is returned after creating a PeerConnection and gathering ICE candidates.
type OfferResult struct {
	PeerID string `json:"peer_id"`
	Type   string `json:"type"`
	SDP    string `json:"sdp"`
}

// Manager owns active WebRTC PeerConnections and bridges video, audio, and AI results.
type Manager struct {
	api            *webrtc.API
	rtcConfig      webrtc.Configuration
	maxPeers       int
	gatherTimeout  time.Duration
	connectTimeout time.Duration
	disconnectWait time.Duration
	dcHighWater    uint64
	dcMaxWater     uint64
	dcStallWait    time.Duration

	video   *video.Broadcaster
	capture *audio.Capture
	speaker *audio.Speaker
	aiHub   *aihub.Bridge

	// Optional test hook invoked inside HandleOffer after slot admission.
	onOfferAdmitted func(context.Context)

	shutdownCtx    context.Context
	shutdownCancel context.CancelFunc

	mu      sync.Mutex
	peers   map[string]*peerSession
	pending int
	closed  bool
	wg      sync.WaitGroup
}

type peerSession struct {
	id          string
	pc          *webrtc.PeerConnection
	videoTrack  *webrtc.TrackLocalStaticSample
	audioTrack  *webrtc.TrackLocalStaticSample
	videoSender *webrtc.RTPSender

	done        chan struct{}
	closeOnce   sync.Once
	mediaOnce   sync.Once
	talkClaimed atomic.Bool

	stateMu        sync.Mutex
	connectTimer   *time.Timer
	discTimer      *time.Timer
	speakerToken   uint64
	boundVideoFmtp string
	verifiedSPSHex string
}

type dataChannelWriter interface {
	SendText(string) error
	BufferedAmount() uint64
	Close() error
}

// NewManager initializes a Pion WebRTC API restricted to H.264 video and G.711 audio.
func NewManager(
	cfg config.Config,
	vid *video.Broadcaster,
	capMgr *audio.Capture,
	spk *audio.Speaker,
	hub *aihub.Bridge,
) (*Manager, error) {
	m := &webrtc.MediaEngine{}
	if err := registerCodecs(m); err != nil {
		return nil, err
	}

	i := &interceptor.Registry{}
	if err := webrtc.RegisterDefaultInterceptors(m, i); err != nil {
		return nil, err
	}

	se := webrtc.SettingEngine{}
	se.SetIncludeLoopbackCandidate(true)

	api := webrtc.NewAPI(
		webrtc.WithMediaEngine(m),
		webrtc.WithInterceptorRegistry(i),
		webrtc.WithSettingEngine(se),
	)

	rtcCfg := webrtc.Configuration{
		ICEServers: buildICEServers(cfg),
	}
	shutdownCtx, shutdownCancel := context.WithCancel(context.Background())

	return &Manager{
		api:            api,
		rtcConfig:      rtcCfg,
		maxPeers:       cfg.MaxPeers,
		gatherTimeout:  defaultGatherTimeout,
		connectTimeout: defaultConnectTimeout,
		disconnectWait: defaultDisconnectWait,
		dcHighWater:    aiDCHighWater,
		dcMaxWater:     aiDCMaxWater,
		dcStallWait:    aiDCStallWait,
		video:          vid,
		capture:        capMgr,
		speaker:        spk,
		aiHub:          hub,
		shutdownCtx:    shutdownCtx,
		shutdownCancel: shutdownCancel,
		peers:          make(map[string]*peerSession),
	}, nil
}

func registerCodecs(m *webrtc.MediaEngine) error {
	payloadTypes := []webrtc.PayloadType{102, 104, 106, 108}
	for idx, fmtp := range registeredH264Fmtps {
		c := webrtc.RTPCodecParameters{
			RTPCodecCapability: webrtc.RTPCodecCapability{
				MimeType:    webrtc.MimeTypeH264,
				ClockRate:   90000,
				SDPFmtpLine: fmtp,
			},
			PayloadType: payloadTypes[idx],
		}
		if err := m.RegisterCodec(c, webrtc.RTPCodecTypeVideo); err != nil {
			return err
		}
	}

	// Pure-Go G.711 PCMU (primary) and PCMA (fallback for downlink talkback).
	// Swap point for 16 kHz Opus: register webrtc.MimeTypeOpus (ClockRate: 48000, Channels: 2) here.
	audioCodecs := []webrtc.RTPCodecParameters{
		{
			RTPCodecCapability: webrtc.RTPCodecCapability{
				MimeType:  webrtc.MimeTypePCMU,
				ClockRate: 8000,
				Channels:  1,
			},
			PayloadType: 0,
		},
		{
			RTPCodecCapability: webrtc.RTPCodecCapability{
				MimeType:  webrtc.MimeTypePCMA,
				ClockRate: 8000,
				Channels:  1,
			},
			PayloadType: 8,
		},
	}
	for _, c := range audioCodecs {
		if err := m.RegisterCodec(c, webrtc.RTPCodecTypeAudio); err != nil {
			return err
		}
	}
	return nil
}

func buildICEServers(cfg config.Config) []webrtc.ICEServer {
	var servers []webrtc.ICEServer
	if len(cfg.STUNURLs) > 0 {
		servers = append(servers, webrtc.ICEServer{URLs: append([]string(nil), cfg.STUNURLs...)})
	}
	if cfg.TURNURL != "" {
		servers = append(servers, webrtc.ICEServer{
			URLs:           []string{cfg.TURNURL},
			Username:       cfg.TURNUsername,
			Credential:     cfg.TURNCredential,
			CredentialType: webrtc.ICECredentialTypePassword,
		})
	}
	return servers
}

// ActivePeers returns the current number of registered WebRTC peer connections.
func (m *Manager) ActivePeers() int {
	m.mu.Lock()
	defer m.mu.Unlock()
	return len(m.peers)
}

// HandleOffer negotiates an incoming browser/app SDP offer and returns an answer
// with gathered ICE candidates.
func (m *Manager) HandleOffer(ctx context.Context, offer webrtc.SessionDescription) (OfferResult, error) {
	if offer.Type != webrtc.SDPTypeOffer || strings.TrimSpace(offer.SDP) == "" {
		return OfferResult{}, errors.New("expected non-empty SDP offer")
	}

	// Reserve admission slot AND track this offer in m.wg under the lifecycle lock
	// so CloseAll() always waits for in-flight offers to finish before returning.
	m.mu.Lock()
	if m.closed {
		m.mu.Unlock()
		return OfferResult{}, ErrManagerClosed
	}
	if len(m.peers)+m.pending >= m.maxPeers {
		m.mu.Unlock()
		return OfferResult{}, ErrTooManyPeers
	}
	m.pending++
	m.wg.Add(1)
	m.mu.Unlock()
	defer m.wg.Done()

	slotReserved := true
	releaseSlot := func() {
		if slotReserved {
			m.mu.Lock()
			m.pending--
			m.mu.Unlock()
			slotReserved = false
		}
	}
	defer releaseSlot()

	// Derive offer context from manager shutdownCtx so CloseAll unblocks gathering immediately.
	offerCtx, offerCancel := context.WithCancel(ctx)
	defer offerCancel()
	stopCancel := context.AfterFunc(m.shutdownCtx, offerCancel)
	defer stopCancel()

	if m.onOfferAdmitted != nil {
		m.onOfferAdmitted(offerCtx)
	}

	// Parse remote offer's H.264 packetization-mode=1 codecs (preserving remote
	// payload types and profile-level-id limits) and filter against active source SPS.
	offeredH264 := parseOfferedH264Codecs(offer.SDP)
	if len(offeredH264) == 0 {
		return OfferResult{}, errors.New("remote SDP offer does not include any H.264 video codec with packetization-mode=1")
	}
	var sourceSPS []byte
	var preferredVideo []webrtc.RTPCodecParameters
	if m.video != nil {
		sourceSPS = m.video.SPS()
	}
	if len(sourceSPS) >= 4 {
		preferredVideo = filterCompatibleOfferCodecs(sourceSPS, offeredH264)
		if len(preferredVideo) == 0 {
			return OfferResult{}, fmt.Errorf(
				"source H.264 stream profile-level-id=%s is incompatible with all remote offered H.264 packetization-mode=1 codecs; configure rkipc sub-stream to match remote profile/level",
				video.ParseProfileLevelID(sourceSPS),
			)
		}
	} else {
		preferredVideo = offeredH264
	}

	peerID := newPeerID()
	pc, err := m.api.NewPeerConnection(m.rtcConfig)
	if err != nil {
		return OfferResult{}, fmt.Errorf("create peer connection: %w", err)
	}

	session, videoSender, audioSender, err := m.initPeerSession(peerID, pc, preferredVideo)
	if err != nil {
		_ = pc.Close()
		return OfferResult{}, err
	}

	m.mu.Lock()
	if m.closed {
		m.pending--
		slotReserved = false
		m.mu.Unlock()
		_ = pc.Close()
		return OfferResult{}, ErrManagerClosed
	}
	m.pending--
	slotReserved = false
	m.peers[peerID] = session
	m.mu.Unlock()

	m.spawn(func() { drainRTCP(videoSender, session.done) })
	m.spawn(func() { drainRTCP(audioSender, session.done) })

	if m.connectTimeout > 0 {
		session.startConnectTimer(m.connectTimeout, func() {
			if session.pc.ConnectionState() != webrtc.PeerConnectionStateConnected {
				log.Printf("[rtc] peer=%s establishment timeout (%s); closing", session.id, m.connectTimeout)
				m.RemovePeer(session.id)
			}
		})
	}

	if err := m.negotiateOffer(offerCtx, session, offer); err != nil {
		m.RemovePeer(peerID)
		return OfferResult{}, err
	}

	localDesc := pc.LocalDescription()
	if localDesc == nil {
		m.RemovePeer(peerID)
		return OfferResult{}, errors.New("missing local SDP after negotiation")
	}

	boundFmtp := resolveBoundVideoFmtp(videoSender, preferredVideo)
	session.setBoundVideoFmtp(boundFmtp)

	if len(sourceSPS) >= 4 {
		if err := video.CheckH264CodecCompatibility(sourceSPS, boundFmtp); err != nil {
			m.RemovePeer(peerID)
			return OfferResult{}, err
		}
		session.setVerifiedSPS(video.ParseProfileLevelID(sourceSPS))
	}

	return OfferResult{
		PeerID: peerID,
		Type:   localDesc.Type.String(),
		SDP:    localDesc.SDP,
	}, nil
}

// parseOfferedH264Codecs extracts H.264 video codecs directly from the remote SDP
// offer, preserving the remote's payload types, clock rate, and fmtp limits.
func parseOfferedH264Codecs(offerSDP string) []webrtc.RTPCodecParameters {
	var sd sdp.SessionDescription
	if err := sd.UnmarshalString(offerSDP); err != nil {
		return nil
	}
	var out []webrtc.RTPCodecParameters
	for _, md := range sd.MediaDescriptions {
		if md.MediaName.Media != "video" {
			continue
		}
		rtpmap := make(map[string]string)
		fmtpMap := make(map[string]string)
		for _, attr := range md.Attributes {
			switch attr.Key {
			case "rtpmap":
				if sp := strings.IndexByte(attr.Value, ' '); sp > 0 {
					rtpmap[attr.Value[:sp]] = attr.Value[sp+1:]
				}
			case "fmtp":
				if sp := strings.IndexByte(attr.Value, ' '); sp > 0 {
					fmtpMap[attr.Value[:sp]] = attr.Value[sp+1:]
				}
			}
		}
		for _, ptStr := range md.MediaName.Formats {
			enc, ok := rtpmap[ptStr]
			if !ok || !strings.HasPrefix(strings.ToLower(enc), "h264/") {
				continue
			}
			var pt uint64
			for i := 0; i < len(ptStr); i++ {
				if ptStr[i] < '0' || ptStr[i] > '9' {
					pt = 0
					break
				}
				pt = pt*10 + uint64(ptStr[i]-'0')
			}
			if pt == 0 || pt > 127 {
				continue
			}
			fmtp := fmtpMap[ptStr]
			if !video.HasPacketizationMode1(fmtp) {
				continue
			}
			out = append(out, webrtc.RTPCodecParameters{
				RTPCodecCapability: webrtc.RTPCodecCapability{
					MimeType:    webrtc.MimeTypeH264,
					ClockRate:   90000,
					SDPFmtpLine: fmtp,
				},
				PayloadType: webrtc.PayloadType(pt),
			})
		}
		break
	}
	return out
}

func filterCompatibleOfferCodecs(sourceSPS []byte, offered []webrtc.RTPCodecParameters) []webrtc.RTPCodecParameters {
	var out []webrtc.RTPCodecParameters
	for _, c := range offered {
		if err := video.CheckH264CodecCompatibility(sourceSPS, c.SDPFmtpLine); err == nil {
			out = append(out, c)
		}
	}
	return out
}

func resolveBoundVideoFmtp(sender *webrtc.RTPSender, preferred []webrtc.RTPCodecParameters) string {
	if sender != nil {
		params := sender.GetParameters()
		for _, c := range params.Codecs {
			if strings.EqualFold(c.MimeType, webrtc.MimeTypeH264) && c.SDPFmtpLine != "" {
				// Return the remote offer's actual fmtp matching the negotiated payload type
				// so remote level/profile caps are preserved even if Pion partially matched.
				for _, pref := range preferred {
					if pref.PayloadType == c.PayloadType && pref.SDPFmtpLine != "" {
						return pref.SDPFmtpLine
					}
				}
				return c.SDPFmtpLine
			}
		}
	}
	if len(preferred) > 0 {
		return preferred[0].SDPFmtpLine
	}
	return ""
}

func (m *Manager) initPeerSession(peerID string, pc *webrtc.PeerConnection, preferredVideo []webrtc.RTPCodecParameters) (*peerSession, *webrtc.RTPSender, *webrtc.RTPSender, error) {
	videoCap := webrtc.RTPCodecCapability{
		MimeType:  webrtc.MimeTypeH264,
		ClockRate: 90000,
	}
	if len(preferredVideo) > 0 && preferredVideo[0].SDPFmtpLine != "" {
		videoCap.SDPFmtpLine = preferredVideo[0].SDPFmtpLine
	}
	videoTrack, err := webrtc.NewTrackLocalStaticSample(videoCap, "camera-h264", "recamera")
	if err != nil {
		return nil, nil, nil, err
	}
	audioTrack, err := webrtc.NewTrackLocalStaticSample(
		webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypePCMU, ClockRate: 8000, Channels: 1},
		"mic-pcmu",
		"recamera",
	)
	if err != nil {
		return nil, nil, nil, err
	}

	vt, err := pc.AddTransceiverFromTrack(videoTrack, webrtc.RTPTransceiverInit{
		Direction: webrtc.RTPTransceiverDirectionSendonly,
	})
	if err != nil {
		return nil, nil, nil, err
	}
	if len(preferredVideo) > 0 {
		if err := vt.SetCodecPreferences(preferredVideo); err != nil {
			return nil, nil, nil, err
		}
	}
	videoSender := vt.Sender()
	audioSender, err := pc.AddTrack(audioTrack)
	if err != nil {
		return nil, nil, nil, err
	}

	s := &peerSession{
		id:          peerID,
		pc:          pc,
		videoTrack:  videoTrack,
		audioTrack:  audioTrack,
		videoSender: videoSender,
		done:        make(chan struct{}),
	}

	pc.OnTrack(func(remote *webrtc.TrackRemote, _ *webrtc.RTPReceiver) {
		m.handleRemoteTrack(s, remote)
	})

	pc.OnDataChannel(func(dc *webrtc.DataChannel) {
		if dc.Label() == AIDataChannelLabel {
			m.bindAIDataChannel(s, dc)
		}
	})

	pc.OnConnectionStateChange(func(state webrtc.PeerConnectionState) {
		m.onPeerStateChange(s, state)
	})

	return s, videoSender, audioSender, nil
}

func (m *Manager) negotiateOffer(ctx context.Context, s *peerSession, offer webrtc.SessionDescription) error {
	if err := s.pc.SetRemoteDescription(offer); err != nil {
		return fmt.Errorf("set remote description: %w", err)
	}
	answer, err := s.pc.CreateAnswer(nil)
	if err != nil {
		return fmt.Errorf("create answer: %w", err)
	}
	gatherComplete := webrtc.GatheringCompletePromise(s.pc)
	if err := s.pc.SetLocalDescription(answer); err != nil {
		return fmt.Errorf("set local description: %w", err)
	}

	timer := time.NewTimer(m.gatherTimeout)
	defer timer.Stop()
	select {
	case <-gatherComplete:
		return nil
	case <-timer.C:
		log.Printf("[rtc] peer=%s ICE gathering hit timeout (%s); returning gathered candidates", s.id, m.gatherTimeout)
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func (m *Manager) onPeerStateChange(s *peerSession, state webrtc.PeerConnectionState) {
	log.Printf("[rtc] peer=%s state=%s", s.id, state.String())
	switch state {
	case webrtc.PeerConnectionStateConnected:
		s.cancelConnectTimer()
		s.cancelDisconnectTimer()
		s.mediaOnce.Do(func() {
			m.startMediaPumps(s)
		})
	case webrtc.PeerConnectionStateDisconnected:
		s.startDisconnectTimer(m.disconnectWait, func() {
			if s.pc.ConnectionState() != webrtc.PeerConnectionStateConnected {
				m.RemovePeer(s.id)
			}
		})
	case webrtc.PeerConnectionStateFailed, webrtc.PeerConnectionStateClosed:
		s.cancelConnectTimer()
		s.cancelDisconnectTimer()
		if !m.spawn(func() { m.RemovePeer(s.id) }) {
			m.closeSession(s)
		}
	}
}

func (m *Manager) startMediaPumps(s *peerSession) {
	if m.video != nil {
		m.spawn(func() {
			vidCh, vidUnsub := m.video.Subscribe()
			defer vidUnsub()
			for {
				select {
				case <-s.done:
					return
				case sample, ok := <-vidCh:
					if !ok {
						return
					}
					// Revalidate source SPS compatibility on first keyframe and any RTSP reconnect/profile change.
					if sample.IsKeyFrame && len(sample.SPS) >= 4 {
						if err := s.verifyKeyFrameSPS(sample.SPS); err != nil {
							log.Printf("[rtc] peer=%s closing due to H.264 incompatibility: %v", s.id, err)
							m.spawn(func() { m.RemovePeer(s.id) })
							return
						}
					}
					if err := s.videoTrack.WriteSample(media.Sample{
						Data:     sample.Data,
						Duration: sample.Duration,
					}); err != nil {
						return
					}
				}
			}
		})
	}

	if m.capture != nil {
		m.spawn(func() {
			audCh, audUnsub := m.capture.Subscribe()
			defer audUnsub()
			for {
				select {
				case <-s.done:
					return
				case pkt, ok := <-audCh:
					if !ok {
						return
					}
					if err := s.audioTrack.WriteSample(media.Sample{
						Data:     pkt,
						Duration: audio.PCMUFrameDuration,
					}); err != nil {
						return
					}
				}
			}
		})
	}
}

func (m *Manager) handleRemoteTrack(s *peerSession, remote *webrtc.TrackRemote) {
	if remote.Kind() != webrtc.RTPCodecTypeAudio || m.speaker == nil {
		return
	}
	// Admit at most one talkback audio track per peer connection.
	if !s.talkClaimed.CompareAndSwap(false, true) {
		log.Printf("[rtc] peer=%s ignoring duplicate remote audio track", s.id)
		return
	}
	defer func() {
		if tok := s.takeSpeakerToken(); tok != 0 {
			m.speaker.Release(tok)
		}
		s.talkClaimed.Store(false)
	}()

	var token uint64
	var loggedBusy bool

	for {
		select {
		case <-s.done:
			return
		default:
		}
		pkt, _, err := remote.ReadRTP()
		if err != nil {
			if !errors.Is(err, io.EOF) {
				log.Printf("[rtc] peer=%s remote audio track ended: %v", s.id, err)
			}
			return
		}
		if len(pkt.Payload) == 0 {
			continue
		}
		// Read current negotiated codec per packet to handle dynamic PCMU/PCMA switches.
		curMime := strings.ToLower(remote.Codec().MimeType)
		if curMime != "audio/pcmu" && curMime != "audio/pcma" {
			log.Printf("[rtc] peer=%s stopping talkback on unsupported codec %q", s.id, curMime)
			return
		}

		newToken, writeErr := m.speaker.AcquireAndWriteG711(s.id, token, curMime, pkt.Payload)
		if newToken != token {
			s.setSpeakerToken(newToken)
			if newToken != 0 {
				loggedBusy = false
				log.Printf("[rtc] peer=%s acquired speaker talkback (token=%d codec=%s)", s.id, newToken, curMime)
			}
			token = newToken
		}
		if writeErr != nil {
			if errors.Is(writeErr, audio.ErrSpeakerBusy) {
				if !loggedBusy {
					log.Printf("[rtc] peer=%s talkback waiting: speaker currently owned by %q", s.id, m.speaker.Owner())
					loggedBusy = true
				}
				continue
			}
			if !errors.Is(writeErr, audio.ErrPlaybackUnavailable) {
				log.Printf("[rtc] peer=%s speaker write warning: %v", s.id, writeErr)
			}
		}
	}
}

func (m *Manager) bindAIDataChannel(s *peerSession, dc *webrtc.DataChannel) {
	if m.aiHub == nil {
		return
	}
	dc.SetBufferedAmountLowThreshold(aiDCLowWater)
	dcDone := make(chan struct{})
	var closeDCOnce sync.Once
	stopDC := func() {
		closeDCOnce.Do(func() { close(dcDone) })
	}

	dc.OnClose(stopDC)
	dc.OnOpen(func() {
		log.Printf("[rtc] peer=%s DataChannel %q open", s.id, dc.Label())
		m.spawn(func() {
			sub := m.aiHub.Subscribe()
			defer sub.Close()
			m.pumpAIDataChannel(s.id, dc, sub, s.done, dcDone)
		})
	})
}

func (m *Manager) pumpAIDataChannel(
	peerID string,
	dc dataChannelWriter,
	sub *aihub.Subscription,
	peerDone <-chan struct{},
	dcDone <-chan struct{},
) {
	var stallTimer *time.Timer
	var stallCh <-chan time.Time
	stopStall := func() {
		if stallTimer != nil {
			stallTimer.Stop()
			stallTimer = nil
			stallCh = nil
		}
	}
	armStall := func() {
		if stallTimer == nil && m.dcStallWait > 0 {
			stallTimer = time.NewTimer(m.dcStallWait)
			stallCh = stallTimer.C
		}
	}
	defer stopStall()

	for {
		for {
			msg, ok, closed := sub.Pop()
			if !ok {
				if closed {
					if sub.Overflowed() {
						log.Printf("[rtc] peer=%s closing DataChannel after AI control queue overflow", peerID)
						_ = dc.Close()
					}
					return
				}
				break
			}

			buffered := dc.BufferedAmount()
			if buffered >= m.dcMaxWater {
				if !msg.IsReplaceable() {
					// Cannot silently discard control/event/invalidation messages: close consumer cleanly.
					log.Printf("[rtc] peer=%s closing DataChannel: control message %q exceeded max buffer (%d bytes)",
						peerID, msg.Type, buffered)
					_ = dc.Close()
					return
				}
				armStall()
				continue
			}
			if buffered >= m.dcHighWater {
				armStall()
				if msg.IsReplaceable() {
					continue
				}
			} else {
				stopStall()
			}
			if err := dc.SendText(string(msg.Data)); err != nil {
				return
			}
			// Recheck occupancy after send: if this final send crossed high-water,
			// arm the independent stall timer even if no subsequent message arrives.
			if dc.BufferedAmount() >= m.dcHighWater {
				armStall()
			}
		}

		select {
		case <-peerDone:
			return
		case <-dcDone:
			return
		case <-sub.Notify():
		case <-stallCh:
			stallTimer = nil
			stallCh = nil
			if dc.BufferedAmount() >= m.dcHighWater {
				log.Printf("[rtc] peer=%s closing stalled DataChannel (buffered=%d bytes)", peerID, dc.BufferedAmount())
				_ = dc.Close()
				return
			}
		}
	}
}

// RemovePeer closes and unregisters peerID, releasing its speaker claim if held.
func (m *Manager) RemovePeer(peerID string) bool {
	m.mu.Lock()
	s, ok := m.peers[peerID]
	if ok {
		delete(m.peers, peerID)
	}
	m.mu.Unlock()
	if !ok {
		return false
	}
	m.closeSession(s)
	return true
}

// CloseAll cancels in-flight offers, closes every active PeerConnection, and waits
// for all admitted offer operations and worker goroutines to exit before returning.
func (m *Manager) CloseAll() {
	m.mu.Lock()
	m.closed = true
	sessions := make([]*peerSession, 0, len(m.peers))
	for id, s := range m.peers {
		sessions = append(sessions, s)
		delete(m.peers, id)
	}
	m.mu.Unlock()

	m.shutdownCancel()

	for _, s := range sessions {
		m.closeSession(s)
	}
	m.wg.Wait()
}

func (m *Manager) closeSession(s *peerSession) {
	s.closeOnce.Do(func() {
		s.cancelConnectTimer()
		s.cancelDisconnectTimer()
		close(s.done)
		if tok := s.takeSpeakerToken(); tok != 0 && m.speaker != nil {
			m.speaker.Release(tok)
		}
		_ = s.pc.Close()
	})
}

// spawn launches a tracked worker only while the manager is open, guaranteeing
// wg.Add(1) never races with wg.Wait() in CloseAll.
func (m *Manager) spawn(fn func()) bool {
	m.mu.Lock()
	if m.closed {
		m.mu.Unlock()
		return false
	}
	m.wg.Add(1)
	m.mu.Unlock()

	go func() {
		defer m.wg.Done()
		fn()
	}()
	return true
}

func (s *peerSession) setBoundVideoFmtp(fmtp string) {
	s.stateMu.Lock()
	s.boundVideoFmtp = fmtp
	s.stateMu.Unlock()
}

func (s *peerSession) setVerifiedSPS(hexPL string) {
	s.stateMu.Lock()
	s.verifiedSPSHex = hexPL
	s.stateMu.Unlock()
}

func (s *peerSession) verifyKeyFrameSPS(sps []byte) error {
	pl := video.ParseProfileLevelID(sps)
	s.stateMu.Lock()
	if pl != "" && pl == s.verifiedSPSHex {
		s.stateMu.Unlock()
		return nil
	}
	boundFmtp := s.boundVideoFmtp
	s.stateMu.Unlock()

	if boundFmtp == "" {
		boundFmtp = resolveBoundVideoFmtp(s.videoSender, nil)
		s.setBoundVideoFmtp(boundFmtp)
	}
	if err := video.CheckH264CodecCompatibility(sps, boundFmtp); err != nil {
		return err
	}
	s.setVerifiedSPS(pl)
	return nil
}

func (s *peerSession) startConnectTimer(d time.Duration, fn func()) {
	s.stateMu.Lock()
	defer s.stateMu.Unlock()
	if s.connectTimer != nil {
		s.connectTimer.Stop()
	}
	s.connectTimer = time.AfterFunc(d, fn)
}

func (s *peerSession) cancelConnectTimer() {
	s.stateMu.Lock()
	defer s.stateMu.Unlock()
	if s.connectTimer != nil {
		s.connectTimer.Stop()
		s.connectTimer = nil
	}
}

func (s *peerSession) startDisconnectTimer(d time.Duration, fn func()) {
	s.stateMu.Lock()
	defer s.stateMu.Unlock()
	if s.discTimer != nil {
		s.discTimer.Stop()
	}
	s.discTimer = time.AfterFunc(d, fn)
}

func (s *peerSession) cancelDisconnectTimer() {
	s.stateMu.Lock()
	defer s.stateMu.Unlock()
	if s.discTimer != nil {
		s.discTimer.Stop()
		s.discTimer = nil
	}
}

func (s *peerSession) setSpeakerToken(tok uint64) {
	s.stateMu.Lock()
	s.speakerToken = tok
	s.stateMu.Unlock()
}

func (s *peerSession) takeSpeakerToken() uint64 {
	s.stateMu.Lock()
	tok := s.speakerToken
	s.speakerToken = 0
	s.stateMu.Unlock()
	return tok
}

func drainRTCP(sender *webrtc.RTPSender, done <-chan struct{}) {
	buf := make([]byte, 1500)
	for {
		select {
		case <-done:
			return
		default:
		}
		if _, _, err := sender.Read(buf); err != nil {
			return
		}
	}
}

func newPeerID() string {
	var b [8]byte
	_, _ = rand.Read(b[:])
	return "peer-" + hex.EncodeToString(b[:])
}
