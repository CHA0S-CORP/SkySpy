package airband

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"
)

func quietLogger() *slog.Logger {
	return slog.New(slog.NewTextHandler(io.Discard, nil))
}

func writeMP3(t *testing.T, dir, name string) string {
	t.Helper()
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	fpath := filepath.Join(dir, name)
	if err := os.WriteFile(fpath, make([]byte, 4096), 0o644); err != nil {
		t.Fatal(err)
	}
	return fpath
}

func statusServer(t *testing.T, status int, hits *int32) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		atomic.AddInt32(hits, 1)
		w.WriteHeader(status)
	}))
	t.Cleanup(srv.Close)
	return srv
}

func testUploader(srv *httptest.Server, auth AuthProvider) *Uploader {
	return &Uploader{
		baseURL:      srv.URL,
		client:       srv.Client(),
		maxRetries:   1,
		authProvider: auth,
		logger:       quietLogger(),
	}
}

func exists(path string) bool {
	_, err := os.Stat(path)
	return err == nil
}

func TestUploadWithOutcome_Classification(t *testing.T) {
	cases := []struct {
		status int
		want   UploadOutcome
	}{
		{http.StatusOK, UploadOK},
		{http.StatusCreated, UploadOK},
		{http.StatusBadRequest, UploadRejected},
		{http.StatusRequestEntityTooLarge, UploadRejected},
		{http.StatusServiceUnavailable, UploadTransient},
		{http.StatusUnauthorized, UploadTransient},
		{http.StatusForbidden, UploadTransient},
		{http.StatusInternalServerError, UploadTransient},
	}
	for _, tc := range cases {
		var hits int32
		srv := statusServer(t, tc.status, &hits)
		fpath := writeMP3(t, t.TempDir(), "a.mp3")
		got := testUploader(srv, nil).UploadWithOutcome(context.Background(),
			FileMetadata{FilePath: fpath, Filename: "a.mp3", ChannelName: "ch"})
		if got != tc.want {
			t.Errorf("status %d: outcome %v, want %v", tc.status, got, tc.want)
		}
	}
}

// An auth-provider failure must not degrade into an anonymous upload.
func TestUpload_AuthProviderErrorSendsNothing(t *testing.T) {
	var hits int32
	srv := statusServer(t, http.StatusOK, &hits)
	fpath := writeMP3(t, t.TempDir(), "a.mp3")

	u := testUploader(srv, func() (string, error) { return "", errors.New("token expired and refresh failed") })
	got := u.UploadWithOutcome(context.Background(), FileMetadata{FilePath: fpath, Filename: "a.mp3"})

	if got != UploadTransient {
		t.Errorf("outcome %v, want transient (retry once auth works again)", got)
	}
	if n := atomic.LoadInt32(&hits); n != 0 {
		t.Errorf("server received %d unauthenticated request(s), want 0", n)
	}
}

func TestUpload_AuthHeaderSent(t *testing.T) {
	var got atomic.Value
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got.Store(r.Header.Get("Authorization"))
	}))
	defer srv.Close()
	fpath := writeMP3(t, t.TempDir(), "a.mp3")

	u := testUploader(srv, func() (string, error) { return "ApiKey sk_test", nil })
	if !u.Upload(context.Background(), FileMetadata{FilePath: fpath, Filename: "a.mp3"}) {
		t.Fatal("upload failed")
	}
	if got.Load() != "ApiKey sk_test" {
		t.Errorf("Authorization = %v", got.Load())
	}
}

func TestUploader_SetTLS(t *testing.T) {
	u := NewUploader("example.com", 8443, 5, 1, nil, nil, quietLogger())
	if u.baseURL != "http://example.com:8443" {
		t.Errorf("default = %q, want plain http", u.baseURL)
	}
	u.SetTLS(true)
	if u.baseURL != "https://example.com:8443" {
		t.Errorf("tls = %q", u.baseURL)
	}
	u.SetTLS(false)
	if u.baseURL != "http://example.com:8443" {
		t.Errorf("back to plain = %q", u.baseURL)
	}
}

// A file the server rejects with 400 must leave the retry queue instead of
// being re-sent on every retry tick forever.
func TestRetryFailed_QuarantinesRejectedFiles(t *testing.T) {
	var hits int32
	srv := statusServer(t, http.StatusBadRequest, &hits)
	dir := t.TempDir()
	fq := NewFailedQueue(dir, quietLogger())
	writeMP3(t, filepath.Join(dir, "failed"), "bad1.mp3")
	writeMP3(t, filepath.Join(dir, "failed"), "bad2.mp3")
	if err := os.WriteFile(filepath.Join(dir, "failed", "bad1.meta"), []byte("m"), 0o644); err != nil {
		t.Fatal(err)
	}

	u := testUploader(srv, nil)
	chanMap := NewChannelMap(nil)

	fq.RetryFailed(context.Background(), chanMap, u)
	if fq.Count() != 0 {
		t.Errorf("failed queue still holds %d files", fq.Count())
	}
	for _, name := range []string{"bad1.mp3", "bad2.mp3", "bad1.meta"} {
		if !exists(filepath.Join(dir, "rejected", name)) {
			t.Errorf("%s was not quarantined in rejected/", name)
		}
	}

	first := atomic.LoadInt32(&hits)
	fq.RetryFailed(context.Background(), chanMap, u)
	if again := atomic.LoadInt32(&hits); again != first {
		t.Errorf("rejected files were retried (%d -> %d requests)", first, again)
	}
}

func TestRetryFailed_StopsPassOnTransientFailure(t *testing.T) {
	var hits int32
	srv := statusServer(t, http.StatusServiceUnavailable, &hits)
	dir := t.TempDir()
	fq := NewFailedQueue(dir, quietLogger())
	for _, name := range []string{"a.mp3", "b.mp3", "c.mp3"} {
		writeMP3(t, filepath.Join(dir, "failed"), name)
	}

	fq.RetryFailed(context.Background(), NewChannelMap(nil), testUploader(srv, nil))

	if n := atomic.LoadInt32(&hits); n != 1 {
		t.Errorf("%d requests, want 1 (stop after the first transient failure)", n)
	}
	if fq.Count() != 3 {
		t.Errorf("failed queue has %d files, want all 3 kept for later", fq.Count())
	}
}

func TestRetryFailed_SuccessCleansUp(t *testing.T) {
	var hits int32
	srv := statusServer(t, http.StatusOK, &hits)
	dir := t.TempDir()
	fq := NewFailedQueue(dir, quietLogger())
	writeMP3(t, filepath.Join(dir, "failed"), "a.mp3")

	fq.RetryFailed(context.Background(), NewChannelMap(nil), testUploader(srv, nil))
	if fq.Count() != 0 {
		t.Error("uploaded file should be removed from the failed queue")
	}
}

// The retry pass runs in the background and never overlaps itself.
func TestRetryFailedAsync_DoesNotBlockOrOverlap(t *testing.T) {
	release := make(chan struct{})
	var hits int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		atomic.AddInt32(&hits, 1)
		<-release
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	dir := t.TempDir()
	fq := NewFailedQueue(dir, quietLogger())
	writeMP3(t, filepath.Join(dir, "failed"), "slow.mp3")
	u := testUploader(srv, nil)
	chanMap := NewChannelMap(nil)

	start := time.Now()
	if !fq.RetryFailedAsync(context.Background(), chanMap, u) {
		t.Fatal("first pass should start")
	}
	if elapsed := time.Since(start); elapsed > 500*time.Millisecond {
		t.Fatalf("RetryFailedAsync blocked for %v", elapsed)
	}
	deadline := time.Now().Add(3 * time.Second)
	for atomic.LoadInt32(&hits) == 0 && time.Now().Before(deadline) {
		time.Sleep(5 * time.Millisecond)
	}
	if fq.RetryFailedAsync(context.Background(), chanMap, u) {
		t.Error("second pass started while the first is still running")
	}

	close(release)
	for fq.retrying.Load() && time.Now().Before(deadline) {
		time.Sleep(5 * time.Millisecond)
	}
	if fq.retrying.Load() {
		t.Fatal("retry pass never finished")
	}
	if fq.Count() != 0 {
		t.Error("file should be uploaded and removed")
	}
	if !fq.RetryFailedAsync(context.Background(), chanMap, u) {
		t.Error("a new pass should be allowed after the previous one finished")
	}
}

func TestWatcher_RejectedUploadGoesToRejectedDir(t *testing.T) {
	var hits int32
	srv := statusServer(t, http.StatusRequestEntityTooLarge, &hits)
	dir := t.TempDir()
	fpath := writeMP3(t, dir, "KSEA-Twr_20240101_120000_119900000.mp3")
	old := time.Now().Add(-time.Minute)
	if err := os.Chtimes(fpath, old, old); err != nil {
		t.Fatal(err)
	}

	fq := NewFailedQueue(dir, quietLogger())
	w := NewWatcher(WatcherConfig{
		RecordingsDir: dir,
		ChanMap:       NewChannelMap(nil),
		Uploader:      testUploader(srv, nil),
		FailedQueue:   fq,
		Logger:        quietLogger(),
		PollInterval:  1,
		RetryInterval: 1,
	})
	w.processFile(context.Background(), fpath)

	if exists(fpath) {
		t.Error("file should have left the recordings directory")
	}
	if fq.Count() != 0 {
		t.Error("a rejected file must not enter the retry queue")
	}
	if !exists(filepath.Join(dir, "rejected", filepath.Base(fpath))) {
		t.Error("rejected file should be quarantined in rejected/")
	}
	select {
	case ev := <-w.Events():
		if ev.Action != ActionFailed || ev.Reason != "rejected_by_server" {
			t.Errorf("event = %+v", ev)
		}
	default:
		t.Error("expected a failure event")
	}
}
