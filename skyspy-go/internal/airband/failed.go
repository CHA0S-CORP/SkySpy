package airband

import (
	"context"
	"log/slog"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync/atomic"
)

// FailedQueue manages the failed/ subdirectory for recordings that could
// not be uploaded (retried periodically) and the rejected/ subdirectory for
// recordings the server refused outright (kept for inspection, never retried).
type FailedQueue struct {
	failedDir   string
	rejectedDir string
	logger      *slog.Logger
	retrying    atomic.Bool
}

// NewFailedQueue creates a FailedQueue rooted at <recordingsDir>/failed.
func NewFailedQueue(recordingsDir string, logger *slog.Logger) *FailedQueue {
	return &FailedQueue{
		failedDir:   filepath.Join(recordingsDir, "failed"),
		rejectedDir: filepath.Join(recordingsDir, "rejected"),
		logger:      logger,
	}
}

// EnsureDir creates the failed directory if it doesn't exist.
func (fq *FailedQueue) EnsureDir() error {
	return os.MkdirAll(fq.failedDir, 0o755)
}

// MoveToFailed moves an MP3 file (and its .meta companion) to the failed directory.
func (fq *FailedQueue) MoveToFailed(fpath string) {
	fq.moveTo(fq.failedDir, "failed", fpath)
}

// MoveToRejected quarantines an MP3 file (and its .meta companion) that the
// server refused (400/413). Files there are never retried.
func (fq *FailedQueue) MoveToRejected(fpath string) {
	fq.moveTo(fq.rejectedDir, "rejected", fpath)
}

func (fq *FailedQueue) moveTo(dir, label, fpath string) {
	if err := os.MkdirAll(dir, 0o755); err != nil {
		fq.logger.Error("failed to create directory", "dir", label, "err", err)
		return
	}

	filename := filepath.Base(fpath)
	dest := filepath.Join(dir, filename)

	if err := os.Rename(fpath, dest); err != nil {
		fq.logger.Error("failed to move file", "file", filename, "dir", label, "err", err)
		return
	}

	// Also move .meta file if it exists
	metaPath := strings.TrimSuffix(fpath, filepath.Ext(fpath)) + ".meta"
	if _, err := os.Stat(metaPath); err == nil {
		metaDest := filepath.Join(dir, filepath.Base(metaPath))
		_ = os.Rename(metaPath, metaDest)
	}

	fq.logger.Info("moved to "+label, "file", filename)
}

// RetryFailedAsync runs RetryFailed in the background so a slow retry pass
// (each upload has its own retries/backoff/timeouts) can't stall the caller's
// polling loop. At most one pass runs at a time; it reports whether a pass
// was started.
func (fq *FailedQueue) RetryFailedAsync(ctx context.Context, chanMap *ChannelMap, uploader *Uploader) bool {
	if !fq.retrying.CompareAndSwap(false, true) {
		return false
	}
	go func() {
		defer fq.retrying.Store(false)
		fq.RetryFailed(ctx, chanMap, uploader)
	}()
	return true
}

// RetryFailed attempts to re-upload the MP3s in the failed directory.
// It re-parses each filename so updated frequency maps take effect.
//
// Files the server refuses outright are quarantined in rejected/ instead of
// being retried forever, and the pass stops at the first transient failure
// (server down / service disabled / auth unavailable): the remaining files
// would fail the same way, each after its own backoff.
func (fq *FailedQueue) RetryFailed(ctx context.Context, chanMap *ChannelMap, uploader *Uploader) {
	entries, err := os.ReadDir(fq.failedDir)
	if err != nil {
		return // directory may not exist yet
	}

	var mp3s []string
	for _, e := range entries {
		if !e.IsDir() && strings.HasSuffix(strings.ToLower(e.Name()), ".mp3") {
			mp3s = append(mp3s, filepath.Join(fq.failedDir, e.Name()))
		}
	}

	if len(mp3s) == 0 {
		return
	}

	sort.Strings(mp3s)
	fq.logger.Info("retrying failed uploads", "count", len(mp3s))

	for _, fpath := range mp3s {
		if ctx.Err() != nil {
			return // shutting down; stop retrying
		}
		meta := ParseFilename(fpath, chanMap)
		switch uploader.UploadWithOutcome(ctx, meta) {
		case UploadOK:
			cleanupFiles(fpath)
		case UploadRejected:
			fq.MoveToRejected(fpath)
		case UploadTransient:
			fq.logger.Info("upload still failing, will retry later", "file", meta.Filename)
			return
		}
	}
}

// Count returns the number of MP3 files in the failed directory.
func (fq *FailedQueue) Count() int {
	entries, err := os.ReadDir(fq.failedDir)
	if err != nil {
		return 0
	}
	count := 0
	for _, e := range entries {
		if !e.IsDir() && strings.HasSuffix(strings.ToLower(e.Name()), ".mp3") {
			count++
		}
	}
	return count
}

// cleanupFiles removes an MP3 and its .meta companion.
func cleanupFiles(fpath string) {
	_ = os.Remove(fpath)
	metaPath := strings.TrimSuffix(fpath, filepath.Ext(fpath)) + ".meta"
	_ = os.Remove(metaPath)
}
