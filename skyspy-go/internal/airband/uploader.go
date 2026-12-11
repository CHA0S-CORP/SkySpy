package airband

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"log/slog"
	"mime/multipart"
	"net/http"
	"os"
	"strconv"
	"time"
)

// maxUploadBackoff caps the exponential retry backoff so a large maxRetries
// can't produce a multi-day (or, past a 63-bit shift, overflowing) sleep.
const maxUploadBackoff = 30 * time.Second

// AuthProvider returns an Authorization header value (e.g. "Bearer xxx" or "ApiKey sk_xxx").
type AuthProvider func() (string, error)

// UploadOutcome classifies the result of an upload.
type UploadOutcome int

const (
	// UploadOK - the server accepted the recording.
	UploadOK UploadOutcome = iota
	// UploadTransient - the upload failed for a reason that may clear up
	// (network error, 5xx, auth problem, service disabled); retry later.
	UploadTransient
	// UploadRejected - the server refused this particular file (400 bad
	// request, 413 too large). Retrying the same bytes can never succeed.
	UploadRejected
)

// Uploader handles HTTP multipart uploads to the Django API.
type Uploader struct {
	host         string
	port         int
	baseURL      string
	authProvider AuthProvider
	client       *http.Client
	maxRetries   int
	metrics      *Metrics
	logger       *slog.Logger
}

// NewUploader creates an Uploader targeting the given API base URL.
func NewUploader(host string, port, timeout, maxRetries int, authProvider AuthProvider, metrics *Metrics, logger *slog.Logger) *Uploader {
	baseURL := fmt.Sprintf("http://%s:%d", host, port)
	return &Uploader{
		host:         host,
		port:         port,
		baseURL:      baseURL,
		authProvider: authProvider,
		client: &http.Client{
			Timeout: time.Duration(timeout) * time.Second,
		},
		maxRetries: maxRetries,
		metrics:    metrics,
		logger:     logger,
	}
}

// SetTLS switches the uploader between http:// (default) and https://.
// Certificates are always verified. Call before the first upload.
func (u *Uploader) SetTLS(useTLS bool) {
	scheme := "http"
	if useTLS {
		scheme = "https"
	}
	u.baseURL = fmt.Sprintf("%s://%s:%d", scheme, u.host, u.port)
}

// Upload sends a recording to POST /api/v1/audio/upload/ with retry and
// exponential backoff. Returns true on success. Backoff sleeps abort early when
// ctx is canceled so shutdown isn't delayed by an in-flight retry.
func (u *Uploader) Upload(ctx context.Context, meta FileMetadata) bool {
	return u.UploadWithOutcome(ctx, meta) == UploadOK
}

// UploadWithOutcome is Upload, but also reports whether a failure is worth
// retrying later (UploadTransient) or the file itself was refused
// (UploadRejected).
func (u *Uploader) UploadWithOutcome(ctx context.Context, meta FileMetadata) UploadOutcome {
	channel := meta.ChannelName
	rejected := false

	if u.metrics != nil {
		u.metrics.ObserveFileSize(channel, float64(meta.FileSize))
	}

	for attempt := 1; attempt <= u.maxRetries; attempt++ {
		if attempt == 1 {
			u.logger.Info("uploading recording",
				"file", meta.Filename,
				"channel", channel,
				"frequency_mhz", meta.FrequencyMHz,
				"size", meta.FileSize,
			)
		}

		if u.metrics != nil {
			u.metrics.IncUploadsTotal("attempt", channel)
			if attempt > 1 {
				u.metrics.IncRetryAttempts(channel)
			}
		}

		start := time.Now()
		ok, retryable, permanent := u.tryUpload(meta, channel)
		duration := time.Since(start).Seconds()

		if u.metrics != nil {
			u.metrics.ObserveUploadDuration(channel, duration)
		}

		if ok {
			if u.metrics != nil {
				u.metrics.IncUploadsSuccess(channel)
				u.metrics.IncUploadsTotal("success", channel)
				u.metrics.SetLastUploadTimestamp(channel)
			}
			return UploadOK
		}

		if !retryable {
			rejected = permanent
			break
		}

		if attempt < u.maxRetries {
			backoff := maxUploadBackoff
			if attempt < 30 { // guard the shift; 1<<30 s already far exceeds the cap
				if b := time.Duration(1<<uint(attempt)) * time.Second; b < backoff { // 2s, 4s, 8s...
					backoff = b
				}
			}
			u.logger.Info("retrying after backoff", "attempt", attempt, "backoff", backoff)
			timer := time.NewTimer(backoff)
			select {
			case <-timer.C:
			case <-ctx.Done():
				timer.Stop()
				return UploadTransient
			}
		}
	}

	if rejected {
		if u.metrics != nil {
			u.metrics.IncUploadsTotal("failed", channel)
		}
		u.logger.Error("upload rejected by server", "file", meta.Filename)
		return UploadRejected
	}

	if u.metrics != nil {
		u.metrics.IncUploadsFailed(channel, "max_retries")
		u.metrics.IncUploadsTotal("failed", channel)
	}
	u.logger.Error("failed all retries", "file", meta.Filename)
	return UploadTransient
}

// DryRun logs what would happen without actually uploading.
func (u *Uploader) DryRun(meta FileMetadata) {
	u.logger.Info("[dry-run] would upload",
		"file", meta.Filename,
		"channel", meta.ChannelName,
		"frequency_mhz", meta.FrequencyMHz,
		"size", meta.FileSize,
	)
}

// buildMultipartBody creates the multipart form body for an upload request.
// Returns the body buffer, content type, and any error.
func (u *Uploader) buildMultipartBody(meta FileMetadata) (*bytes.Buffer, string, error) {
	f, err := os.Open(meta.FilePath)
	if err != nil {
		return nil, "", fmt.Errorf("open file: %w", err)
	}
	defer f.Close()

	body := &bytes.Buffer{}
	writer := multipart.NewWriter(body)

	part, err := writer.CreateFormFile("file", meta.Filename)
	if err != nil {
		return nil, "", fmt.Errorf("create form file: %w", err)
	}
	if _, copyErr := io.Copy(part, f); copyErr != nil {
		return nil, "", fmt.Errorf("copy file data: %w", copyErr)
	}

	_ = writer.WriteField("queue_transcription", "true")
	_ = writer.WriteField("channel_name", meta.ChannelName)

	if meta.HasFrequency {
		_ = writer.WriteField("frequency_mhz", strconv.FormatFloat(meta.FrequencyMHz, 'f', -1, 64))
	}
	if meta.HasTimestamp {
		_ = writer.WriteField("timestamp_utc", meta.Timestamp.UTC().Format(time.RFC3339))
	}

	contentType := writer.FormDataContentType()
	if closeErr := writer.Close(); closeErr != nil {
		return nil, "", fmt.Errorf("close multipart writer: %w", closeErr)
	}

	return body, contentType, nil
}

// tryUpload performs a single upload attempt. retryable means another attempt
// right now may succeed; permanent means the server refused this file and no
// later attempt will.
func (u *Uploader) tryUpload(meta FileMetadata, channel string) (ok, retryable, permanent bool) {
	body, contentType, err := u.buildMultipartBody(meta)
	if err != nil {
		u.logger.Error("failed to build request body", "file", meta.FilePath, "err", err)
		return false, false, false
	}

	endpoint := u.baseURL + "/api/v1/audio/upload/"
	req, err := http.NewRequest(http.MethodPost, endpoint, body)
	if err != nil {
		u.logger.Error("failed to create request", "err", err)
		return false, false, false
	}
	req.Header.Set("Content-Type", contentType)

	if u.authProvider != nil {
		authHeader, authErr := u.authProvider()
		if authErr != nil {
			// Never fall back to an unauthenticated request: the server
			// would answer 401/403 and the real cause (expired login,
			// failed token refresh) would be hidden.
			u.logger.Error("authentication unavailable, not uploading", "file", meta.Filename, "err", authErr)
			if u.metrics != nil {
				u.metrics.IncUploadsFailed(channel, "auth_unavailable")
			}
			return false, false, false
		}
		if authHeader != "" {
			req.Header.Set("Authorization", authHeader)
		}
	}

	resp, err := u.client.Do(req)
	if err != nil {
		u.logger.Warn("upload request failed", "err", err)
		return false, true, false // connection/timeout errors are retryable
	}
	defer resp.Body.Close()

	return u.handleResponse(resp, meta, channel)
}

// handleResponse interprets the HTTP response from an upload attempt.
func (u *Uploader) handleResponse(resp *http.Response, meta FileMetadata, channel string) (ok, retryable, permanent bool) {
	if u.metrics != nil {
		u.metrics.IncAPIResponseCodes(strconv.Itoa(resp.StatusCode))
	}

	switch {
	case resp.StatusCode == http.StatusOK || resp.StatusCode == http.StatusCreated:
		return true, false, false

	case resp.StatusCode == http.StatusBadRequest:
		u.logger.Error("bad request, skipping", "file", meta.Filename, "status", resp.StatusCode)
		if u.metrics != nil {
			u.metrics.IncUploadsFailed(channel, "bad_request")
		}
		return false, false, true

	case resp.StatusCode == http.StatusRequestEntityTooLarge:
		u.logger.Error("file too large, skipping", "file", meta.Filename)
		if u.metrics != nil {
			u.metrics.IncUploadsFailed(channel, "file_too_large")
		}
		return false, false, true

	case resp.StatusCode == http.StatusServiceUnavailable:
		u.logger.Error("radio service disabled on API")
		if u.metrics != nil {
			u.metrics.IncUploadsFailed(channel, "service_disabled")
		}
		return false, false, false

	default:
		bodyBytes, _ := io.ReadAll(io.LimitReader(resp.Body, 200))
		u.logger.Warn("upload failed",
			"status", resp.StatusCode,
			"body", string(bodyBytes),
		)
		return false, resp.StatusCode >= 500, false
	}
}
