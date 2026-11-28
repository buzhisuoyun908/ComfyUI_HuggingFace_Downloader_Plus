// Copyright 2025
// SPDX-License-Identifier: Apache-2.0

package hfdownloader

import (
	"io"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"
)

// adaptiveTransport limits in-flight requests without changing byte ranges on disk.
type adaptiveTransport struct {
	base                     http.RoundTripper
	mu                       sync.Mutex
	limit, max, active, good int
	retryAt                  time.Time
}

func newAdaptiveTransport(base http.RoundTripper, capacity int) *adaptiveTransport {
	return &adaptiveTransport{base: base, limit: min(2, capacity), max: capacity}
}

func (t *adaptiveTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	for {
		t.mu.Lock()
		if t.active < t.limit && !time.Now().Before(t.retryAt) {
			t.active++
			t.mu.Unlock()
			break
		}
		t.mu.Unlock()
		if !sleepCtx(req.Context(), 100*time.Millisecond) {
			return nil, req.Context().Err()
		}
	}
	response, err := t.base.RoundTrip(req)
	t.mu.Lock()
	switch {
	case err != nil:
		t.limit = max(1, t.limit/2)
		t.good = 0
	case response.StatusCode == http.StatusTooManyRequests || response.StatusCode == http.StatusServiceUnavailable:
		t.limit = max(1, t.limit/2)
		t.good = 0
		delay := max(2*time.Second, retryAfter(response), hubRateLimitWait(response))
		until := time.Now().Add(delay)
		if until.After(t.retryAt) {
			t.retryAt = until
		}
	case response.StatusCode >= 200 && response.StatusCode < 300:
		t.good++
		if t.good >= 4 {
			t.limit = min(t.max, t.limit+1)
			t.good = 0
		}
	}
	t.mu.Unlock()
	if err != nil {
		t.release()
		return nil, err
	}
	response.Body = &adaptiveBody{ReadCloser: response.Body, finish: t.release}
	return response, nil
}

func (t *adaptiveTransport) release() {
	t.mu.Lock()
	t.active--
	t.mu.Unlock()
}

type adaptiveBody struct {
	io.ReadCloser
	once   sync.Once
	finish func()
}

func (b *adaptiveBody) Close() error {
	err := b.ReadCloser.Close()
	b.once.Do(b.finish)
	return err
}

func hubRateLimitWait(response *http.Response) time.Duration {
	for _, field := range strings.Split(response.Header.Get("RateLimit"), ";") {
		if value, ok := strings.CutPrefix(strings.TrimSpace(field), "t="); ok {
			if seconds, err := strconv.Atoi(value); err == nil && seconds > 0 && seconds < 86400 {
				return time.Duration(seconds) * time.Second
			}
		}
	}
	return 0
}
