// Package codec provides pure-Go, zero-CGO G.711 (PCMU/PCMA) audio coding and
// 16 kHz <-> 8 kHz resampling for reCamera Pro's 16 kHz ALSA VQE/speaker paths.
//
// Why G.711 PCMU by default?
//   - RFC 7874 mandatory-to-implement WebRTC audio codec, natively supported by
//     major desktop/mobile browsers and common WebRTC SDKs/SFUs.
//   - Zero CGO / zero libopus cross-compilation dependencies (CGO_ENABLED=0).
//
// Swap point for 16 kHz Opus:
//   If wideband 16 kHz speech is required, replace Downsampler16kTo8k+EncodeULaw in
//   pkg/audio/alsa.go and DecodeULaw+Upsampler8kTo16kStereo in Speaker with an Opus
//   encoder/decoder (e.g. libopus via CGO or a pure-Go Opus library) and register
//   webrtc.MimeTypeOpus (48 kHz RTP clock) in pkg/rtc/manager.go.
package codec

import "encoding/binary"

const (
	ulawBias = 0x84
	ulawClip = 32635
)

var (
	ulawDecodeTable [256]int16
	alawDecodeTable [256]int16
)

func init() {
	for i := 0; i < 256; i++ {
		ulawDecodeTable[i] = decodeULawExact(byte(i))
		alawDecodeTable[i] = decodeALawExact(byte(i))
	}
}

// EncodeULawSample encodes a single 16-bit linear PCM sample into ITU-T G.711 u-law.
func EncodeULawSample(sample int16) byte {
	s := int(sample)
	sign := byte(0)
	if s < 0 {
		sign = 0x80
		s = -s
	}
	if s > ulawClip {
		s = ulawClip
	}
	s += ulawBias

	exponent := byte(7)
	for expMask := 0x4000; (s&expMask) == 0 && exponent > 0; exponent-- {
		expMask >>= 1
	}
	mantissa := byte((s >> (exponent + 3)) & 0x0F)
	return ^(sign | (exponent << 4) | mantissa)
}

func decodeULawExact(u byte) int16 {
	u = ^u
	sign := u & 0x80
	exponent := (u >> 4) & 0x07
	mantissa := u & 0x0F
	t := ((int(mantissa) << 3) + ulawBias) << exponent
	t -= ulawBias
	if sign != 0 {
		return int16(-t)
	}
	return int16(t)
}

// DecodeULawSample decodes a single ITU-T G.711 u-law byte to 16-bit linear PCM.
func DecodeULawSample(u byte) int16 {
	return ulawDecodeTable[u]
}

// EncodeULaw encodes PCM samples to G.711 u-law bytes.
func EncodeULaw(pcm []int16) []byte {
	out := make([]byte, len(pcm))
	for i, s := range pcm {
		out[i] = EncodeULawSample(s)
	}
	return out
}

// DecodeULaw decodes G.711 u-law bytes to 16-bit linear PCM.
func DecodeULaw(encoded []byte) []int16 {
	out := make([]int16, len(encoded))
	for i, b := range encoded {
		out[i] = ulawDecodeTable[b]
	}
	return out
}

// EncodeALawSample encodes a single 16-bit linear PCM sample into ITU-T G.711 A-law.
func EncodeALawSample(sample int16) byte {
	s := int(sample)
	sign := byte(0x00)
	if s >= 0 {
		sign = 0x80
	} else {
		s = -s - 1
	}
	if s > 32767 {
		s = 32767
	}

	var code byte
	if s >= 256 {
		exponent := byte(7)
		for expMask := 0x4000; (s&expMask) == 0 && exponent > 1; exponent-- {
			expMask >>= 1
		}
		mantissa := byte((s >> (exponent + 3)) & 0x0F)
		code = (exponent << 4) | mantissa
	} else {
		code = byte(s >> 4)
	}
	return (code | sign) ^ 0x55
}

func decodeALawExact(a byte) int16 {
	a ^= 0x55
	sign := a & 0x80
	exponent := (a >> 4) & 0x07
	mantissa := a & 0x0F

	var t int
	if exponent == 0 {
		t = (int(mantissa) << 4) + 8
	} else {
		t = ((int(mantissa) << 4) + 0x108) << (exponent - 1)
	}
	if sign == 0 {
		return int16(-t)
	}
	return int16(t)
}

// DecodeALawSample decodes a single ITU-T G.711 A-law byte to 16-bit linear PCM.
func DecodeALawSample(a byte) int16 {
	return alawDecodeTable[a]
}

// DecodeALaw decodes G.711 A-law bytes to 16-bit linear PCM.
func DecodeALaw(encoded []byte) []int16 {
	out := make([]int16, len(encoded))
	for i, b := range encoded {
		out[i] = alawDecodeTable[b]
	}
	return out
}

// 15-tap (order-14) symmetric low-pass FIR (fc ~= 3.4 kHz at fs = 16 kHz, Q15 sum = 32768).
// Suppresses aliasing energy above 4 kHz before 2:1 decimation to 8 kHz.
var fir16kTo8kQ15 = [15]int32{
	-164, 0, 770, 0, -2425, 0, 10011, 16384, 10011, 0, -2425, 0, 770, 0, -164,
}

// Downsampler16kTo8k performs stateful 2:1 anti-aliasing low-pass decimation
// from 16 kHz mono PCM to 8 kHz mono PCM with zero boundary clicks across chunks.
type Downsampler16kTo8k struct {
	hist [14]int16
}

// Process decimates an even-length slice of 16 kHz mono samples into 8 kHz mono samples.
func (d *Downsampler16kTo8k) Process(in []int16) []int16 {
	outLen := len(in) / 2
	if outLen == 0 {
		return nil
	}
	buf := make([]int16, len(d.hist)+len(in))
	copy(buf, d.hist[:])
	copy(buf[len(d.hist):], in)

	out := make([]int16, outLen)
	for i := 0; i < outLen; i++ {
		base := 2 * i
		var acc int64
		for k, coeff := range fir16kTo8kQ15 {
			acc += int64(buf[base+k]) * int64(coeff)
		}
		if acc >= 0 {
			acc = (acc + (1 << 14)) >> 15
		} else {
			acc = -((-acc + (1 << 14)) >> 15)
		}
		out[i] = clampInt16(acc)
	}

	copy(d.hist[:], buf[len(buf)-len(d.hist):])
	return out
}

// Upsampler8kTo16kStereo performs stateful 2x linear interpolation from 8 kHz mono
// PCM to interleaved 16 kHz 2-channel S16_LE PCM (L=R) for the RV1126B speaker path.
type Upsampler8kTo16kStereo struct {
	prev   int16
	seeded bool
}

// Process upsamples 8 kHz mono samples to interleaved 16 kHz stereo S16_LE bytes.
func (u *Upsampler8kTo16kStereo) Process(in []int16) []byte {
	if len(in) == 0 {
		return nil
	}
	out := make([]byte, len(in)*8)
	off := 0
	for _, cur := range in {
		var mid int16
		if !u.seeded {
			mid = cur
			u.seeded = true
		} else {
			mid = int16((int32(u.prev) + int32(cur)) / 2)
		}
		writeStereoSample(out[off:], mid)
		off += 4
		writeStereoSample(out[off:], cur)
		off += 4
		u.prev = cur
	}
	return out
}

func writeStereoSample(dst []byte, sample int16) {
	u := uint16(sample)
	binary.LittleEndian.PutUint16(dst[0:2], u)
	binary.LittleEndian.PutUint16(dst[2:4], u)
}

// PCMBytesToInt16 converts little-endian S16_LE bytes into int16 samples.
func PCMBytesToInt16(raw []byte) []int16 {
	n := len(raw) / 2
	out := make([]int16, n)
	for i := 0; i < n; i++ {
		out[i] = int16(binary.LittleEndian.Uint16(raw[2*i : 2*i+2]))
	}
	return out
}

// PeakAbs returns the maximum absolute amplitude in pcm.
func PeakAbs(pcm []int16) int32 {
	var peak int32
	for _, s := range pcm {
		v := int32(s)
		if v < 0 {
			v = -v
		}
		if v > peak {
			peak = v
		}
	}
	return peak
}

func clampInt16(v int64) int16 {
	if v > 32767 {
		return 32767
	}
	if v < -32768 {
		return -32768
	}
	return int16(v)
}
