package aihub

import (
	"context"
	"encoding/json"
	"log"
	"sync"
	"sync/atomic"
	"time"

	"github.com/gorilla/websocket"
)

const (
	// MaxForwardBytes bounds forwarded DataChannel JSON messages to prevent
	// SCTP head-of-line blocking on oversized frames.
	MaxForwardBytes = 32 * 1024

	defaultSubQueueCap = 32
)

type subscribeRequest struct {
	Type    string   `json:"type"`
	View    string   `json:"view"`
	Sources []string `json:"sources"`
	Types   []string `json:"types"`
}

// hubEnvelope is a defined subset of the Result Hub v2 canonical envelope
// preserving schema_version, zero-valued seq, source identity, stream contract,
// results, events, geometry, and summary while omitting bulky extension/render blobs.
type hubEnvelope struct {
	Schema        string          `json:"schema,omitempty"`
	SchemaVersion int             `json:"schema_version,omitempty"`
	Type          string          `json:"type"`
	ID            string          `json:"id,omitempty"`
	Source        json.RawMessage `json:"source,omitempty"`
	Seq           *int64          `json:"seq,omitempty"`
	Time          json.RawMessage `json:"time,omitempty"`
	Stream        json.RawMessage `json:"stream,omitempty"`
	Results       json.RawMessage `json:"results,omitempty"`
	Events        json.RawMessage `json:"events,omitempty"`
	Geometry      json.RawMessage `json:"geometry,omitempty"`
	Summary       json.RawMessage `json:"summary,omitempty"`
}

// Message wraps a compact JSON payload with its envelope type for message-aware
// eviction (replaceable "frame" vs retained control/event/invalidation messages).
type Message struct {
	Type string
	Data []byte
}

// IsReplaceable reports whether this message can be safely coalesced/dropped under backpressure.
func (m Message) IsReplaceable() bool {
	return m.Type == "frame"
}

// Subscription delivers compact AI messages with message-aware backpressure:
// replaceable "frame" updates are evicted before control/event messages; if control
// messages themselves overflow the bounded queue, the subscription closes with
// Overflowed() == true so the downstream DataChannel disconnects and clears stale overlays.
type Subscription struct {
	mu         sync.Mutex
	queue      []Message
	cap        int
	closed     bool
	overflowed bool
	notify     chan struct{}
	unsub      func()
}

func newSubscription(capacity int) *Subscription {
	if capacity < 1 {
		capacity = defaultSubQueueCap
	}
	return &Subscription{
		queue:  make([]Message, 0, capacity),
		cap:    capacity,
		notify: make(chan struct{}, 1),
	}
}

// Notify returns a channel signaled whenever a message is enqueued or the subscription closes.
func (s *Subscription) Notify() <-chan struct{} {
	return s.notify
}

// Pop removes and returns the next queued message. Returns (Message{}, false, closed)
// when empty; closed == true means no further messages will arrive.
func (s *Subscription) Pop() (msg Message, ok bool, closed bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(s.queue) > 0 {
		msg = s.queue[0]
		copy(s.queue, s.queue[1:])
		s.queue[len(s.queue)-1] = Message{}
		s.queue = s.queue[:len(s.queue)-1]
		return msg, true, false
	}
	return Message{}, false, s.closed
}

// Overflowed reports whether the subscription closed because control messages overflowed capacity.
func (s *Subscription) Overflowed() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.overflowed
}

// Close detaches this subscription from the bridge.
func (s *Subscription) Close() {
	if s.unsub != nil {
		s.unsub()
	} else {
		s.closeInternal(false)
	}
}

func (s *Subscription) signal() {
	select {
	case s.notify <- struct{}{}:
	default:
	}
}

func (s *Subscription) closeInternal(overflowed bool) {
	s.mu.Lock()
	if s.closed {
		s.mu.Unlock()
		return
	}
	s.closed = true
	if overflowed {
		s.overflowed = true
		s.queue = nil
	}
	s.mu.Unlock()
	s.signal()
}

// enqueue applies message-aware eviction under capacity bounds.
// Returns false if control messages overflowed and the subscription was closed.
func (s *Subscription) enqueue(m Message) bool {
	s.mu.Lock()
	if s.closed {
		s.mu.Unlock()
		return false
	}
	if len(s.queue) < s.cap {
		s.queue = append(s.queue, m)
		s.mu.Unlock()
		s.signal()
		return true
	}

	// Queue is full: evict oldest replaceable "frame" message first.
	evictIdx := -1
	for i, existing := range s.queue {
		if existing.IsReplaceable() {
			evictIdx = i
			break
		}
	}
	if evictIdx >= 0 {
		copy(s.queue[evictIdx:], s.queue[evictIdx+1:])
		s.queue[len(s.queue)-1] = m
		s.mu.Unlock()
		s.signal()
		return true
	}

	// Every queued item is a non-replaceable control/event message.
	if m.IsReplaceable() {
		// Drop incoming frame rather than evicting queued control messages.
		s.mu.Unlock()
		return true
	}

	// Control message cannot be preserved within bounded memory: close consumer cleanly.
	s.closed = true
	s.overflowed = true
	s.queue = nil
	s.mu.Unlock()
	s.signal()
	return false
}

// Bridge subscribes to the local Result Hub v2 WebSocket and forwards compact
// detection/event/status JSON payloads to registered WebRTC DataChannel peers.
type Bridge struct {
	wsURL      string
	retryDelay time.Duration
	subCap     int

	mu      sync.Mutex
	nextID  uint64
	subs    map[uint64]*Subscription
	started bool
	closed  bool
	cancel  context.CancelFunc

	connected atomic.Bool
	wg        sync.WaitGroup
}

// NewBridge creates a Result Hub v2 WebSocket bridge. If wsURL is empty, Start is a no-op.
func NewBridge(wsURL string) *Bridge {
	return &Bridge{
		wsURL:      wsURL,
		retryDelay: 500 * time.Millisecond,
		subCap:     defaultSubQueueCap,
		subs:       make(map[uint64]*Subscription),
	}
}

// Connected reports whether the upstream Result Hub WebSocket is connected.
func (b *Bridge) Connected() bool {
	return b.connected.Load()
}

// Start runs the reconnecting WebSocket subscriber loop once until ctx is canceled or Close is called.
func (b *Bridge) Start(ctx context.Context) {
	if b.wsURL == "" {
		return
	}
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

// Close cancels the upstream connection, closes subscriber queues, and waits for exit.
func (b *Bridge) Close() {
	b.mu.Lock()
	if b.closed {
		b.mu.Unlock()
		b.wg.Wait()
		return
	}
	b.closed = true
	cancel := b.cancel
	for id, sub := range b.subs {
		sub.closeInternal(false)
		delete(b.subs, id)
	}
	b.mu.Unlock()

	if cancel != nil {
		cancel()
	}
	b.wg.Wait()
}

// Subscribe attaches a DataChannel consumer with message-aware bounded buffering.
func (b *Bridge) Subscribe() *Subscription {
	b.mu.Lock()
	if b.closed {
		b.mu.Unlock()
		sub := newSubscription(b.subCap)
		sub.closeInternal(false)
		return sub
	}
	b.nextID++
	id := b.nextID
	sub := newSubscription(b.subCap)
	var once sync.Once
	sub.unsub = func() {
		once.Do(func() {
			b.mu.Lock()
			delete(b.subs, id)
			b.mu.Unlock()
			sub.closeInternal(false)
		})
	}
	b.subs[id] = sub
	b.mu.Unlock()
	return sub
}

// Broadcast pushes a pre-encoded JSON message to all subscribers without blocking.
func (b *Bridge) Broadcast(msg []byte) {
	if len(msg) == 0 || len(msg) > MaxForwardBytes {
		return
	}
	b.broadcastMessage(Message{Type: extractType(msg), Data: msg})
}

func (b *Bridge) broadcastMessage(m Message) {
	if len(m.Data) == 0 || len(m.Data) > MaxForwardBytes {
		return
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	for id, sub := range b.subs {
		if !sub.enqueue(m) {
			delete(b.subs, id)
		}
	}
}

func (b *Bridge) runLoop(ctx context.Context) {
	backoff := b.retryDelay
	for {
		if ctx.Err() != nil {
			return
		}
		err := b.connectOnce(ctx)
		b.connected.Store(false)
		if ctx.Err() != nil {
			return
		}
		log.Printf("[aihub] WebSocket %s closed (%v); reconnecting in %s", b.wsURL, err, backoff)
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

func (b *Bridge) connectOnce(ctx context.Context) error {
	dialer := websocket.Dialer{
		HandshakeTimeout: 5 * time.Second,
	}
	conn, _, err := dialer.DialContext(ctx, b.wsURL, nil)
	if err != nil {
		return err
	}
	conn.SetReadLimit(256 * 1024)

	stopClose := make(chan struct{})
	go func() {
		select {
		case <-ctx.Done():
			_ = conn.Close()
		case <-stopClose:
		}
	}()
	defer func() {
		close(stopClose)
		_ = conn.Close()
	}()

	sub := subscribeRequest{
		Type:    "subscribe",
		View:    "raw",
		Sources: []string{"*"},
		Types:   []string{"frame", "event", "status"},
	}
	_ = conn.SetWriteDeadline(time.Now().Add(5 * time.Second))
	if err := conn.WriteJSON(sub); err != nil {
		return err
	}
	_ = conn.SetWriteDeadline(time.Time{})

	b.connected.Store(true)
	log.Printf("[aihub] subscribed to Result Hub v2 at %s", b.wsURL)

	for {
		msgType, raw, err := conn.ReadMessage()
		if err != nil {
			return err
		}
		if msgType != websocket.TextMessage {
			continue
		}
		if msg, ok := CompactEnvelope(raw); ok {
			b.broadcastMessage(msg)
		}
	}
}

// CompactEnvelope filters Result Hub v2 messages to frame/event/status/source_invalidated
// envelopes, preserving schema_version and zero-valued seq while stripping bulky fields.
func CompactEnvelope(raw []byte) (Message, bool) {
	var env hubEnvelope
	if err := json.Unmarshal(raw, &env); err != nil {
		return Message{}, false
	}
	switch env.Type {
	case "frame", "event", "status", "source_invalidated":
	default:
		return Message{}, false
	}
	out, err := json.Marshal(env)
	if err != nil || len(out) > MaxForwardBytes {
		return Message{}, false
	}
	return Message{Type: env.Type, Data: out}, true
}

func extractType(raw []byte) string {
	var probe struct {
		Type string `json:"type"`
	}
	if err := json.Unmarshal(raw, &probe); err != nil {
		return ""
	}
	return probe.Type
}
