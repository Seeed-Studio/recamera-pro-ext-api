package audio

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log"
	"os/exec"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/codec"
)

const (
	CaptureRateHz       = 16000
	CaptureChannels     = 1
	CaptureFrameSamples = 320 // 20 ms @ 16 kHz
	CaptureFrameBytes   = CaptureFrameSamples * 2
	PCMUFrameDuration   = 20 * time.Millisecond

	PlaybackRateHz   = 16000
	PlaybackChannels = 2

	defaultIdleTimeout     = 3 * time.Second
	defaultSilencePeak     = int32(64) // ~ -54 dBFS; above G.711 zero-code noise floor
	defaultPlaybackBackoff = 500 * time.Millisecond
	maxPlaybackBackoff     = 5 * time.Second
	healthyPlaybackWindow  = 2 * time.Second
	childKillGrace         = 500 * time.Millisecond
)

var (
	// ErrSpeakerBusy indicates another active talker currently owns playback.
	ErrSpeakerBusy = errors.New("speaker is busy with another active talker")
	// ErrPlaybackUnavailable indicates aplay failed recently and is backing off (e.g. EBUSY).
	ErrPlaybackUnavailable = errors.New("speaker playback temporarily unavailable (backing off after failure)")
	// ErrUnsupportedAudioCodec indicates an incoming WebRTC audio track codec is not PCMU/PCMA.
	ErrUnsupportedAudioCodec = errors.New("unsupported audio codec (expected audio/PCMU or audio/PCMA)")
)

// CaptureProcess abstracts the stdout stream and lifecycle of an audio capture subprocess.
type CaptureProcess interface {
	Stdout() io.Reader
	Kill() error
	Wait() error
}

// PlaybackProcess abstracts the stdin stream and lifecycle of an audio playback subprocess.
type PlaybackProcess interface {
	Stdin() io.WriteCloser
	Kill() error
	Wait() error
}

// CaptureFactory creates a capture subprocess for the given ALSA arguments.
type CaptureFactory func(ctx context.Context, name string, args []string) (CaptureProcess, error)

// PlaybackFactory creates a playback subprocess for the given ALSA arguments.
type PlaybackFactory func(ctx context.Context, name string, args []string) (PlaybackProcess, error)

// BuildCaptureArgs returns the controlled argument slice for arecord (never via shell).
func BuildCaptureArgs(device string, bufferTimeUS, periodTimeUS int) []string {
	return []string{
		"-D", device,
		"-f", "S16_LE",
		"-r", fmt.Sprintf("%d", CaptureRateHz),
		"-c", fmt.Sprintf("%d", CaptureChannels),
		"-t", "raw",
		"-q",
		fmt.Sprintf("--buffer-time=%d", bufferTimeUS),
		fmt.Sprintf("--period-time=%d", periodTimeUS),
	}
}

// BuildPlaybackArgs returns the controlled argument slice for aplay (never via shell).
func BuildPlaybackArgs(device string, bufferTimeUS, periodTimeUS int) []string {
	return []string{
		"-D", device,
		"-f", "S16_LE",
		"-r", fmt.Sprintf("%d", PlaybackRateHz),
		"-c", fmt.Sprintf("%d", PlaybackChannels),
		"-t", "raw",
		"-q",
		fmt.Sprintf("--buffer-time=%d", bufferTimeUS),
		fmt.Sprintf("--period-time=%d", periodTimeUS),
	}
}

type execCaptureProc struct {
	cmd    *exec.Cmd
	stdout io.ReadCloser
}

func (p *execCaptureProc) Stdout() io.Reader { return p.stdout }
func (p *execCaptureProc) Kill() error {
	if p.cmd.Process != nil {
		return p.cmd.Process.Kill()
	}
	return nil
}
func (p *execCaptureProc) Wait() error { return p.cmd.Wait() }

func defaultCaptureFactory(ctx context.Context, name string, args []string) (CaptureProcess, error) {
	cmd := exec.CommandContext(ctx, name, args...)
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	return &execCaptureProc{cmd: cmd, stdout: stdout}, nil
}

type execPlaybackProc struct {
	cmd   *exec.Cmd
	stdin io.WriteCloser
}

func (p *execPlaybackProc) Stdin() io.WriteCloser { return p.stdin }
func (p *execPlaybackProc) Kill() error {
	if p.cmd.Process != nil {
		return p.cmd.Process.Kill()
	}
	return nil
}
func (p *execPlaybackProc) Wait() error { return p.cmd.Wait() }

func defaultPlaybackFactory(ctx context.Context, name string, args []string) (PlaybackProcess, error) {
	cmd := exec.CommandContext(ctx, name, args...)
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return nil, err
	}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	return &execPlaybackProc{cmd: cmd, stdin: stdin}, nil
}

// Capture reads 16 kHz mono PCM from ALSA (e.g. ai_asr_vqe), downsamples to
// 8 kHz with anti-aliasing, encodes to G.711 PCMU, and broadcasts 20 ms frames
// to active WebRTC peers. It runs arecord only while at least one subscriber exists.
type Capture struct {
	device       string
	bufferTimeUS int
	periodTimeUS int
	disabled     bool
	factory      CaptureFactory
	retryDelay   time.Duration

	mu      sync.Mutex
	nextID  uint64
	subs    map[uint64]chan []byte
	started bool
	closed  bool
	wake    chan struct{}

	cancel context.CancelFunc
	wg     sync.WaitGroup
}

// NewCapture creates a Capture manager. Call Start(ctx) to run its supervisor loop.
func NewCapture(device string, bufferTimeUS, periodTimeUS int, disabled bool) *Capture {
	return &Capture{
		device:       device,
		bufferTimeUS: bufferTimeUS,
		periodTimeUS: periodTimeUS,
		disabled:     disabled,
		factory:      defaultCaptureFactory,
		retryDelay:   500 * time.Millisecond,
		subs:         make(map[uint64]chan []byte),
		wake:         make(chan struct{}, 1),
	}
}

// Start launches the background supervisor exactly once until ctx is canceled or Close is called.
func (c *Capture) Start(ctx context.Context) {
	c.mu.Lock()
	if c.started || c.closed {
		c.mu.Unlock()
		return
	}
	runCtx, cancel := context.WithCancel(ctx)
	c.started = true
	c.cancel = cancel
	c.wg.Add(1)
	c.mu.Unlock()

	go func() {
		defer c.wg.Done()
		c.supervise(runCtx)
	}()
}

// Close stops capture, reaps any running arecord process, and closes subscriber channels.
func (c *Capture) Close() {
	c.mu.Lock()
	if c.closed {
		c.mu.Unlock()
		c.wg.Wait()
		return
	}
	c.closed = true
	cancel := c.cancel
	for id, ch := range c.subs {
		close(ch)
		delete(c.subs, id)
	}
	c.mu.Unlock()

	if cancel != nil {
		cancel()
	}
	c.signalWake()
	c.wg.Wait()
}

// Subscribe registers a listener for 20 ms G.711 PCMU frames (160 bytes each).
func (c *Capture) Subscribe() (<-chan []byte, func()) {
	c.mu.Lock()
	if c.closed {
		c.mu.Unlock()
		ch := make(chan []byte)
		close(ch)
		return ch, func() {}
	}
	c.nextID++
	id := c.nextID
	ch := make(chan []byte, 25)
	c.subs[id] = ch
	c.mu.Unlock()

	c.signalWake()

	var once sync.Once
	unsub := func() {
		once.Do(func() {
			c.mu.Lock()
			if subCh, ok := c.subs[id]; ok {
				delete(c.subs, id)
				close(subCh)
			}
			c.mu.Unlock()
			c.signalWake()
		})
	}
	return ch, unsub
}

func (c *Capture) hasSubscribers() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return !c.closed && len(c.subs) > 0
}

func (c *Capture) signalWake() {
	select {
	case c.wake <- struct{}{}:
	default:
	}
}

func (c *Capture) broadcast(frame []byte) {
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, ch := range c.subs {
		select {
		case ch <- frame:
		default:
			select {
			case <-ch:
			default:
			}
			select {
			case ch <- frame:
			default:
			}
		}
	}
}

func (c *Capture) supervise(ctx context.Context) {
	backoff := c.retryDelay
	for {
		if ctx.Err() != nil {
			return
		}
		if c.disabled || !c.hasSubscribers() {
			backoff = c.retryDelay
			select {
			case <-ctx.Done():
				return
			case <-c.wake:
				continue
			}
		}

		err := c.runOnce(ctx)
		if ctx.Err() != nil {
			return
		}
		if !c.hasSubscribers() {
			backoff = c.retryDelay
			continue
		}
		if err != nil {
			log.Printf("[audio/capture] arecord exited (%v); retrying in %s", err, backoff)
		}
		timer := time.NewTimer(backoff)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-c.wake:
			timer.Stop()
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

func (c *Capture) runOnce(ctx context.Context) error {
	childCtx, childCancel := context.WithCancel(ctx)
	defer childCancel()

	args := BuildCaptureArgs(c.device, c.bufferTimeUS, c.periodTimeUS)
	proc, err := c.factory(childCtx, "arecord", args)
	if err != nil {
		return err
	}

	stopWatcher := make(chan struct{})
	watchDone := make(chan struct{})
	go func() {
		defer close(watchDone)
		for {
			select {
			case <-stopWatcher:
				return
			case <-ctx.Done():
				childCancel()
				_ = proc.Kill()
				return
			case <-c.wake:
				if !c.hasSubscribers() {
					childCancel()
					_ = proc.Kill()
					return
				}
			}
		}
	}()

	var ds codec.Downsampler16kTo8k
	raw := make([]byte, CaptureFrameBytes)
	var readErr error
	for {
		if _, err := io.ReadFull(proc.Stdout(), raw); err != nil {
			readErr = err
			break
		}
		pcm16k := codec.PCMBytesToInt16(raw)
		pcm8k := ds.Process(pcm16k)
		// Swap point for 16 kHz Opus: encode pcm16k directly instead of ds.Process + EncodeULaw.
		pcmu := codec.EncodeULaw(pcm8k)
		c.broadcast(pcmu)
	}

	close(stopWatcher)
	<-watchDone
	childCancel()
	_ = proc.Kill()
	waitErr := proc.Wait()
	if readErr != nil && !errors.Is(readErr, io.EOF) {
		return readErr
	}
	return waitErr
}

type activePlayback struct {
	proc      PlaybackProcess
	startedAt time.Time
	writeMu   sync.Mutex
	upsampler codec.Upsampler8kTo16kStereo
	closeOnce sync.Once
	done      chan struct{}
	exited    atomic.Bool

	errMu   sync.Mutex
	exitErr error
}

func newActivePlayback(proc PlaybackProcess, now time.Time) *activePlayback {
	ap := &activePlayback{
		proc:      proc,
		startedAt: now,
		done:      make(chan struct{}),
	}
	go func() {
		err := proc.Wait()
		ap.errMu.Lock()
		ap.exitErr = err
		ap.errMu.Unlock()
		ap.exited.Store(true)
		close(ap.done)
	}()
	return ap
}

func (ap *activePlayback) waitErr() error {
	ap.errMu.Lock()
	defer ap.errMu.Unlock()
	return ap.exitErr
}

func (ap *activePlayback) close() error {
	ap.closeOnce.Do(func() {
		_ = ap.proc.Stdin().Close()
		timer := time.NewTimer(childKillGrace)
		defer timer.Stop()
		select {
		case <-ap.done:
		case <-timer.C:
			_ = ap.proc.Kill()
			<-ap.done
		}
	})
	<-ap.done
	return ap.waitErr()
}

// Speaker manages exclusive talkback playback to the RV1126B hardware speaker
// (hw:CARD=rockchiprv1126b,DEV=0).
//
// Invariants:
//   - Only one track acquisition token may own the speaker at a time.
//   - Both packet inactivity and sustained acoustic silence expire playback AND
//     logical ownership together after idleTimeout.
//   - Teardown of a previous aplay process completes before any replacement
//     aplay is spawned, preventing overlapping opens on the exclusive ALSA device.
//   - Repeated early exits (e.g. ALSA EBUSY) trigger exponential backoff.
type Speaker struct {
	device       string
	bufferTimeUS int
	periodTimeUS int
	disabled     bool
	idleTimeout  time.Duration
	silencePeak  int32
	baseBackoff  time.Duration
	factory      PlaybackFactory
	now          func() time.Time

	mu           sync.Mutex
	owner        string
	ownerToken   uint64
	nextToken    uint64
	active       *activePlayback
	closingDone  chan struct{}
	idleDeadline time.Time
	idleTimer    *time.Timer
	failCount    int
	retryAfter   time.Time
	closed       bool
}

// NewSpeaker creates a single-talker ALSA playback manager.
func NewSpeaker(device string, bufferTimeUS, periodTimeUS int, disabled bool) *Speaker {
	return &Speaker{
		device:       device,
		bufferTimeUS: bufferTimeUS,
		periodTimeUS: periodTimeUS,
		disabled:     disabled,
		idleTimeout:  defaultIdleTimeout,
		silencePeak:  defaultSilencePeak,
		baseBackoff:  defaultPlaybackBackoff,
		factory:      defaultPlaybackFactory,
		now:          time.Now,
	}
}

// Acquire claims the single talkback slot for peerID and returns a unique
// acquisition token. Returns (0, false) if any track already owns the speaker
// (including another track on the same peer) or if the speaker is closed.
func (s *Speaker) Acquire(peerID string) (uint64, bool) {
	if peerID == "" {
		return 0, false
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed || s.ownerToken != 0 {
		return 0, false
	}
	s.nextToken++
	tok := s.nextToken
	s.owner = peerID
	s.ownerToken = tok
	if s.idleTimeout > 0 {
		s.idleDeadline = s.now().Add(s.idleTimeout)
		s.scheduleIdleLocked(tok, s.idleTimeout)
	}
	return tok, true
}

// Owner returns the peer ID currently holding the talkback slot, or "".
func (s *Speaker) Owner() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.owner
}

// PlaybackUnavailable reports whether playback is currently in failure backoff.
func (s *Speaker) PlaybackUnavailable() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return !s.retryAfter.IsZero() && s.now().Before(s.retryAfter)
}

// WriteG711 decodes incoming PCMU/PCMA audio, detects acoustic activity, upsamples
// 8 kHz mono to 16 kHz stereo S16_LE, and writes it to aplay.
func (s *Speaker) WriteG711(token uint64, mimeType string, payload []byte) error {
	pcm8k, err := decodeG711(mimeType, payload)
	if err != nil || len(pcm8k) == 0 {
		return err
	}
	return s.writeDecoded(token, pcm8k)
}

// AcquireAndWriteG711 handles continuous talkback streams across silence-induced
// idle expirations and peer handovers:
//   - If token is active, writes decoded audio (updating idle deadline on speech).
//   - If token is zero or expired (ErrSpeakerBusy) and the packet contains active
//     speech, attempts to reacquire exclusive speaker ownership for peerID.
//   - Returns the currently held token (0 if unowned/busy) and any write error.
func (s *Speaker) AcquireAndWriteG711(peerID string, token uint64, mimeType string, payload []byte) (uint64, error) {
	pcm8k, err := decodeG711(mimeType, payload)
	if err != nil || len(pcm8k) == 0 {
		return token, err
	}
	activeSpeech := codec.PeakAbs(pcm8k) >= s.silencePeak

	if token != 0 {
		writeErr := s.writeDecoded(token, pcm8k)
		if !errors.Is(writeErr, ErrSpeakerBusy) {
			return token, writeErr
		}
		// Previous token expired during silence; drop stale token and retry on active speech.
		token = 0
	}

	if !activeSpeech {
		return 0, nil
	}
	newToken, ok := s.Acquire(peerID)
	if !ok {
		return 0, ErrSpeakerBusy
	}
	writeErr := s.writeDecoded(newToken, pcm8k)
	if errors.Is(writeErr, ErrSpeakerBusy) {
		return 0, writeErr
	}
	return newToken, writeErr
}

func decodeG711(mimeType string, payload []byte) ([]int16, error) {
	if len(payload) == 0 {
		return nil, nil
	}
	switch strings.ToLower(strings.TrimSpace(mimeType)) {
	case "audio/pcmu":
		return codec.DecodeULaw(payload), nil
	case "audio/pcma":
		return codec.DecodeALaw(payload), nil
	default:
		return nil, fmt.Errorf("%w: %s", ErrUnsupportedAudioCodec, mimeType)
	}
}

func (s *Speaker) writeDecoded(token uint64, pcm8k []int16) error {
	activeSpeech := codec.PeakAbs(pcm8k) >= s.silencePeak
	ap, err := s.prepareWrite(token, activeSpeech)
	if err != nil || ap == nil {
		return err
	}

	ap.writeMu.Lock()
	pcm16kStereo := ap.upsampler.Process(pcm8k)
	_, writeErr := ap.proc.Stdin().Write(pcm16kStereo)
	ap.writeMu.Unlock()

	if writeErr != nil {
		s.handlePlaybackFailure(ap, writeErr)
		return writeErr
	}

	// Reset backoff once aplay has stayed healthy past healthyPlaybackWindow.
	if s.now().Sub(ap.startedAt) >= healthyPlaybackWindow {
		s.mu.Lock()
		if s.active == ap && s.failCount > 0 {
			s.failCount = 0
			s.retryAfter = time.Time{}
		}
		s.mu.Unlock()
	}
	return nil
}

func (s *Speaker) prepareWrite(token uint64, activeSpeech bool) (*activePlayback, error) {
	for {
		s.mu.Lock()
		if s.closed || token == 0 || s.ownerToken != token {
			s.mu.Unlock()
			return nil, ErrSpeakerBusy
		}

		now := s.now()
		if activeSpeech && s.idleTimeout > 0 {
			s.idleDeadline = now.Add(s.idleTimeout)
			s.scheduleIdleLocked(token, s.idleTimeout)
		} else if s.idleTimeout > 0 && !s.idleDeadline.IsZero() && !now.Before(s.idleDeadline) {
			// Sustained silence exceeded idleTimeout: expire playback and ownership.
			ap, done := s.detachOwnerLocked()
			s.mu.Unlock()
			s.finishClose(ap, done)
			return nil, ErrSpeakerBusy
		}

		if s.disabled {
			s.mu.Unlock()
			return nil, nil
		}

		// Do not spawn aplay for initial silence when no playback process is running.
		if s.active == nil && !activeSpeech {
			s.mu.Unlock()
			return nil, nil
		}

		// If existing aplay already exited unexpectedly (e.g. EBUSY), tear it down and record backoff.
		if s.active != nil && s.active.exited.Load() {
			ap := s.active
			done := s.detachActiveLocked(ap)
			s.mu.Unlock()
			exitErr := s.finishClose(ap, done)
			s.recordFailure(ap.startedAt, exitErr)
			return nil, ErrPlaybackUnavailable
		}

		if s.active != nil {
			ap := s.active
			s.mu.Unlock()
			return ap, nil
		}

		// Wait for any previous aplay teardown to finish before spawning a replacement.
		if waitCh := s.closingDone; waitCh != nil {
			s.mu.Unlock()
			<-waitCh
			continue
		}

		if !s.retryAfter.IsZero() && now.Before(s.retryAfter) {
			s.mu.Unlock()
			return nil, ErrPlaybackUnavailable
		}

		args := BuildPlaybackArgs(s.device, s.bufferTimeUS, s.periodTimeUS)
		proc, err := s.factory(context.Background(), "aplay", args)
		if err != nil {
			s.recordFailureLocked(now, err)
			s.mu.Unlock()
			return nil, err
		}
		ap := newActivePlayback(proc, now)
		s.active = ap
		s.mu.Unlock()
		return ap, nil
	}
}

func (s *Speaker) scheduleIdleLocked(token uint64, delay time.Duration) {
	if s.idleTimer != nil {
		s.idleTimer.Stop()
	}
	s.idleTimer = time.AfterFunc(delay, func() {
		s.onIdleFire(token)
	})
}

func (s *Speaker) onIdleFire(token uint64) {
	s.mu.Lock()
	if s.closed || s.ownerToken != token {
		s.mu.Unlock()
		return
	}
	now := s.now()
	if !s.idleDeadline.IsZero() && now.Before(s.idleDeadline) {
		// Stale timer raced with a fresh activity update; reschedule for remaining budget.
		s.scheduleIdleLocked(token, s.idleDeadline.Sub(now))
		s.mu.Unlock()
		return
	}
	ap, done := s.detachOwnerLocked()
	s.mu.Unlock()

	s.finishClose(ap, done)
}

func (s *Speaker) handlePlaybackFailure(ap *activePlayback, writeErr error) {
	s.mu.Lock()
	done := s.detachActiveLocked(ap)
	s.mu.Unlock()

	exitErr := s.finishClose(ap, done)
	if exitErr == nil {
		exitErr = writeErr
	}
	s.recordFailure(ap.startedAt, exitErr)
}

func (s *Speaker) recordFailure(startedAt time.Time, err error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.now().Sub(startedAt) >= healthyPlaybackWindow {
		s.failCount = 0
	}
	s.recordFailureLocked(s.now(), err)
}

func (s *Speaker) recordFailureLocked(now time.Time, err error) {
	s.failCount++
	backoff := s.baseBackoff
	for i := 1; i < s.failCount && backoff < maxPlaybackBackoff; i++ {
		backoff *= 2
	}
	if backoff > maxPlaybackBackoff {
		backoff = maxPlaybackBackoff
	}
	s.retryAfter = now.Add(backoff)
	log.Printf("[audio/speaker] aplay error (%v); backing off %s", err, backoff)
}

func (s *Speaker) detachActiveLocked(ap *activePlayback) chan struct{} {
	if s.active != ap {
		return nil
	}
	s.active = nil
	done := make(chan struct{})
	s.closingDone = done
	return done
}

func (s *Speaker) detachOwnerLocked() (*activePlayback, chan struct{}) {
	s.owner = ""
	s.ownerToken = 0
	s.idleDeadline = time.Time{}
	if s.idleTimer != nil {
		s.idleTimer.Stop()
		s.idleTimer = nil
	}
	ap := s.active
	if ap == nil {
		return nil, nil
	}
	s.active = nil
	done := make(chan struct{})
	s.closingDone = done
	return ap, done
}

func (s *Speaker) finishClose(ap *activePlayback, done chan struct{}) error {
	if ap == nil {
		return nil
	}
	err := ap.close()
	if done != nil {
		s.mu.Lock()
		if s.closingDone == done {
			s.closingDone = nil
		}
		s.mu.Unlock()
		close(done)
	}
	return err
}

// Release frees the talkback slot if owned by token and immediately closes aplay.
func (s *Speaker) Release(token uint64) {
	if token == 0 {
		return
	}
	s.mu.Lock()
	if s.ownerToken != token {
		s.mu.Unlock()
		return
	}
	ap, done := s.detachOwnerLocked()
	s.mu.Unlock()

	s.finishClose(ap, done)
}

// Close shuts down the speaker manager and waits for any active or closing aplay subprocess.
func (s *Speaker) Close() {
	s.mu.Lock()
	s.closed = true
	ap, done := s.detachOwnerLocked()
	prevClosing := s.closingDone
	if done != nil {
		prevClosing = nil
	}
	s.mu.Unlock()

	s.finishClose(ap, done)
	if prevClosing != nil {
		<-prevClosing
	}
}
