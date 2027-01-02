package video

import (
	"context"
	"encoding/hex"
	"errors"
	"fmt"
	"log"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/bluenviron/gortsplib/v4"
	"github.com/bluenviron/gortsplib/v4/pkg/base"
	"github.com/bluenviron/gortsplib/v4/pkg/format"
	"github.com/bluenviron/gortsplib/v4/pkg/format/rtph264"
	"github.com/bluenviron/mediacommon/v2/pkg/codecs/h264"
	"github.com/pion/rtp"
)

const (
	defaultFrameDuration = 33 * time.Millisecond
	minFrameDuration     = 5 * time.Millisecond
	maxFrameDuration     = 250 * time.Millisecond
	h264ClockRate        = 90000
)

// Sample is a zero-transcode H.264 Annex-B access unit ready for Pion TrackLocalStaticSample.
type Sample struct {
	Data       []byte
	Duration   time.Duration
	IsKeyFrame bool
	SPS        []byte
}

type subscriber struct {
	ch     chan Sample
	gotIDR bool
}

// Broadcaster pulls H.264 NAL units from a local RTSP stream (e.g. rkipc) without
// re-encoding and fans out Annex-B samples to connected WebRTC peers.
type Broadcaster struct {
	rtspURL    string
	retryDelay time.Duration

	mu      sync.Mutex
	nextID  uint64
	subs    map[uint64]*subscriber
	sps     []byte
	pps     []byte
	started bool
	closed  bool
	cancel  context.CancelFunc

	connected atomic.Bool
	wg        sync.WaitGroup
}

// NewBroadcaster constructs a zero-transcode H.264 RTSP-to-WebRTC broadcaster.
func NewBroadcaster(rtspURL string) *Broadcaster {
	return &Broadcaster{
		rtspURL:    rtspURL,
		retryDelay: 500 * time.Millisecond,
		subs:       make(map[uint64]*subscriber),
	}
}

// Connected reports whether the RTSP ingest session is currently receiving media.
func (b *Broadcaster) Connected() bool {
	return b.connected.Load()
}

// SPS returns a copy of the active session's cached H.264 SPS NALU, if available.
func (b *Broadcaster) SPS() []byte {
	b.mu.Lock()
	defer b.mu.Unlock()
	if len(b.sps) == 0 {
		return nil
	}
	return append([]byte(nil), b.sps...)
}

// ProfileLevelID returns the 6-hex-character H.264 profile-level-id (e.g. "42e01f")
// derived from the active session's SPS, or "" if unavailable.
func (b *Broadcaster) ProfileLevelID() string {
	return ParseProfileLevelID(b.SPS())
}

// H264ProfileLevel holds RFC 6184 profile-level-id bytes parsed from an H.264 SPS or SDP fmtp.
type H264ProfileLevel struct {
	ProfileIDC byte
	ProfileIOP byte
	LevelIDC   byte
}

// String formats profile-level-id as 6 lowercase hex digits.
func (p H264ProfileLevel) String() string {
	return strings.ToLower(hex.EncodeToString([]byte{p.ProfileIDC, p.ProfileIOP, p.LevelIDC}))
}

// ParseH264ProfileLevel parses profile_idc, constraint_set flags, and level_idc from a raw SPS NALU.
func ParseH264ProfileLevel(sps []byte) (H264ProfileLevel, bool) {
	if len(sps) < 4 {
		return H264ProfileLevel{}, false
	}
	return H264ProfileLevel{
		ProfileIDC: sps[1],
		ProfileIOP: sps[2],
		LevelIDC:   sps[3],
	}, true
}

// ParseProfileLevelID extracts the RFC 6184 profile-level-id hex string from a raw SPS NALU.
func ParseProfileLevelID(sps []byte) string {
	pl, ok := ParseH264ProfileLevel(sps)
	if !ok {
		return ""
	}
	return pl.String()
}

// ParseFmtpProfileLevel extracts profile-level-id from an SDP fmtp string (e.g. "packetization-mode=1;profile-level-id=42e01f").
func ParseFmtpProfileLevel(fmtp string) (H264ProfileLevel, bool) {
	idx := strings.Index(fmtp, "profile-level-id=")
	if idx < 0 {
		return H264ProfileLevel{}, false
	}
	rest := fmtp[idx+len("profile-level-id="):]
	if semi := strings.IndexByte(rest, ';'); semi >= 0 {
		rest = rest[:semi]
	}
	rest = strings.TrimSpace(rest)
	if len(rest) != 6 {
		return H264ProfileLevel{}, false
	}
	b, err := hex.DecodeString(rest)
	if err != nil || len(b) != 3 {
		return H264ProfileLevel{}, false
	}
	return H264ProfileLevel{ProfileIDC: b[0], ProfileIOP: b[1], LevelIDC: b[2]}, true
}

// IsH264ProfileCompatible reports whether a source SPS profile/constraints/level can be
// decoded by a receiver bound to decoderPL.
func IsH264ProfileCompatible(src, decoder H264ProfileLevel) bool {
	if src.LevelIDC > decoder.LevelIDC {
		return false
	}
	// Baseline family (profile_idc == 66): Constrained Baseline (constraint_set1_flag = 0x40)
	// is a strict subset of Baseline (0x00) and Main (77) and High (100).
	const constraintSet1 = 0x40
	srcConstrainedBaseline := src.ProfileIDC == 66 && (src.ProfileIOP&constraintSet1) != 0
	decConstrainedBaseline := decoder.ProfileIDC == 66 && (decoder.ProfileIOP&constraintSet1) != 0

	if decConstrainedBaseline {
		// A Constrained-Baseline-only decoder requires Constrained Baseline source.
		return srcConstrainedBaseline
	}
	if decoder.ProfileIDC == 66 {
		// Unconstrained Baseline decoder accepts Baseline and Constrained Baseline only.
		return src.ProfileIDC == 66
	}
	if decoder.ProfileIDC == 77 {
		// Main decoder accepts Constrained Baseline and Main (not unconstrained Baseline FMO/ASO).
		return srcConstrainedBaseline || src.ProfileIDC == 77
	}
	if decoder.ProfileIDC == 100 {
		// High decoder accepts Constrained Baseline, Main, and High.
		return srcConstrainedBaseline || src.ProfileIDC == 77 || src.ProfileIDC == 100
	}
	return src.ProfileIDC == decoder.ProfileIDC
}

// HasPacketizationMode1 reports whether fmtp explicitly declares RFC 6184 packetization-mode=1
// (required for STAP-A / FU-A packets produced by Pion's default H.264 payloader).
func HasPacketizationMode1(fmtp string) bool {
	for _, part := range strings.Split(fmtp, ";") {
		kv := strings.SplitN(strings.TrimSpace(part), "=", 2)
		if len(kv) == 2 && strings.EqualFold(strings.TrimSpace(kv[0]), "packetization-mode") {
			return strings.TrimSpace(kv[1]) == "1"
		}
	}
	return false
}

// CheckH264CodecCompatibility verifies that sourceSPS is compatible with the exact
// bound H.264 SDP fmtp line (requiring packetization-mode=1 and compatible profile/level).
func CheckH264CodecCompatibility(sourceSPS []byte, boundFmtp string) error {
	src, ok := ParseH264ProfileLevel(sourceSPS)
	if !ok {
		return errors.New("invalid or truncated H.264 SPS NALU")
	}
	if !HasPacketizationMode1(boundFmtp) {
		return fmt.Errorf("bound H.264 codec fmtp %q does not declare packetization-mode=1", boundFmtp)
	}
	dec, ok := ParseFmtpProfileLevel(boundFmtp)
	if !ok {
		return fmt.Errorf("bound H.264 codec fmtp %q lacks a valid profile-level-id", boundFmtp)
	}
	if !IsH264ProfileCompatible(src, dec) {
		return fmt.Errorf(
			"source H.264 stream profile-level-id=%s is incompatible with bound peer H.264 codec %s; configure rkipc sub-stream to match peer profile/level (e.g. Constrained Baseline/Main/High <= level 4.0)",
			src.String(), dec.String(),
		)
	}
	return nil
}

// SelectCompatibleFmtp picks the first fmtp in offeredFmtps that can decode sourceSPS.
func SelectCompatibleFmtp(sourceSPS []byte, offeredFmtps []string) (string, error) {
	src, ok := ParseH264ProfileLevel(sourceSPS)
	if !ok {
		return "", errors.New("invalid or truncated H.264 SPS NALU")
	}
	for _, fmtp := range offeredFmtps {
		if dec, ok := ParseFmtpProfileLevel(fmtp); ok && IsH264ProfileCompatible(src, dec) {
			return fmtp, nil
		}
	}
	return "", fmt.Errorf(
		"source H.264 stream profile-level-id=%s is incompatible with all offered H.264 profiles (%v); configure rkipc sub-stream to Constrained Baseline/Main/High <= level 4.0",
		src.String(), offeredFmtps,
	)
}

// Start launches the RTSP reconnect loop exactly once until ctx is canceled or Close is called.
func (b *Broadcaster) Start(ctx context.Context) {
	b.mu.Lock()
	if b.started || b.closed {
		b.mu.Unlock()
		return
	}
	runCtx, cancel := context.WithCancel(ctx)
	b.started = true
	b.cancel = cancel
	b.wg.Add(1)
	b.mu.Unlock()

	go func() {
		defer b.wg.Done()
		b.runLoop(runCtx)
	}()
}

// Close stops RTSP ingestion, closes all subscriber channels, and waits for exit.
func (b *Broadcaster) Close() {
	b.mu.Lock()
	if b.closed {
		b.mu.Unlock()
		b.wg.Wait()
		return
	}
	b.closed = true
	cancel := b.cancel
	for id, sub := range b.subs {
		close(sub.ch)
		delete(b.subs, id)
	}
	b.mu.Unlock()

	if cancel != nil {
		cancel()
	}
	b.wg.Wait()
}

// ResetSession clears cached decoder parameter sets and forces every subscriber
// to wait for a fresh current-session SPS/PPS + IDR keyframe.
func (b *Broadcaster) ResetSession() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.sps = nil
	b.pps = nil
	for _, sub := range b.subs {
		drainChannel(sub.ch)
		sub.gotIDR = false
	}
}

// Subscribe attaches a new WebRTC video track listener. The listener starts
// receiving frames on the next IDR keyframe once current-session SPS/PPS are known.
func (b *Broadcaster) Subscribe() (<-chan Sample, func()) {
	b.mu.Lock()
	if b.closed {
		b.mu.Unlock()
		ch := make(chan Sample)
		close(ch)
		return ch, func() {}
	}
	b.nextID++
	id := b.nextID
	sub := &subscriber{ch: make(chan Sample, 30)}
	b.subs[id] = sub
	b.mu.Unlock()

	var once sync.Once
	unsub := func() {
		once.Do(func() {
			b.mu.Lock()
			if s, ok := b.subs[id]; ok {
				delete(b.subs, id)
				close(s.ch)
			}
			b.mu.Unlock()
		})
	}
	return sub.ch, unsub
}

// SetParameterSets caches out-of-band SPS/PPS discovered from RTSP SDP.
func (b *Broadcaster) SetParameterSets(sps, pps []byte) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if len(sps) > 0 {
		b.sps = append([]byte(nil), sps...)
	}
	if len(pps) > 0 {
		b.pps = append([]byte(nil), pps...)
	}
}

// PublishAU packs an H.264 access unit (raw NALUs without start codes) into
// Annex-B bytes and delivers it non-blockingly to subscribers.
func (b *Broadcaster) PublishAU(au [][]byte, duration time.Duration) {
	if len(au) == 0 {
		return
	}
	duration = clampDuration(duration)

	var hasSPS, hasPPS bool
	isKey := h264.IsRandomAccess(au)

	b.mu.Lock()
	defer b.mu.Unlock()
	if b.closed {
		return
	}

	for _, nalu := range au {
		if len(nalu) == 0 {
			continue
		}
		switch h264.NALUType(nalu[0] & 0x1F) {
		case h264.NALUTypeSPS:
			b.sps = append([]byte(nil), nalu...)
			hasSPS = true
		case h264.NALUTypePPS:
			b.pps = append([]byte(nil), nalu...)
			hasPPS = true
		}
	}

	if len(b.subs) == 0 {
		return
	}

	haveConfig := (hasSPS || len(b.sps) > 0) && (hasPPS || len(b.pps) > 0)
	var prepend [][]byte
	if isKey {
		if !hasSPS && len(b.sps) > 0 {
			prepend = append(prepend, b.sps)
		}
		if !hasPPS && len(b.pps) > 0 {
			prepend = append(prepend, b.pps)
		}
	}

	data := packAnnexB(prepend, au)
	if len(data) == 0 {
		return
	}
	var spsCopy []byte
	if isKey && len(b.sps) > 0 {
		spsCopy = append([]byte(nil), b.sps...)
	}
	sample := Sample{Data: data, Duration: duration, IsKeyFrame: isKey, SPS: spsCopy}

	for _, sub := range b.subs {
		if !sub.gotIDR {
			if !isKey || !haveConfig {
				continue
			}
			sub.gotIDR = true
		}
		select {
		case sub.ch <- sample:
		default:
			drainChannel(sub.ch)
			if isKey && haveConfig {
				select {
				case sub.ch <- sample:
				default:
					sub.gotIDR = false
				}
			} else {
				sub.gotIDR = false
			}
		}
	}
}

// auPacer delays emission by 1 access unit so each AU's duration equals the
// exact PTS delta to the next AU (handling 25 fps, VFR, and 32-bit RTP wraparound).
type auPacer struct {
	havePending bool
	pendingAU   [][]byte
	pendingPTS  int64
	hasPTS      bool
	lastDur     time.Duration
}

func newAUPacer() *auPacer {
	return &auPacer{lastDur: defaultFrameDuration}
}

func (p *auPacer) push(au [][]byte, pts int64, ptsOK bool, emit func([][]byte, time.Duration)) {
	if !p.havePending {
		p.pendingAU = au
		p.pendingPTS = pts
		p.hasPTS = ptsOK
		p.havePending = true
		return
	}

	dur := p.lastDur
	if p.hasPTS && ptsOK && pts > p.pendingPTS {
		delta := time.Duration(pts-p.pendingPTS) * time.Second / h264ClockRate
		dur = clampDuration(delta)
		p.lastDur = dur
	}
	emit(p.pendingAU, dur)

	p.pendingAU = au
	p.pendingPTS = pts
	p.hasPTS = ptsOK
}

func (p *auPacer) flush(emit func([][]byte, time.Duration)) {
	if p.havePending {
		emit(p.pendingAU, p.lastDur)
		p.havePending = false
		p.pendingAU = nil
	}
}

func (b *Broadcaster) runLoop(ctx context.Context) {
	backoff := b.retryDelay
	for {
		if ctx.Err() != nil {
			return
		}
		err := b.pullOnce(ctx)
		b.connected.Store(false)
		b.ResetSession()
		if ctx.Err() != nil {
			return
		}
		log.Printf("[video/rtsp] disconnected from %s (%v); reconnecting in %s", b.rtspURL, err, backoff)
		timer := time.NewTimer(backoff)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
		if backoff < 5*time.Second {
			backoff *= 2
			if backoff > 5*time.Second {
				backoff = 5 * time.Second
			}
		}
	}
}

func (b *Broadcaster) pullOnce(ctx context.Context) error {
	b.ResetSession()

	u, err := base.ParseURL(b.rtspURL)
	if err != nil {
		return err
	}

	transport := gortsplib.TransportTCP
	c := &gortsplib.Client{
		Scheme:       u.Scheme,
		Host:         u.Host,
		Transport:    &transport,
		ReadTimeout:  5 * time.Second,
		WriteTimeout: 5 * time.Second,
	}

	if err := c.Start2(); err != nil {
		return err
	}

	stopClose := make(chan struct{})
	go func() {
		select {
		case <-ctx.Done():
			c.Close()
		case <-stopClose:
		}
	}()
	defer func() {
		close(stopClose)
		c.Close()
	}()

	desc, _, err := c.Describe(u)
	if err != nil {
		return err
	}

	var forma *format.H264
	medi := desc.FindFormat(&forma)
	if medi == nil {
		return errors.New("H.264 video track not found in RTSP SDP")
	}

	b.SetParameterSets(forma.SPS, forma.PPS)

	rtpDec, err := forma.CreateDecoder()
	if err != nil {
		return err
	}

	if _, err := c.Setup(desc.BaseURL, medi, 0, 0); err != nil {
		return err
	}

	pacer := newAUPacer()
	var currentPTS int64
	var currentPTSOK bool

	c.OnPacketRTP(medi, forma, func(pkt *rtp.Packet) {
		// Decode timestamp on EVERY packet (including starting FU-A fragments of
		// fragmented IDRs) before H.264 depacketization so gortsplib's PTS decoder
		// always initializes cleanly.
		if pts, ok := c.PacketPTS2(medi, pkt); ok {
			currentPTS = pts
			currentPTSOK = true
		}

		au, decErr := rtpDec.Decode(pkt)
		if decErr != nil {
			if !errors.Is(decErr, rtph264.ErrMorePacketsNeeded) &&
				!errors.Is(decErr, rtph264.ErrNonStartingPacketAndNoPrevious) {
				log.Printf("[video/rtsp] H.264 RTP depacketize warning: %v", decErr)
			}
			return
		}

		pacer.push(au, currentPTS, currentPTSOK, b.PublishAU)
		currentPTSOK = false
	})

	if _, err := c.Play(nil); err != nil {
		return err
	}

	b.connected.Store(true)
	log.Printf("[video/rtsp] streaming H.264 (zero-transcode, profile=%s) from %s",
		strconv.Quote(b.ProfileLevelID()), b.rtspURL)
	err = c.Wait()
	pacer.flush(b.PublishAU)
	return err
}

func packAnnexB(prepend, au [][]byte) []byte {
	total := 0
	for _, nalu := range prepend {
		if len(nalu) > 0 {
			total += 4 + len(nalu)
		}
	}
	for _, nalu := range au {
		if len(nalu) > 0 {
			total += 4 + len(nalu)
		}
	}
	if total == 0 {
		return nil
	}
	out := make([]byte, 0, total)
	for _, nalu := range prepend {
		if len(nalu) > 0 {
			out = append(out, 0x00, 0x00, 0x00, 0x01)
			out = append(out, nalu...)
		}
	}
	for _, nalu := range au {
		if len(nalu) > 0 {
			out = append(out, 0x00, 0x00, 0x00, 0x01)
			out = append(out, nalu...)
		}
	}
	return out
}

func clampDuration(d time.Duration) time.Duration {
	if d < minFrameDuration || d > maxFrameDuration {
		return defaultFrameDuration
	}
	return d
}

func drainChannel(ch chan Sample) {
	for {
		select {
		case <-ch:
		default:
			return
		}
	}
}
