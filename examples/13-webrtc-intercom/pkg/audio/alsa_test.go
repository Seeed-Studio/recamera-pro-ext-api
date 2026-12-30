package audio

import (
	"bytes"
	"context"
	"encoding/binary"
	"errors"
	"io"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/codec"
)

type fakePlaybackProc struct {
	pr      *io.PipeReader
	pw      *io.PipeWriter
	buf     bytes.Buffer
	mu      sync.Mutex
	killed  atomic.Bool
	waited  atomic.Bool
	done    chan struct{}
	exitErr error
}

func newFakePlaybackProc() *fakePlaybackProc {
	pr, pw := io.Pipe()
	fp := &fakePlaybackProc{
		pr:   pr,
		pw:   pw,
		done: make(chan struct{}),
	}
	go func() {
		defer close(fp.done)
		tmp := make([]byte, 4096)
		for {
			n, err := pr.Read(tmp)
			if n > 0 {
				fp.mu.Lock()
				fp.buf.Write(tmp[:n])
				fp.mu.Unlock()
			}
			if err != nil {
				return
			}
		}
	}()
	return fp
}

func (f *fakePlaybackProc) Stdin() io.WriteCloser { return f.pw }
func (f *fakePlaybackProc) Kill() error {
	f.killed.Store(true)
	return f.pr.Close()
}
func (f *fakePlaybackProc) Wait() error {
	<-f.done
	f.waited.Store(true)
	return f.exitErr
}
func (f *fakePlaybackProc) Written() []byte {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := make([]byte, f.buf.Len())
	copy(out, f.buf.Bytes())
	return out
}

func activePCMUFrame(n int) []byte {
	pcm := make([]int16, n)
	for i := range pcm {
		pcm[i] = 4000
	}
	return codec.EncodeULaw(pcm)
}

func silentPCMUFrame(n int) []byte {
	return codec.EncodeULaw(make([]int16, n))
}

func TestSpeakerSingleTalkerDistinctTokensAndRelease(t *testing.T) {
	spk := NewSpeaker("hw:CARD=rockchiprv1126b,DEV=0", 40000, 10000, false)
	var mu sync.Mutex
	var procs []*fakePlaybackProc
	spk.factory = func(ctx context.Context, name string, args []string) (PlaybackProcess, error) {
		if name != "aplay" {
			t.Errorf("expected aplay, got %q", name)
		}
		fp := newFakePlaybackProc()
		mu.Lock()
		procs = append(procs, fp)
		mu.Unlock()
		return fp, nil
	}
	defer spk.Close()

	tok1, ok := spk.Acquire("peer-1")
	if !ok || tok1 == 0 {
		t.Fatal("peer-1 should acquire speaker")
	}
	// Duplicate track on SAME peer AND different peer must both be rejected.
	if tokDup, ok := spk.Acquire("peer-1"); ok || tokDup != 0 {
		t.Fatal("second track on peer-1 must be rejected")
	}
	if tok2, ok := spk.Acquire("peer-2"); ok || tok2 != 0 {
		t.Fatal("peer-2 must be rejected while peer-1 owns speaker")
	}
	if err := spk.WriteG711(tok1+999, "audio/PCMU", activePCMUFrame(160)); !errors.Is(err, ErrSpeakerBusy) {
		t.Fatalf("expected ErrSpeakerBusy for invalid token, got %v", err)
	}

	if err := spk.WriteG711(tok1, "audio/PCMU", activePCMUFrame(160)); err != nil {
		t.Fatalf("WriteG711 PCMU failed: %v", err)
	}
	pcma := make([]byte, 80)
	for i := range pcma {
		pcma[i] = codec.EncodeALawSample(2000)
	}
	if err := spk.WriteG711(tok1, "audio/PCMA", pcma); err != nil {
		t.Fatalf("WriteG711 PCMA failed: %v", err)
	}

	spk.Release(tok1)
	if spk.Owner() != "" {
		t.Fatalf("expected empty owner after Release, got %q", spk.Owner())
	}

	mu.Lock()
	if len(procs) != 1 {
		mu.Unlock()
		t.Fatalf("expected 1 aplay spawn, got %d", len(procs))
	}
	p0 := procs[0]
	mu.Unlock()

	if !p0.waited.Load() {
		t.Fatal("expected aplay process to be waited/reaped on Release")
	}
	if got := len(p0.Written()); got != (160+80)*8 {
		t.Fatalf("expected %d stereo bytes written, got %d", (160+80)*8, got)
	}

	// Next peer acquires cleanly, and a stale Release(tok1) must NOT disrupt peer-2.
	tok2, ok := spk.Acquire("peer-2")
	if !ok {
		t.Fatal("peer-2 should acquire speaker after peer-1 released")
	}
	spk.Release(tok1)
	if spk.Owner() != "peer-2" {
		t.Fatalf("stale Release(tok1) disrupted peer-2 ownership: owner=%q", spk.Owner())
	}
	spk.Release(tok2)
}

func TestSpeakerIdleTimeoutReleasesOwnershipAndAllowsNextPeer(t *testing.T) {
	spk := NewSpeaker("hw:CARD=rockchiprv1126b,DEV=0", 40000, 10000, false)
	spk.idleTimeout = 80 * time.Millisecond
	fp := newFakePlaybackProc()
	spk.factory = func(ctx context.Context, name string, args []string) (PlaybackProcess, error) {
		return fp, nil
	}
	defer spk.Close()

	tok1, ok := spk.Acquire("peer-idle")
	if !ok {
		t.Fatal("acquire failed")
	}
	if err := spk.WriteG711(tok1, "audio/PCMU", activePCMUFrame(160)); err != nil {
		t.Fatalf("write failed: %v", err)
	}

	deadline := time.Now().Add(1 * time.Second)
	for time.Now().Before(deadline) {
		if fp.waited.Load() && spk.Owner() == "" {
			// Second peer must immediately be able to acquire after idle expiration.
			tok2, ok := spk.Acquire("peer-next")
			if !ok || tok2 == 0 {
				t.Fatal("expected peer-next to acquire after idle expiration")
			}
			spk.Release(tok2)
			return
		}
		time.Sleep(15 * time.Millisecond)
	}
	t.Fatalf("expected idle watchdog to reap aplay and clear owner (waited=%v owner=%q)", fp.waited.Load(), spk.Owner())
}

func TestSpeakerContinuousSilenceStillTriggersIdleRelease(t *testing.T) {
	spk := NewSpeaker("hw:CARD=rockchiprv1126b,DEV=0", 40000, 10000, false)
	spk.idleTimeout = 90 * time.Millisecond
	fp := newFakePlaybackProc()
	spk.factory = func(ctx context.Context, name string, args []string) (PlaybackProcess, error) {
		return fp, nil
	}
	defer spk.Close()

	tok, ok := spk.Acquire("peer-silent")
	if !ok {
		t.Fatal("acquire failed")
	}
	if err := spk.WriteG711(tok, "audio/PCMU", activePCMUFrame(160)); err != nil {
		t.Fatalf("initial active write failed: %v", err)
	}

	// Stream continuous G.711 silence packets; idle timeout must still fire.
	silence := silentPCMUFrame(160)
	deadline := time.Now().Add(1 * time.Second)
	for time.Now().Before(deadline) {
		err := spk.WriteG711(tok, "audio/PCMU", silence)
		if errors.Is(err, ErrSpeakerBusy) && fp.waited.Load() && spk.Owner() == "" {
			return
		}
		time.Sleep(15 * time.Millisecond)
	}
	t.Fatalf("continuous silent RTP kept speaker alive (waited=%v owner=%q)", fp.waited.Load(), spk.Owner())
}

func TestSpeakerSpeechSilenceSpeechResumptionAndHandover(t *testing.T) {
	spk := NewSpeaker("hw:CARD=rockchiprv1126b,DEV=0", 40000, 10000, false)
	spk.idleTimeout = 80 * time.Millisecond

	var spawns atomic.Int32
	spk.factory = func(ctx context.Context, name string, args []string) (PlaybackProcess, error) {
		spawns.Add(1)
		return newFakePlaybackProc(), nil
	}
	defer spk.Close()

	// 1. Peer-1 speaks -> acquires token & starts aplay.
	tok1, err := spk.AcquireAndWriteG711("peer-1", 0, "audio/PCMU", activePCMUFrame(160))
	if err != nil || tok1 == 0 || spk.Owner() != "peer-1" {
		t.Fatalf("peer-1 initial talk failed: tok=%d owner=%q err=%v", tok1, spk.Owner(), err)
	}

	// Competing peer-2 is rejected while peer-1 is active.
	tok2, err := spk.AcquireAndWriteG711("peer-2", 0, "audio/PCMU", activePCMUFrame(160))
	if !errors.Is(err, ErrSpeakerBusy) || tok2 != 0 {
		t.Fatalf("expected peer-2 rejected while peer-1 active, tok=%d err=%v", tok2, err)
	}

	// 2. Peer-1 pauses (continuous silence) past idleTimeout -> ownership & aplay expire.
	silence := silentPCMUFrame(160)
	deadline := time.Now().Add(1 * time.Second)
	for time.Now().Before(deadline) && spk.Owner() != "" {
		tok1, _ = spk.AcquireAndWriteG711("peer-1", tok1, "audio/PCMU", silence)
		time.Sleep(15 * time.Millisecond)
	}
	if spk.Owner() != "" {
		t.Fatalf("expected idle release after silence, owner=%q", spk.Owner())
	}

	// 3. Peer-1 resumes speaking on the same track -> reacquires a fresh token cleanly.
	tok1Resumed, err := spk.AcquireAndWriteG711("peer-1", tok1, "audio/PCMU", activePCMUFrame(160))
	if err != nil || tok1Resumed == 0 || tok1Resumed == tok1 || spk.Owner() != "peer-1" {
		t.Fatalf("expected peer-1 speech resumption with fresh token, old=%d new=%d owner=%q err=%v",
			tok1, tok1Resumed, spk.Owner(), err)
	}

	// 4. Peer-1 goes silent again -> peer-2 smoothly takes over when speaking.
	deadline = time.Now().Add(1 * time.Second)
	for time.Now().Before(deadline) && spk.Owner() != "" {
		time.Sleep(15 * time.Millisecond)
	}
	tok2, err = spk.AcquireAndWriteG711("peer-2", 0, "audio/PCMU", activePCMUFrame(160))
	if err != nil || tok2 == 0 || spk.Owner() != "peer-2" {
		t.Fatalf("expected peer-2 handover after peer-1 idle, tok=%d owner=%q err=%v", tok2, spk.Owner(), err)
	}
	spk.Release(tok2)
	if spawns.Load() < 3 {
		t.Fatalf("expected 3 separate aplay lifecycles across pause/resume/handover, got %d", spawns.Load())
	}
}

func TestSpeakerStaleIdleCallbackDoesNotCloseRefreshedSession(t *testing.T) {
	spk := NewSpeaker("hw:CARD=rockchiprv1126b,DEV=0", 40000, 10000, false)
	spk.idleTimeout = 200 * time.Millisecond
	fp := newFakePlaybackProc()
	spk.factory = func(ctx context.Context, name string, args []string) (PlaybackProcess, error) {
		return fp, nil
	}
	defer spk.Close()

	tok, ok := spk.Acquire("peer-active")
	if !ok {
		t.Fatal("acquire failed")
	}
	if err := spk.WriteG711(tok, "audio/PCMU", activePCMUFrame(160)); err != nil {
		t.Fatalf("write failed: %v", err)
	}

	// Simulate a stale timer firing before the refreshed deadline.
	spk.onIdleFire(tok)
	if fp.waited.Load() || spk.Owner() != "peer-active" {
		t.Fatal("stale idle callback must not close active playback before deadline")
	}
	spk.Release(tok)
}

func TestSpeakerEarlyExitAppliesBackoff(t *testing.T) {
	spk := NewSpeaker("hw:CARD=rockchiprv1126b,DEV=0", 40000, 10000, false)
	spk.baseBackoff = 150 * time.Millisecond

	var spawns atomic.Int32
	spk.factory = func(ctx context.Context, name string, args []string) (PlaybackProcess, error) {
		spawns.Add(1)
		fp := newFakePlaybackProc()
		fp.exitErr = errors.New("aplay: Device or resource busy")
		// Immediately simulate EBUSY exit.
		_ = fp.pr.Close()
		return fp, nil
	}
	defer spk.Close()

	tok, ok := spk.Acquire("peer-ebusy")
	if !ok {
		t.Fatal("acquire failed")
	}
	defer spk.Release(tok)

	// Pump 20 packets in quick succession; backoff must prevent 20 aplay respawns.
	for i := 0; i < 20; i++ {
		_ = spk.WriteG711(tok, "audio/PCMU", activePCMUFrame(160))
		time.Sleep(5 * time.Millisecond)
	}
	if got := spawns.Load(); got > 2 {
		t.Fatalf("expected failure backoff to cap spawns <= 2, got %d", got)
	}
	if !spk.PlaybackUnavailable() {
		t.Fatal("expected PlaybackUnavailable() to report true during backoff")
	}
}

type fakeCaptureProc struct {
	pr     *io.PipeReader
	pw     *io.PipeWriter
	waited atomic.Bool
}

func newFakeCaptureProc() *fakeCaptureProc {
	pr, pw := io.Pipe()
	return &fakeCaptureProc{pr: pr, pw: pw}
}

func (f *fakeCaptureProc) Stdout() io.Reader { return f.pr }
func (f *fakeCaptureProc) Kill() error {
	_ = f.pw.Close()
	return f.pr.Close()
}
func (f *fakeCaptureProc) Wait() error {
	f.waited.Store(true)
	return nil
}

func TestCaptureOnDemandStartStopAndStandaloneClose(t *testing.T) {
	capMgr := NewCapture("ai_asr_vqe", 40000, 10000, false)
	capMgr.retryDelay = 20 * time.Millisecond

	var spawns atomic.Int32
	var lastProc atomic.Pointer[fakeCaptureProc]
	capMgr.factory = func(ctx context.Context, name string, args []string) (CaptureProcess, error) {
		if name != "arecord" {
			t.Errorf("expected arecord, got %q", name)
		}
		spawns.Add(1)
		fp := newFakeCaptureProc()
		lastProc.Store(fp)
		go func() {
			frame := make([]byte, CaptureFrameBytes)
			for i := 0; i < CaptureFrameSamples; i++ {
				binary.LittleEndian.PutUint16(frame[2*i:2*i+2], uint16(int16(8000)))
			}
			for {
				if _, err := fp.pw.Write(frame); err != nil {
					return
				}
				time.Sleep(5 * time.Millisecond)
			}
		}()
		return fp, nil
	}

	// Repeated Start calls must be idempotent, and Close must terminate even with Background context.
	capMgr.Start(context.Background())
	capMgr.Start(context.Background())

	time.Sleep(40 * time.Millisecond)
	if spawns.Load() != 0 {
		t.Fatalf("expected 0 spawns with no subscribers, got %d", spawns.Load())
	}

	ch, unsub := capMgr.Subscribe()
	select {
	case pkt := <-ch:
		if len(pkt) != 160 {
			t.Fatalf("expected 160-byte PCMU packet, got %d", len(pkt))
		}
	case <-time.After(1 * time.Second):
		t.Fatal("timed out waiting for PCMU frame")
	}

	unsub()
	deadline := time.Now().Add(1 * time.Second)
	reaped := false
	for time.Now().Before(deadline) {
		if p := lastProc.Load(); p != nil && p.waited.Load() {
			reaped = true
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	if !reaped {
		t.Fatal("expected arecord to be stopped and reaped after last unsubscribe")
	}

	done := make(chan struct{})
	go func() {
		capMgr.Close()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(1 * time.Second):
		t.Fatal("Capture.Close() blocked with uncanceled parent context")
	}
}
