package main

// Protocol constants recovered from over-the-air capture.
// See ../HND-CAM-COM.spec for the full description.

const (
	portControl   = 46526 // handshake request / device-info reply
	portVideo     = 44506 // video request out, MJPEG fragments in
	portTelemetry = 52219 // telemetry request out, accelerometer packets in

	maxDatagram = 2048 // larger than any observed frame fragment
)

var (
	handshakeRequest = []byte{0x66, 0x30, 0x01, 0x01}
	videoRequest     = []byte{0x20, 0x36}
	telemetryRequest = []byte{0x86, 0x06, 0x01}
)

// Fragment header: [counter u8][flags u8][frag index u8][0x04]
const (
	fragHeaderLen = 4
	fragLastBit   = 0x01
)

const (
	jpegSOI0 = 0xff
	jpegSOI1 = 0xd8
	jpegEOI0 = 0xff
	jpegEOI1 = 0xd9
)

// telemetryLen is the payload length of one accelerometer packet.
const telemetryLen = 24

// anglePerLSB converts the device's own rotation field to degrees.
const anglePerLSB = 360.0 / 256.0
