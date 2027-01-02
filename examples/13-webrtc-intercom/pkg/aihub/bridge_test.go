package aihub

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

func popWithTimeout(t *testing.T, sub *Subscription, timeout time.Duration) Message {
	t.Helper()
	deadline := time.After(timeout)
	for {
		if msg, ok, closed := sub.Pop(); ok {
			return msg
		} else if closed {
			t.Fatal("subscription closed unexpectedly while waiting for message")
		}
		select {
		case <-sub.Notify():
		case <-deadline:
			t.Fatal("timed out waiting for message")
		}
	}
}

func TestBridgeSubscribeForwardSchemaVersionZeroSeqAndReconnect(t *testing.T) {
	upgrader := websocket.Upgrader{CheckOrigin: func(r *http.Request) bool { return true }}
	var conns atomic.Int32

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		c, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer c.Close()

		n := conns.Add(1)
		var req map[string]any
		if err := c.ReadJSON(&req); err != nil {
			return
		}
		if req["type"] != "subscribe" {
			t.Errorf("expected subscribe message, got %v", req)
		}

		seq := n - 1
		_ = c.WriteMessage(websocket.TextMessage, []byte(`{"type":"hello","schema_version":2}`))
		_ = c.WriteMessage(websocket.TextMessage, []byte(fmt.Sprintf(
			`{"schema":"recamera.ai.result","schema_version":2,"type":"frame","seq":%d,"source":{"id":"fall-detection","instance":"inst1","generation":2},"results":[{"cls_name":"fall","score":0.94,"box":[10,20,100,200]}],"extensions":{"huge_debug":"strip_me"}}`,
			seq,
		)))

		if n == 1 {
			return
		}
		for {
			if _, _, err := c.ReadMessage(); err != nil {
				return
			}
		}
	}))
	defer srv.Close()

	wsURL := "ws" + strings.TrimPrefix(srv.URL, "http") + "/ws/ai/results/v2"
	bridge := NewBridge(wsURL)
	bridge.retryDelay = 20 * time.Millisecond

	sub := bridge.Subscribe()
	defer sub.Close()

	bridge.Start(context.Background())
	bridge.Start(context.Background()) // idempotent
	defer bridge.Close()

	for wantSeq := 0; wantSeq <= 1; wantSeq++ {
		msg := popWithTimeout(t, sub, 2*time.Second)
		var parsed map[string]any
		if err := json.Unmarshal(msg.Data, &parsed); err != nil {
			t.Fatalf("invalid JSON forwarded: %v", err)
		}
		if parsed["type"] != "frame" || msg.Type != "frame" {
			t.Fatalf("expected type=frame, got %v", parsed["type"])
		}
		if int(parsed["schema_version"].(float64)) != 2 {
			t.Fatalf("expected schema_version=2 preserved, got %v", parsed["schema_version"])
		}
		seqVal, hasSeq := parsed["seq"]
		if !hasSeq || int(seqVal.(float64)) != wantSeq {
			t.Fatalf("expected seq=%d preserved, got has=%v val=%v", wantSeq, hasSeq, seqVal)
		}
		if _, hasExt := parsed["extensions"]; hasExt {
			t.Fatal("expected extensions field to be stripped in compact envelope")
		}
	}
}

func TestBridgeQueuePreservesControlOverFramesAndClosesOnControlOverflow(t *testing.T) {
	bridge := NewBridge("")
	bridge.subCap = 3
	defer bridge.Close()

	sub := bridge.Subscribe()
	defer sub.Close()

	// Fill with control + frames, then flood with frames: control messages must NEVER be evicted.
	bridge.Broadcast([]byte(`{"type":"source_invalidated","seq":1}`))
	bridge.Broadcast([]byte(`{"type":"frame","seq":2}`))
	bridge.Broadcast([]byte(`{"type":"event","seq":3}`))
	bridge.Broadcast([]byte(`{"type":"frame","seq":4}`))
	bridge.Broadcast([]byte(`{"type":"frame","seq":5}`))

	var gotTypes []string
	for {
		msg, ok, _ := sub.Pop()
		if !ok {
			break
		}
		gotTypes = append(gotTypes, msg.Type)
	}
	if len(gotTypes) != 3 || gotTypes[0] != "source_invalidated" || gotTypes[1] != "event" || gotTypes[2] != "frame" {
		t.Fatalf("expected [source_invalidated event frame] preserved under frame flood, got %v", gotTypes)
	}

	// If control messages themselves overflow bounded capacity, subscription must close with Overflowed()==true.
	bridge.Broadcast([]byte(`{"type":"event","seq":10}`))
	bridge.Broadcast([]byte(`{"type":"event","seq":11}`))
	bridge.Broadcast([]byte(`{"type":"source_invalidated","seq":12}`))
	bridge.Broadcast([]byte(`{"type":"event","seq":13}`)) // exceeds cap=3 of control messages

	_, ok, closed := sub.Pop()
	if ok || !closed || !sub.Overflowed() {
		t.Fatalf("expected overflowed closed subscription, ok=%v closed=%v overflowed=%v", ok, closed, sub.Overflowed())
	}
}
