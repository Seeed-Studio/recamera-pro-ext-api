package video

import (
	"bytes"
	"context"
	"testing"
	"time"

	"github.com/bluenviron/gortsplib/v4/pkg/format"
	"github.com/bluenviron/gortsplib/v4/pkg/format/rtph264"
	"github.com/bluenviron/gortsplib/v4/pkg/rtptime"
)

func TestBroadcasterWaitsForIDRPrependsSPSPPSAndResetsOnReconnect(t *testing.T) {
	b := NewBroadcaster("rtsp://127.0.0.1:5554/live/1")
	defer b.Close()

	sps := []byte{0x67, 0x42, 0xE0, 0x1F} // NAL type 7 (Baseline L3.1)
	pps := []byte{0x68, 0xCE, 0x3C, 0x80} // NAL type 8 (PPS)
	pFrame := []byte{0x41, 0x9A, 0x01}    // NAL type 1 (non-IDR)
	idr := []byte{0x65, 0x88, 0x84, 0x21} // NAL type 5 (IDR)

	ch, unsub := b.Subscribe()
	defer unsub()

	// Without SPS/PPS, even an IDR must not be delivered to avoid broken decode.
	b.PublishAU([][]byte{idr}, 33*time.Millisecond)
	select {
	case s := <-ch:
		t.Fatalf("unexpected IDR delivered without SPS/PPS: %+v", s)
	default:
	}

	b.SetParameterSets(sps, pps)

	// P-frame before IDR must be skipped.
	b.PublishAU([][]byte{pFrame}, 33*time.Millisecond)
	select {
	case s := <-ch:
		t.Fatalf("unexpected non-IDR frame delivered before keyframe: %+v", s)
	default:
	}

	// IDR frame must be delivered with cached SPS and PPS prepended in Annex-B format.
	b.PublishAU([][]byte{idr}, 40*time.Millisecond)
	select {
	case s := <-ch:
		if !s.IsKeyFrame || s.Duration != 40*time.Millisecond {
			t.Fatalf("unexpected IDR sample: %+v", s)
		}
		want := append([]byte{0, 0, 0, 1}, sps...)
		want = append(want, 0, 0, 0, 1)
		want = append(want, pps...)
		want = append(want, 0, 0, 0, 1)
		want = append(want, idr...)
		if !bytes.Equal(s.Data, want) {
			t.Fatalf("unexpected Annex-B bytes:\n got: %x\nwant: %x", s.Data, want)
		}
	case <-time.After(time.Second):
		t.Fatal("timed out waiting for IDR sample")
	}

	// ResetSession simulates RTSP reconnect: stale SPS/PPS and gotIDR must be cleared.
	b.ResetSession()
	if b.ProfileLevelID() != "" {
		t.Fatalf("expected SPS cleared on ResetSession, got %q", b.ProfileLevelID())
	}
	b.PublishAU([][]byte{pFrame}, 33*time.Millisecond)
	select {
	case s := <-ch:
		t.Fatalf("unexpected P-frame after ResetSession: %+v", s)
	default:
	}
}

func TestFragmentedIDRTimestampInitAndVariableFrameRatePacer(t *testing.T) {
	// Encode a large IDR NALU (>1400 bytes) into FU-A fragments so the first packet
	// returns ErrMorePacketsNeeded, proving PTS decoding before Decode() succeeds.
	forma := &format.H264{PayloadTyp: 96, PacketizationMode: 1}
	enc, err := forma.CreateEncoder()
	if err != nil {
		t.Fatalf("CreateEncoder: %v", err)
	}
	dec, err := forma.CreateDecoder()
	if err != nil {
		t.Fatalf("CreateDecoder: %v", err)
	}

	timeDec := &rtptime.GlobalDecoder2{}
	timeDec.Initialize()
	pacer := newAUPacer()

	bigIDR := make([]byte, 3000)
	bigIDR[0] = 0x65 // IDR NALU
	pFrame := []byte{0x41, 0x9A, 0x02}

	// Timestamps in 90 kHz clock wrapping across 32-bit boundary:
	// AU0 -> AU1 = 40ms (3600 ticks, 25 fps); AU1 -> AU2 = 60ms (5400 ticks, VFR).
	baseTS := uint32(0xFFFFF000)
	frames := []struct {
		au [][]byte
		ts uint32
	}{
		{[][]byte{bigIDR}, baseTS},
		{[][]byte{pFrame}, baseTS + 3600},
		{[][]byte{pFrame}, baseTS + 3600 + 5400},
	}

	var durations []time.Duration
	emit := func(_ [][]byte, d time.Duration) {
		durations = append(durations, d)
	}

	var curPTS int64
	var curPTSOK bool
	for _, f := range frames {
		pkts, err := enc.Encode(f.au)
		if err != nil {
			t.Fatalf("Encode: %v", err)
		}
		if len(f.au[0]) > 2000 && len(pkts) < 2 {
			t.Fatalf("expected fragmented IDR (>=2 RTP packets), got %d", len(pkts))
		}
		for _, pkt := range pkts {
			pkt.Timestamp = f.ts
			if pts, ok := timeDec.Decode(forma, pkt); ok {
				curPTS = pts
				curPTSOK = true
			}
			au, decErr := dec.Decode(pkt)
			if decErr == rtph264.ErrMorePacketsNeeded {
				continue
			}
			if decErr != nil {
				t.Fatalf("Decode error: %v", decErr)
			}
			pacer.push(au, curPTS, curPTSOK, emit)
			curPTSOK = false
		}
	}
	pacer.flush(emit)

	if len(durations) != 3 {
		t.Fatalf("expected 3 emitted AUs, got %d (%v)", len(durations), durations)
	}
	if durations[0] != 40*time.Millisecond || durations[1] != 60*time.Millisecond {
		t.Fatalf("expected [40ms, 60ms, ...], got %v", durations)
	}
}

func TestCheckH264CodecCompatibilityAndConstraints(t *testing.T) {
	cbSPS := []byte{0x67, 0x42, 0xE0, 0x1F}        // Constrained Baseline L3.1
	unconstrainedBL := []byte{0x67, 0x42, 0x00, 0x1F} // Unconstrained Baseline L3.1 (constraint_set1=0)
	highL40SPS := []byte{0x67, 0x64, 0x00, 0x28}   // High L4.0

	cbFmtp := "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f"
	blFmtp := "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42001f"
	highL40Fmtp := "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=640028"

	if err := CheckH264CodecCompatibility(cbSPS, cbFmtp); err != nil {
		t.Fatalf("Constrained Baseline should match 42e01f: %v", err)
	}
	if err := CheckH264CodecCompatibility(unconstrainedBL, cbFmtp); err == nil {
		t.Fatal("Unconstrained Baseline (42001f) must NOT match Constrained-Baseline-only (42e01f)")
	}
	if err := CheckH264CodecCompatibility(unconstrainedBL, blFmtp); err != nil {
		t.Fatalf("Unconstrained Baseline should match 42001f: %v", err)
	}
	if err := CheckH264CodecCompatibility(highL40SPS, cbFmtp); err == nil {
		t.Fatal("High L4.0 source must fail against 42e01f")
	}
	if err := CheckH264CodecCompatibility(highL40SPS, highL40Fmtp); err != nil {
		t.Fatalf("High L4.0 source should match 640028: %v", err)
	}
	if err := CheckH264CodecCompatibility(nil, highL40Fmtp); err == nil {
		t.Fatal("missing SPS must fail strict compatibility check")
	}

	// Mixed-profile offer (Baseline first, High second): SelectCompatibleFmtp must pick High for High source.
	selected, err := SelectCompatibleFmtp(highL40SPS, []string{cbFmtp, highL40Fmtp})
	if err != nil || selected != highL40Fmtp {
		t.Fatalf("expected High fmtp selected for High source, got %q err=%v", selected, err)
	}
}

func TestBroadcasterStandaloneCloseDoesNotBlock(t *testing.T) {
	b := NewBroadcaster("rtsp://127.0.0.1:1/unreachable")
	b.retryDelay = 20 * time.Millisecond
	b.Start(context.Background())
	b.Start(context.Background()) // idempotent

	done := make(chan struct{})
	go func() {
		b.Close()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("Broadcaster.Close() blocked with uncanceled parent context")
	}
}
