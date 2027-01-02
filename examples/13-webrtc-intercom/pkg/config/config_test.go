package config

import "testing"

func TestDefaultConfigValid(t *testing.T) {
	cfg := Default()
	if err := cfg.Validate(); err != nil {
		t.Fatalf("Default() should be valid, got: %v", err)
	}
	if cfg.ListenAddr != "127.0.0.1:8095" {
		t.Fatalf("expected loopback default, got %q", cfg.ListenAddr)
	}
}

func TestNonLoopbackRequiresAuthToken(t *testing.T) {
	cases := []struct {
		addr  string
		token string
		ok    bool
	}{
		{"127.0.0.1:8095", "", true},
		{"[::1]:8095", "", true},
		{"localhost:8095", "", true},
		{"0.0.0.0:8095", "", false},
		{":8095", "", false},
		{"192.168.1.50:8095", "", false},
		{"0.0.0.0:8095", "secret-token", true},
		{":8095", "secret-token", true},
	}

	for _, tc := range cases {
		cfg := Default()
		cfg.ListenAddr = tc.addr
		cfg.AuthToken = tc.token
		err := cfg.Validate()
		if tc.ok && err != nil {
			t.Errorf("addr=%q token=%q: unexpected error: %v", tc.addr, tc.token, err)
		}
		if !tc.ok && err == nil {
			t.Errorf("addr=%q token=%q: expected validation error, got nil", tc.addr, tc.token)
		}
	}
}

func TestParseFlagsEnvSecretsAndEmptyAIURL(t *testing.T) {
	t.Setenv("WEBRTC_AUTH_TOKEN", "env-token")
	t.Setenv("WEBRTC_TURN_CREDENTIAL", "env-cred")

	cfg, err := ParseFlags([]string{
		"--listen", "0.0.0.0:8095",
		"--ai-ws-url", "",
		"--stun", "stun:stun.example.com:3478, stun:stun2.example.com:3478",
		"--turn", "turn:turn.example.com:3478?transport=udp",
		"--turn-username", "cam01",
		"--ready-fd", "5",
	})
	if err != nil {
		t.Fatalf("ParseFlags failed: %v", err)
	}
	if cfg.AuthToken != "env-token" || cfg.TURNCredential != "env-cred" {
		t.Fatalf("expected env secrets to populate config")
	}
	if cfg.AIWSURL != "" {
		t.Fatalf("expected empty AIWSURL, got %q", cfg.AIWSURL)
	}
	if cfg.ReadyFD != 5 {
		t.Fatalf("expected ReadyFD=5, got %d", cfg.ReadyFD)
	}
	if len(cfg.STUNURLs) != 2 {
		t.Fatalf("expected 2 STUN URLs, got %v", cfg.STUNURLs)
	}
}

func TestRejectFlagInjectionInALSADeviceAndBadReadyFD(t *testing.T) {
	cfg := Default()
	cfg.CaptureDevice = "--exec=evil"
	if err := cfg.Validate(); err == nil {
		t.Fatal("expected leading '-' in ALSA device to fail validation")
	}

	cfg2 := Default()
	cfg2.ReadyFD = 1
	if err := cfg2.Validate(); err == nil {
		t.Fatal("expected ready-fd < 3 to fail validation")
	}
}
