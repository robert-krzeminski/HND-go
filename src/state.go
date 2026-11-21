package main

import (
	"encoding/json"
	"fmt"
	"sync"
	"time"
)

// Telemetry is one decoded accelerometer packet. Fields mirror the ones the
// python client exposes, with gravity as the pi-side angle atan2(b2, b4).
type Telemetry struct {
	AX      int     `json:"ax"`
	AY      int     `json:"ay"`
	AZ      int     `json:"az"`
	Angle   int     `json:"angle"`   // device field, raw signed int16
	Degrees float64 `json:"degrees"` // device field scaled by 360/256
	Gravity float64 `json:"gravity"` // atan2(b2, b4) in degrees
	Seq     uint64  `json:"seq"`
}

// Status is the periodic health snapshot pushed to the ui.
type Status struct {
	Connected bool    `json:"connected"`
	Stalled   bool    `json:"stalled"`
	FPS       float64 `json:"fps"`
	Frames    uint64  `json:"frames"`
	VideoAge  float64 `json:"videoAge"`
	Uptime    float64 `json:"uptime"`
	Viewers   int     `json:"viewers"`
	VideoPkts uint64  `json:"videoPkts"`
	TelePkts  uint64  `json:"telePkts"`
	Drops     uint64  `json:"drops"`
}

// Frame is a complete reassembled jpeg plus its sequence number.
type Frame struct {
	Seq  uint64
	JPEG []byte
}

// State is the single shared model: latest media, latest telemetry, device
// info and the subscriber fan-out for the browser.
type State struct {
	mu sync.Mutex

	start time.Time

	info    map[string]string
	infoRaw []byte

	connected  bool
	lastVideo  time.Time
	lastTel    time.Time
	frames     uint64
	frameTimes []time.Time

	latest    []byte
	latestSeq uint64

	videoPkts uint64
	telePkts  uint64
	drops     uint64

	tel Telemetry

	sseSubs map[chan string]struct{}
	frmSubs map[chan Frame]struct{}
}

func NewState() *State {
	return &State{
		start:   time.Now(),
		info:    map[string]string{},
		sseSubs: map[chan string]struct{}{},
		frmSubs: map[chan Frame]struct{}{},
		latest:  nil,
	}
}

// ---- device info -------------------------------------------------------

func (s *State) SetInfo(raw []byte, info map[string]string) {
	s.mu.Lock()
	s.info = info
	s.infoRaw = raw
	s.mu.Unlock()

	if j, err := json.Marshal(info); err == nil {
		s.publish("info", j)
	}
}

func (s *State) Info() (map[string]string, []byte) {
	s.mu.Lock()
	defer s.mu.Unlock()
	cp := make(map[string]string, len(s.info))
	for k, v := range s.info {
		cp[k] = v
	}
	return cp, append([]byte(nil), s.infoRaw...)
}

// ---- media -------------------------------------------------------------

// PutFrame stores a reassembled jpeg, advances the sequence and wakes every
// frame subscriber. Slow subscribers lose frames rather than blocking.
func (s *State) PutFrame(jpeg []byte) {
	s.mu.Lock()
	s.latest = jpeg
	s.latestSeq++
	s.frames++
	now := time.Now()
	s.frameTimes = append(s.frameTimes, now)
	if len(s.frameTimes) > 64 {
		s.frameTimes = s.frameTimes[len(s.frameTimes)-64:]
	}
	s.lastVideo = now
	s.connected = true
	f := Frame{Seq: s.latestSeq, JPEG: jpeg}

	// fan out while holding the lock: every send is non-blocking, and
	// subscribers are removed under the same lock, so nothing can race a
	// close. A slow viewer loses the oldest queued frame, never the stream.
	for ch := range s.frmSubs {
		select {
		case ch <- f:
		default:
			select {
			case <-ch:
			default:
			}
			select {
			case ch <- f:
			default:
			}
		}
	}
	s.mu.Unlock()
}

func (s *State) Snapshot() ([]byte, uint64) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]byte(nil), s.latest...), s.latestSeq
}

func (s *State) PutTelemetry(t Telemetry) {
	s.mu.Lock()
	t.Seq = s.tel.Seq + 1
	s.tel = t
	s.lastTel = time.Now()
	s.mu.Unlock()

	if j, err := json.Marshal(t); err == nil {
		s.publish("telemetry", j)
	}
}

func (s *State) Status() Status {
	s.mu.Lock()
	defer s.mu.Unlock()

	st := Status{
		Connected: s.connected,
		FPS:       s.fpsLocked(),
		Frames:    s.frames,
		Uptime:    time.Since(s.start).Seconds(),
		Viewers:   len(s.frmSubs),
		VideoPkts: s.videoPkts,
		TelePkts:  s.telePkts,
		Drops:     s.drops,
	}
	if !s.lastVideo.IsZero() {
		st.VideoAge = time.Since(s.lastVideo).Seconds()
	}
	st.Stalled = s.connected && st.VideoAge > stallSeconds
	return st
}

func (s *State) fpsLocked() float64 {
	n := len(s.frameTimes)
	if n < 2 {
		return 0
	}
	span := s.frameTimes[n-1].Sub(s.frameTimes[0]).Seconds()
	if span <= 0 {
		return 0
	}
	return float64(n-1) / span
}

// NoteVideoPacket counts raw datagrams, so "nothing arriving" can be told
// apart from "arriving but not reassembling".
func (s *State) NoteVideoPacket() {
	s.mu.Lock()
	s.videoPkts++
	s.mu.Unlock()
}

func (s *State) NoteTelemetryPacket() {
	s.mu.Lock()
	s.telePkts++
	s.mu.Unlock()
}

func (s *State) NoteDrop() {
	s.mu.Lock()
	s.drops++
	s.mu.Unlock()
}

func (s *State) Connected() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.connected
}

func (s *State) SetConnected(v bool) {
	s.mu.Lock()
	s.connected = v
	s.mu.Unlock()
}

// MarkStalled drops the "connected" flag so the handshake loop re-requests.
func (s *State) MarkStalled() {
	s.mu.Lock()
	s.connected = false
	s.mu.Unlock()
}

// ---- subscribers -------------------------------------------------------

func (s *State) SubFrames() chan Frame {
	ch := make(chan Frame, 2)
	s.mu.Lock()
	s.frmSubs[ch] = struct{}{}
	s.mu.Unlock()
	return ch
}

func (s *State) UnsubFrames(ch chan Frame) {
	s.mu.Lock()
	if _, ok := s.frmSubs[ch]; ok {
		delete(s.frmSubs, ch)
		close(ch)
	}
	s.mu.Unlock()
}

func (s *State) SubEvents() chan string {
	ch := make(chan string, 128)
	s.mu.Lock()
	s.sseSubs[ch] = struct{}{}
	s.mu.Unlock()
	return ch
}

func (s *State) UnsubEvents(ch chan string) {
	s.mu.Lock()
	if _, ok := s.sseSubs[ch]; ok {
		delete(s.sseSubs, ch)
		close(ch)
	}
	s.mu.Unlock()
}

// publish formats a server-sent event and fans it out, dropping for any
// subscriber whose buffer is full.
func (s *State) publish(name string, payload []byte) {
	msg := fmt.Sprintf("event: %s\ndata: %s\n\n", name, payload)

	s.mu.Lock()
	defer s.mu.Unlock()
	for ch := range s.sseSubs {
		select {
		case ch <- msg:
		default:
		}
	}
}

// PublishStatus is called by the status ticker.
func (s *State) PublishStatus() Status {
	st := s.Status()
	if j, err := json.Marshal(st); err == nil {
		s.publish("status", j)
	}
	return st
}
