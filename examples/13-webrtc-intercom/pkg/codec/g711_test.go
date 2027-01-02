package codec

import (
	"encoding/binary"
	"math"
	"testing"
)

func TestULawRoundTripAccuracy(t *testing.T) {
	if got := DecodeULawSample(EncodeULawSample(0)); absInt(int(got)) > 8 {
		t.Fatalf("u-law silence error too large: got %d", got)
	}

	const n = 160
	in := make([]int16, n)
	for i := 0; i < n; i++ {
		in[i] = int16(16000 * math.Sin(2*math.Pi*1000*float64(i)/8000))
	}
	decoded := DecodeULaw(EncodeULaw(in))
	if len(decoded) != n {
		t.Fatalf("expected %d samples, got %d", n, len(decoded))
	}
	var sigPow, errPow float64
	for i := 0; i < n; i++ {
		s := float64(in[i])
		e := s - float64(decoded[i])
		sigPow += s * s
		errPow += e * e
	}
	snrDB := 10 * math.Log10(sigPow/errPow)
	if snrDB < 35.0 {
		t.Fatalf("u-law round-trip SNR too low: %.2f dB (want >= 35 dB)", snrDB)
	}
}

func TestALawRoundTripAccuracy(t *testing.T) {
	const n = 160
	in := make([]int16, n)
	for i := 0; i < n; i++ {
		in[i] = int16(16000 * math.Sin(2*math.Pi*1000*float64(i)/8000))
	}
	enc := make([]byte, n)
	for i, s := range in {
		enc[i] = EncodeALawSample(s)
	}
	decoded := DecodeALaw(enc)

	var sigPow, errPow float64
	for i := 0; i < n; i++ {
		s := float64(in[i])
		e := s - float64(decoded[i])
		sigPow += s * s
		errPow += e * e
	}
	snrDB := 10 * math.Log10(sigPow/errPow)
	if snrDB < 34.0 {
		t.Fatalf("A-law round-trip SNR too low: %.2f dB (want >= 34 dB)", snrDB)
	}
}

func TestDownsampler16kTo8kPassbandAndStopband(t *testing.T) {
	var sum int32
	for _, c := range fir16kTo8kQ15 {
		sum += c
	}
	if sum != 32768 {
		t.Fatalf("FIR coefficients must sum to 32768, got %d", sum)
	}

	passRMS := measureDownsampledRMS(1000)
	stopRMS := measureDownsampledRMS(6500)
	if passRMS < 10000 {
		t.Fatalf("1 kHz passband attenuated unexpectedly: rms=%.1f", passRMS)
	}
	attenuationDB := 20 * math.Log10(passRMS/stopRMS)
	if attenuationDB < 25.0 {
		t.Fatalf("6.5 kHz stopband attenuation too weak: %.2f dB (want >= 25 dB)", attenuationDB)
	}
}

func measureDownsampledRMS(freqHz float64) float64 {
	var ds Downsampler16kTo8k
	var last []int16
	for chunk := 0; chunk < 3; chunk++ {
		in := make([]int16, 320)
		for i := range in {
			idx := chunk*320 + i
			in[i] = int16(16000 * math.Sin(2*math.Pi*freqHz*float64(idx)/16000))
		}
		last = ds.Process(in)
	}
	var sumSq float64
	for _, s := range last {
		f := float64(s)
		sumSq += f * f
	}
	return math.Sqrt(sumSq / float64(len(last)))
}

func TestUpsampler8kTo16kStereo(t *testing.T) {
	var up Upsampler8kTo16kStereo
	out1 := up.Process([]int16{1000, 2000})
	if len(out1) != 16 {
		t.Fatalf("expected 16 bytes (4 stereo frames), got %d", len(out1))
	}
	want := []int16{1000, 1000, 1500, 2000}
	for i, w := range want {
		l := int16(binary.LittleEndian.Uint16(out1[i*4 : i*4+2]))
		r := int16(binary.LittleEndian.Uint16(out1[i*4+2 : i*4+4]))
		if l != w || r != w {
			t.Fatalf("frame %d: got (%d,%d), want (%d,%d)", i, l, r, w, w)
		}
	}

	out2 := up.Process([]int16{4000})
	midL := int16(binary.LittleEndian.Uint16(out2[0:2]))
	curL := int16(binary.LittleEndian.Uint16(out2[4:6]))
	if midL != 3000 || curL != 4000 {
		t.Fatalf("cross-chunk interpolation failed: got mid=%d cur=%d, want 3000, 4000", midL, curL)
	}
}

func TestPeakAbsHandlesInt16Min(t *testing.T) {
	if got := PeakAbs([]int16{-32768, 0, 100}); got != 32768 {
		t.Fatalf("expected 32768, got %d", got)
	}
}

func absInt(v int) int {
	if v < 0 {
		return -v
	}
	return v
}
