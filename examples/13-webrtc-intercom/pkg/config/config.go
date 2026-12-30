package config

import (
	"errors"
	"flag"
	"fmt"
	"net"
	"net/url"
	"os"
	"strings"
)

const (
	DefaultListenAddr     = "127.0.0.1:8095"
	DefaultRTSPURL        = "rtsp://127.0.0.1:5554/live/1"
	DefaultAIWSURL        = "ws://127.0.0.1:8125/ws/ai/results/v2"
	DefaultCaptureDevice  = "ai_asr_vqe"
	DefaultPlaybackDevice = "hw:CARD=rockchiprv1126b,DEV=0"
	DefaultBufferTimeUS   = 40000
	DefaultPeriodTimeUS   = 10000
	DefaultMaxPeers       = 4
)

// Config holds runtime parameters for the WebRTC intercom bridge.
type Config struct {
	ListenAddr     string
	AuthToken      string
	RTSPURL        string
	AIWSURL        string
	CaptureDevice  string
	PlaybackDevice string
	BufferTimeUS   int
	PeriodTimeUS   int
	DisableAudio   bool
	STUNURLs       []string
	TURNURL        string
	TURNUsername   string
	TURNCredential string
	MaxPeers       int
	WebDir         string
	ReadyFD        int
}

// Default returns a safe default configuration bound strictly to loopback.
func Default() Config {
	return Config{
		ListenAddr:     DefaultListenAddr,
		RTSPURL:        DefaultRTSPURL,
		AIWSURL:        DefaultAIWSURL,
		CaptureDevice:  DefaultCaptureDevice,
		PlaybackDevice: DefaultPlaybackDevice,
		BufferTimeUS:   DefaultBufferTimeUS,
		PeriodTimeUS:   DefaultPeriodTimeUS,
		MaxPeers:       DefaultMaxPeers,
		ReadyFD:        -1,
	}
}

// ParseFlags parses CLI flags and environment overrides (WEBRTC_AUTH_TOKEN,
// WEBRTC_TURN_CREDENTIAL) into a validated Config.
func ParseFlags(args []string) (Config, error) {
	cfg := Default()
	var stunCSV string

	fs := flag.NewFlagSet("webrtc-intercom", flag.ContinueOnError)
	fs.StringVar(&cfg.ListenAddr, "listen", cfg.ListenAddr, "HTTP signaling listen address (non-loopback requires --auth-token)")
	fs.StringVar(&cfg.AuthToken, "auth-token", "", "Bearer token for signaling API (or env WEBRTC_AUTH_TOKEN)")
	fs.StringVar(&cfg.RTSPURL, "rtsp-url", cfg.RTSPURL, "Local rkipc RTSP H.264 stream URL (zero-transcode)")
	fs.StringVar(&cfg.AIWSURL, "ai-ws-url", cfg.AIWSURL, "Local Result Hub v2 WebSocket URL (empty disables AI DataChannel bridge)")
	fs.StringVar(&cfg.CaptureDevice, "alsa-capture", cfg.CaptureDevice, "ALSA capture PCM device (AEC/VQE node)")
	fs.StringVar(&cfg.PlaybackDevice, "alsa-playback", cfg.PlaybackDevice, "ALSA playback PCM device (speaker)")
	fs.IntVar(&cfg.BufferTimeUS, "alsa-buffer-us", cfg.BufferTimeUS, "ALSA buffer-time in microseconds")
	fs.IntVar(&cfg.PeriodTimeUS, "alsa-period-us", cfg.PeriodTimeUS, "ALSA period-time in microseconds")
	fs.BoolVar(&cfg.DisableAudio, "disable-audio", false, "Disable ALSA capture/playback (for host testing without audio hardware)")
	fs.StringVar(&stunCSV, "stun", "", "Comma-separated STUN server URLs (e.g. stun:stun.l.google.com:19302)")
	fs.StringVar(&cfg.TURNURL, "turn", "", "TURN server URL (e.g. turn:turn.example.com:3478?transport=udp)")
	fs.StringVar(&cfg.TURNUsername, "turn-username", "", "TURN username")
	fs.StringVar(&cfg.TURNCredential, "turn-credential", "", "TURN credential (or env WEBRTC_TURN_CREDENTIAL)")
	fs.IntVar(&cfg.MaxPeers, "max-peers", cfg.MaxPeers, "Maximum concurrent WebRTC peer connections (1..16)")
	fs.StringVar(&cfg.WebDir, "web-dir", "", "Optional directory serving debug index.html on GET /")
	fs.IntVar(&cfg.ReadyFD, "ready-fd", -1, "Optional inherited pipe file descriptor for supervisor readiness handshake")

	if err := fs.Parse(args); err != nil {
		return cfg, err
	}

	if cfg.AuthToken == "" {
		cfg.AuthToken = strings.TrimSpace(os.Getenv("WEBRTC_AUTH_TOKEN"))
	}
	if cfg.TURNCredential == "" {
		cfg.TURNCredential = strings.TrimSpace(os.Getenv("WEBRTC_TURN_CREDENTIAL"))
	}
	if stunCSV != "" {
		for _, item := range strings.Split(stunCSV, ",") {
			if s := strings.TrimSpace(item); s != "" {
				cfg.STUNURLs = append(cfg.STUNURLs, s)
			}
		}
	}

	if err := cfg.Validate(); err != nil {
		return cfg, err
	}
	return cfg, nil
}

// IsLoopbackHost reports whether host refers exclusively to loopback.
func IsLoopbackHost(host string) bool {
	h := strings.TrimSpace(host)
	if h == "" {
		return false
	}
	if strings.EqualFold(h, "localhost") {
		return true
	}
	ip := net.ParseIP(h)
	return ip != nil && ip.IsLoopback()
}

// Validate checks security boundaries and hardware/network parameter invariants.
func (c Config) Validate() error {
	host, port, err := net.SplitHostPort(c.ListenAddr)
	if err != nil {
		return fmt.Errorf("invalid --listen %q: %w", c.ListenAddr, err)
	}
	if port == "" {
		return errors.New("invalid --listen: port is required")
	}
	if !IsLoopbackHost(host) && strings.TrimSpace(c.AuthToken) == "" {
		return fmt.Errorf("refusing to bind non-loopback address %q without --auth-token (or WEBRTC_AUTH_TOKEN)", c.ListenAddr)
	}

	if err := validateURLScheme(c.RTSPURL, "rtsp", "rtsps"); err != nil {
		return fmt.Errorf("invalid --rtsp-url: %w", err)
	}
	if c.AIWSURL != "" {
		if err := validateURLScheme(c.AIWSURL, "ws", "wss"); err != nil {
			return fmt.Errorf("invalid --ai-ws-url: %w", err)
		}
	}
	if !c.DisableAudio {
		if err := validateALSADevice(c.CaptureDevice); err != nil {
			return fmt.Errorf("invalid --alsa-capture: %w", err)
		}
		if err := validateALSADevice(c.PlaybackDevice); err != nil {
			return fmt.Errorf("invalid --alsa-playback: %w", err)
		}
		if c.PeriodTimeUS < 1000 || c.BufferTimeUS < c.PeriodTimeUS || c.BufferTimeUS > 500000 {
			return fmt.Errorf("invalid ALSA timing: period=%d buffer=%d (require 1000 <= period <= buffer <= 500000)", c.PeriodTimeUS, c.BufferTimeUS)
		}
	}
	for _, u := range c.STUNURLs {
		if !strings.HasPrefix(u, "stun:") && !strings.HasPrefix(u, "stuns:") {
			return fmt.Errorf("invalid --stun URL %q: must start with stun: or stuns:", u)
		}
	}
	if c.TURNURL != "" && !strings.HasPrefix(c.TURNURL, "turn:") && !strings.HasPrefix(c.TURNURL, "turns:") {
		return fmt.Errorf("invalid --turn URL %q: must start with turn: or turns:", c.TURNURL)
	}
	if c.MaxPeers < 1 || c.MaxPeers > 16 {
		return fmt.Errorf("invalid --max-peers %d: must be in [1, 16]", c.MaxPeers)
	}
	if c.ReadyFD != -1 && c.ReadyFD < 3 {
		return fmt.Errorf("invalid --ready-fd %d: must be -1 or >= 3", c.ReadyFD)
	}
	return nil
}

func validateURLScheme(raw string, allowed ...string) error {
	u, err := url.Parse(raw)
	if err != nil {
		return err
	}
	if u.Host == "" {
		return fmt.Errorf("missing host in %q", raw)
	}
	for _, scheme := range allowed {
		if strings.EqualFold(u.Scheme, scheme) {
			return nil
		}
	}
	return fmt.Errorf("unsupported scheme %q (want %s)", u.Scheme, strings.Join(allowed, "/"))
}

func validateALSADevice(dev string) error {
	if dev == "" {
		return errors.New("device name must not be empty")
	}
	if strings.HasPrefix(dev, "-") {
		return fmt.Errorf("device name %q must not start with '-'", dev)
	}
	if strings.ContainsAny(dev, "\x00\r\n") {
		return errors.New("device name must not contain control characters")
	}
	return nil
}
