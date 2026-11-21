package main

import (
	"context"
	"errors"
	"flag"
	"io/fs"
	"log"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"
)

func main() {
	camIP := flag.String("cam", "192.168.1.1", "camera address once the wifi link is up")
	listen := flag.String("http", ":8123", "http listen address for the ui")
	uiDir := flag.String("ui", "", "serve the ui from this directory instead of the embedded copy")
	verbose := flag.Bool("v", false, "log protocol events")
	flag.Parse()

	log.SetFlags(log.Ltime | log.Lmicroseconds)

	if err := run(*camIP, *listen, *uiDir, *verbose); err != nil {
		log.Fatal(err)
	}
}

func run(camIP, listen, uiDir string, verbose bool) error {
	ui, err := uiFS(uiDir)
	if err != nil {
		return err
	}

	st := NewState()
	cam, err := NewCamera(camIP, st, verbose)
	if err != nil {
		return err
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	go cam.Run(ctx)

	srv := &http.Server{
		Addr:              listen,
		Handler:           newMux(st, ui),
		ReadHeaderTimeout: 5 * time.Second,
	}

	go func() {
		<-ctx.Done()
		sctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		_ = srv.Shutdown(sctx)
	}()

	log.Printf("camera %s, ui on http://%s", camIP, displayAddr(listen))
	if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
		return err
	}
	return nil
}

func displayAddr(addr string) string {
	if len(addr) > 0 && addr[0] == ':' {
		return "127.0.0.1" + addr
	}
	return addr
}

// uiFS prefers an on-disk build (hot reload while editing the ui) and falls
// back to the copy compiled into the binary.
func uiFS(dir string) (fs.FS, error) {
	if dir != "" {
		if _, err := os.Stat(dir); err != nil {
			return nil, err
		}
		return os.DirFS(dir), nil
	}
	return fs.Sub(uiDist, "ui/dist")
}
