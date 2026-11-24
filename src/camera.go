package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log"
	"math"
	"net"
	"syscall"
	"time"
)

const (
	handshakeInterval = 500 * time.Millisecond
	requestInterval   = 3 * time.Second
	stallSeconds      = 12.0
	statusInterval    = time.Second
)

// Camera owns the three udp sockets and the protocol state machine.
type Camera struct {
	cam       *net.UDPAddr
	control   *net.UDPConn
	video     *net.UDPConn
	telemetry *net.UDPConn
	state     *State
	verbose   bool
	kick      chan struct{}

	// requests are idempotent on the camera, but firing them on every
	// handshake reply would be a datagram storm: throttle them here
	lastRequest time.Time
}

// NewCamera binds the fixed ports. Only one process per host can do this.
func NewCamera(camIP string, st *State, verbose bool) (*Camera, error) {
	ip := net.ParseIP(camIP)
	if ip == nil {
		return nil, fmt.Errorf("bad camera ip %q", camIP)
	}

	control, err := listenUDP(portControl)
	if err != nil {
		return nil, fmt.Errorf("bind udp/%d: %w", portControl, err)
	}
	video, err := listenUDP(portVideo)
	if err != nil {
		control.Close()
		return nil, fmt.Errorf("bind udp/%d: %w", portVideo, err)
	}
	tel, err := listenUDP(portTelemetry)
	if err != nil {
		control.Close()
		video.Close()
		return nil, fmt.Errorf("bind udp/%d: %w", portTelemetry, err)
	}

	return &Camera{
		cam:       &net.UDPAddr{IP: ip, Port: portControl},
		control:   control,
		video:     video,
		telemetry: tel,
		state:     st,
		verbose:   verbose,
		kick:      make(chan struct{}, 1),
	}, nil
}

// listenUDP binds 0.0.0.0:port with a large receive buffer and broadcast
// permission, which the handshake needs.
func listenUDP(port int) (*net.UDPConn, error) {
	lc := net.ListenConfig{
		Control: func(network, address string, rc syscall.RawConn) error {
			var serr error
			if err := rc.Control(func(fd uintptr) { serr = setSockOpts(fd) }); err != nil {
				return err
			}
			return serr
		},
	}
	pc, err := lc.ListenPacket(context.Background(), "udp4", fmt.Sprintf("0.0.0.0:%d", port))
	if err != nil {
		return nil, err
	}
	return pc.(*net.UDPConn), nil
}

func (c *Camera) Close() {
	c.control.Close()
	c.video.Close()
	c.telemetry.Close()
}

func (c *Camera) logf(format string, args ...any) {
	if c.verbose {
		log.Printf(format, args...)
	}
}

func (c *Camera) target(port int) *net.UDPAddr {
	return &net.UDPAddr{IP: c.cam.IP, Port: port}
}

// Run starts every protocol goroutine and returns when ctx is cancelled.
func (c *Camera) Run(ctx context.Context) {
	go c.controlLoop(ctx)
	go c.readControl(ctx)
	go c.mediaLoop(ctx)
	go c.readVideo(ctx)
	go c.readTelemetry(ctx)
	go c.statusLoop(ctx)
	<-ctx.Done()
	c.Close()
}

// controlLoop broadcasts the handshake twice a second forever: it doubles as
// presence detection, so a camera that is power cycled comes back by itself.
func (c *Camera) controlLoop(ctx context.Context) {
	t := time.NewTicker(handshakeInterval)
	defer t.Stop()
	c.sendHandshake()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			c.sendHandshake()
		}
	}
}

func (c *Camera) sendHandshake() {
	bcast := &net.UDPAddr{IP: net.IPv4bcast, Port: portControl}
	_, _ = c.control.WriteToUDP(handshakeRequest, bcast)
	_, _ = c.control.WriteToUDP(handshakeRequest, c.target(portControl))
}

// readControl consumes the device-info reply. Any payload longer than 100
// bytes is accepted as "camera present".
func (c *Camera) readControl(ctx context.Context) {
	buf := make([]byte, maxDatagram)
	for {
		n, _, err := c.control.ReadFromUDP(buf)
		if err != nil {
			if ctx.Err() != nil {
				return
			}
			continue
		}
		if n <= 100 || buf[0] != '{' {
			continue
		}
		c.acceptInfo(buf[:n])
	}
}

func (c *Camera) acceptInfo(raw []byte) {
	var anyMap map[string]any
	if err := json.Unmarshal(raw, &anyMap); err != nil {
		return
	}
	info := make(map[string]string, len(anyMap))
	for k, v := range anyMap {
		if s, ok := v.(string); ok {
			info[k] = s
		} else {
			info[k] = fmt.Sprint(v)
		}
	}

	_, prev := c.state.Info()
	first := len(prev) == 0
	var changed bool
	if !first {
		var a, b map[string]string
		if json.Unmarshal(prev, &a) == nil && json.Unmarshal(raw, &b) == nil {
			changed = !equalMaps(a, b)
		}
	}

	c.state.SetConnected(true)
	if first || changed {
		c.state.SetInfo(append([]byte(nil), raw...), info)
		c.logf("camera present: %s %s hw %s fw %s", info["brand"], info["model"], info["hardware"], info["firmware"])
	}

	select {
	case c.kick <- struct{}{}:
	default:
	}
}

func equalMaps(a, b map[string]string) bool {
	if len(a) != len(b) {
		return false
	}
	for k, v := range a {
		if b[k] != v {
			return false
		}
	}
	return true
}

// mediaLoop asks for both streams on every reply and refreshes them every
// three seconds, because a single request only yields a ~7 s burst.
func (c *Camera) mediaLoop(ctx context.Context) {
	t := time.NewTicker(requestInterval)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-c.kick:
		case <-t.C:
		}
		c.requestStreams()
	}
}

func (c *Camera) requestStreams() {
	if !c.state.Connected() {
		return
	}
	if time.Since(c.lastRequest) < requestInterval {
		return
	}
	c.lastRequest = time.Now()
	_, _ = c.video.WriteToUDP(videoRequest, c.target(portVideo))
	_, _ = c.telemetry.WriteToUDP(telemetryRequest, c.target(portTelemetry))
	c.logf("requested video + telemetry")
}

// readVideo reassembles jpeg fragments: a new frame starts at fragment index
// 0 and ends when bit0 of the flags byte is set.
func (c *Camera) readVideo(ctx context.Context) {
	buf := make([]byte, maxDatagram)
	var acc []byte
	expect := 0  // next fragment index expected in this frame (int)
	bad := false // a fragment is missing, so the jpeg would come out torn
	for {
		n, _, err := c.video.ReadFromUDP(buf)
		if err != nil {
			if ctx.Err() != nil {
				return
			}
			continue
		}
		c.state.NoteVideoPacket()
		if n <= fragHeaderLen {
			continue
		}
		flags := buf[1]
		idx := buf[2]
		payload := buf[fragHeaderLen:n]

		// The first fragment of a frame carries index 1 (not 0, despite the
		// 0-based wording in the spec), so a low index always restarts the
		// buffer. Radio loss is real: roughly 1 frame in 45 arrives with a
		// fragment missing, and such a frame still starts with SOI and ends
		// with EOI, so it would decode into a torn image. Track the exact
		// index and discard the whole frame instead.
		switch {
		case idx <= 1:
			acc = append(acc[:0], payload...)
			expect = 2
			bad = false
		case int(idx) == expect && !bad:
			acc = append(acc, payload...)
			expect++
		default:
			bad = true
		}

		if len(acc) > 4<<20 {
			acc = nil
			continue
		}

		if flags&fragLastBit != 0 {
			if jpeg, ok := trimJPEG(acc); ok && !bad {
				c.state.PutFrame(jpeg)
			} else {
				c.state.NoteDrop()
				if c.verbose {
					reason := "gap"
					if !ok {
						reason = "no-eoi"
						if acc == nil {
							reason = "mid-join"
						}
					}
					log.Printf("drop (%s) frags=%d len=%d idx=%d", reason, expect-1, len(acc), idx)
				}
			}
			acc = nil
			expect = 0
			bad = false
		}
	}
}

// trimJPEG returns the jpeg proper. The camera appends five bytes after the
// end marker: 00 then a little-endian u32 holding the jpeg length, so the last
// fragment never ends with ff d9.
func trimJPEG(b []byte) ([]byte, bool) {
	if len(b) < 4 || b[0] != jpegSOI0 || b[1] != jpegSOI1 {
		return nil, false
	}
	end := bytes.LastIndex(b, []byte{jpegEOI0, jpegEOI1})
	if end < 2 {
		return nil, false
	}
	return append([]byte(nil), b[:end+2]...), true
}

// readTelemetry decodes the 24-byte accelerometer packet.
func (c *Camera) readTelemetry(ctx context.Context) {
	buf := make([]byte, maxDatagram)
	for {
		n, _, err := c.telemetry.ReadFromUDP(buf)
		if err != nil {
			if ctx.Err() != nil {
				return
			}
			continue
		}
		c.state.NoteTelemetryPacket()
		if n < telemetryLen {
			continue
		}
		b := buf[:n]
		ax := int(int8(b[0]))
		ay := int(int8(b[2]))
		az := int(int8(b[4]))
		raw := int(int16(b[18])<<8 | int16(b[19]))

		c.state.PutTelemetry(Telemetry{
			AX:      ax,
			AY:      ay,
			AZ:      az,
			Angle:   raw,
			Degrees: float64(raw) * anglePerLSB,
			Gravity: math.Atan2(float64(ay), float64(az)) * 180 / math.Pi,
		})
	}
}

// statusLoop publishes the health snapshot and turns a silent stream back into
// "not connected" so the handshake restarts it.
func (c *Camera) statusLoop(ctx context.Context) {
	t := time.NewTicker(statusInterval)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			st := c.state.PublishStatus()
			if st.Stalled {
				c.logf("video stalled (%.1fs), re-handshaking", st.VideoAge)
				c.state.MarkStalled()
				c.sendHandshake()
			}
		}
	}
}
