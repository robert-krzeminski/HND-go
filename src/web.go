package main

import (
	"embed"
	"encoding/binary"
	"encoding/json"
	"io"
	"io/fs"
	"net/http"
	"time"
)

//go:embed all:ui/dist
var uiDist embed.FS

// newMux wires the browser API and the static ui.
func newMux(st *State, ui fs.FS) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/api/stream", streamHandler(st))
	mux.HandleFunc("/api/events", eventsHandler(st))
	mux.HandleFunc("/api/status", statusHandler(st))
	mux.HandleFunc("/api/info", infoHandler(st))
	mux.HandleFunc("/api/snapshot.jpg", snapshotHandler(st))

	files := http.FileServer(http.FS(ui))
	mux.Handle("/", noCache(files))
	return mux
}

func noCache(h http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store, must-revalidate")
		h.ServeHTTP(w, r)
	})
}

// streamHandler pushes length-prefixed jpegs:
//
//	[u32 big-endian length][u64 sequence][jpeg bytes]
//
// The ui reads them with fetch + ReadableStream and drops everything but the
// newest frame, so a slow tab never builds a backlog.
func streamHandler(st *State) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		flusher, ok := w.(http.Flusher)
		if !ok {
			http.Error(w, "streaming unsupported", http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "application/octet-stream")
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.WriteHeader(http.StatusOK)
		flusher.Flush()

		ch := st.SubFrames()
		defer st.UnsubFrames(ch)

		hdr := make([]byte, 12)
		for {
			select {
			case <-r.Context().Done():
				return
			case f, ok := <-ch:
				if !ok {
					return
				}
				binary.BigEndian.PutUint32(hdr[0:4], uint32(len(f.JPEG)))
				binary.BigEndian.PutUint64(hdr[4:12], f.Seq)
				if _, err := w.Write(hdr); err != nil {
					return
				}
				if _, err := w.Write(f.JPEG); err != nil {
					return
				}
				flusher.Flush()
			}
		}
	}
}

// eventsHandler is the server-sent-event channel: "telemetry" at camera rate,
// "status" once a second, "info" whenever the device answers anew.
func eventsHandler(st *State) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		flusher, ok := w.(http.Flusher)
		if !ok {
			http.Error(w, "streaming unsupported", http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Connection", "keep-alive")
		w.WriteHeader(http.StatusOK)

		ch := st.SubEvents()
		defer st.UnsubEvents(ch)

		send := func(event string, payload any) {
			j, err := json.Marshal(payload)
			if err != nil {
				return
			}
			io.WriteString(w, "event: "+event+"\ndata: ")
			w.Write(j)
			io.WriteString(w, "\n\n")
		}

		// fresh subscriber: hand it the current state immediately
		send("status", st.Status())
		if info, _ := st.Info(); len(info) > 0 {
			send("info", info)
		}
		flusher.Flush()

		ping := time.NewTicker(20 * time.Second)
		defer ping.Stop()
		for {
			select {
			case <-r.Context().Done():
				return
			case msg, ok := <-ch:
				if !ok {
					return
				}
				if _, err := io.WriteString(w, msg); err != nil {
					return
				}
				flusher.Flush()
			case <-ping.C:
				if _, err := io.WriteString(w, ": ping\n\n"); err != nil {
					return
				}
				flusher.Flush()
			}
		}
	}
}

func statusHandler(st *State) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, st.Status())
	}
}

func infoHandler(st *State) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		info, raw := st.Info()
		if len(info) == 0 {
			http.Error(w, "no device info yet", http.StatusServiceUnavailable)
			return
		}
		writeJSON(w, map[string]any{"raw": string(raw), "fields": info})
	}
}

func snapshotHandler(st *State) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		jpeg, _ := st.Snapshot()
		if len(jpeg) == 0 {
			http.Error(w, "no frame yet", http.StatusServiceUnavailable)
			return
		}
		w.Header().Set("Content-Type", "image/jpeg")
		w.Header().Set("Cache-Control", "no-store")
		w.Write(jpeg)
	}
}

func writeJSON(w http.ResponseWriter, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	enc := json.NewEncoder(w)
	_ = enc.Encode(v)
}
