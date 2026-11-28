// Copyright 2025
// SPDX-License-Identifier: Apache-2.0

package hfdownloader

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestAdaptiveTransportReducesParallelismAndHonorsHubReset(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("RateLimit", `"resolvers";r=0;t=15`)
		w.WriteHeader(http.StatusTooManyRequests)
	}))
	defer server.Close()

	transport := newAdaptiveTransport(http.DefaultTransport, 8)
	request, err := http.NewRequest("GET", server.URL, nil)
	if err != nil {
		t.Fatal(err)
	}
	response, err := transport.RoundTrip(request)
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if transport.limit != 1 || transport.active != 0 || time.Until(transport.retryAt) < 10*time.Second {
		t.Fatalf("expected one slot and the server cooldown, got limit=%d active=%d retryAt=%v",
			transport.limit, transport.active, transport.retryAt)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Millisecond)
	defer cancel()
	if _, err := transport.RoundTrip(request.WithContext(ctx)); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("waiting for cooldown must be cancellable: %v", err)
	}
}
