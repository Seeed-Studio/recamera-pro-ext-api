package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/aihub"
	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/audio"
	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/config"
	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/rtc"
	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/signaling"
	"github.com/Seeed-Studio/recamera-pro-ext-api/examples/webrtc-intercom/pkg/video"
)

func main() {
	log.SetFlags(log.LstdFlags | log.Lmicroseconds)
	if err := run(os.Args[1:]); err != nil {
		log.Printf("[main] fatal: %v", err)
		os.Exit(1)
	}
}

func run(args []string) error {
	cfg, err := config.ParseFlags(args)
	if err != nil {
		return fmt.Errorf("configuration error: %w", err)
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	ln, err := net.Listen("tcp", cfg.ListenAddr)
	if err != nil {
		return fmt.Errorf("listen %s: %w", cfg.ListenAddr, err)
	}

	vid := video.NewBroadcaster(cfg.RTSPURL)
	vid.Start(ctx)
	defer vid.Close()

	capMgr := audio.NewCapture(cfg.CaptureDevice, cfg.BufferTimeUS, cfg.PeriodTimeUS, cfg.DisableAudio)
	capMgr.Start(ctx)
	defer capMgr.Close()

	spk := audio.NewSpeaker(cfg.PlaybackDevice, cfg.BufferTimeUS, cfg.PeriodTimeUS, cfg.DisableAudio)
	defer spk.Close()

	hub := aihub.NewBridge(cfg.AIWSURL)
	hub.Start(ctx)
	defer hub.Close()

	mgr, err := rtc.NewManager(cfg, vid, capMgr, spk, hub)
	if err != nil {
		_ = ln.Close()
		return fmt.Errorf("initialize WebRTC manager: %w", err)
	}
	defer mgr.CloseAll()

	handler := signaling.NewServer(cfg.AuthToken, cfg.WebDir, mgr, signaling.HealthProvider{
		RTSPConnected:       vid.Connected,
		AIHubConnected:      hub.Connected,
		SpeakerOwner:        spk.Owner,
		PlaybackUnavailable: spk.PlaybackUnavailable,
	})

	httpSrv := &http.Server{
		Handler:           handler,
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       15 * time.Second,
		WriteTimeout:      20 * time.Second,
		IdleTimeout:       60 * time.Second,
		BaseContext:       func(net.Listener) context.Context { return ctx },
	}

	errCh := make(chan error, 1)
	go func() {
		log.Printf("[main] WebRTC intercom signaling listening on http://%s (rtsp=%s ai_ws=%s audio_disabled=%v)",
			ln.Addr().String(), cfg.RTSPURL, cfg.AIWSURL, cfg.DisableAudio)
		if serveErr := httpSrv.Serve(ln); serveErr != nil && !errors.Is(serveErr, http.ErrServerClosed) {
			errCh <- serveErr
		}
		close(errCh)
	}()

	if cfg.ReadyFD >= 3 {
		if err := signalReadyFD(cfg.ReadyFD, ln.Addr().String()); err != nil {
			stop()
			_ = httpSrv.Close()
			return fmt.Errorf("signal ready-fd: %w", err)
		}
	}

	var runErr error
	select {
	case <-ctx.Done():
		log.Printf("[main] shutdown signal received; closing peers and media pipelines")
	case serveErr := <-errCh:
		if serveErr != nil {
			runErr = fmt.Errorf("HTTP server error: %w", serveErr)
		}
	}

	// Cancel in-flight offer contexts promptly and bound HTTP shutdown to 2 s
	// so deferred peer/media cleanup finishes well within the 10 s manifest grace window.
	stop()
	shutdownCtx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	_ = httpSrv.Shutdown(shutdownCtx)
	return runErr
}

func signalReadyFD(fd int, boundAddr string) error {
	f := os.NewFile(uintptr(fd), "ready-fd")
	if f == nil {
		return fmt.Errorf("invalid fd %d", fd)
	}
	defer f.Close()
	payload, err := json.Marshal(map[string]any{
		"pid":  os.Getpid(),
		"addr": boundAddr,
	})
	if err != nil {
		return err
	}
	_, err = f.Write(append(payload, '\n'))
	return err
}
