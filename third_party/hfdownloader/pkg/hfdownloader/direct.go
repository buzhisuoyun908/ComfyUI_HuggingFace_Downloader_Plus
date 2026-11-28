// SPDX-License-Identifier: Apache-2.0
package hfdownloader

import (
	"context"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
)

// DownloadURL downloads an HTTP resource through the same resumable transfer core.
func DownloadURL(ctx context.Context, address, destination string, cfg Settings, emit ProgressFunc) error {
	parsed, err := url.Parse(address)
	if err != nil || parsed.Host == "" || (parsed.Scheme != "http" && parsed.Scheme != "https") {
		return fmt.Errorf("invalid HTTP download URL")
	}
	if destination == "" {
		return fmt.Errorf("destination is required")
	}
	if err := os.MkdirAll(filepath.Dir(destination), 0755); err != nil {
		return err
	}
	client := buildHTTPClientWithProxy(cfg.Proxy)
	if cfg.Adaptive {
		client.Transport = newAdaptiveTransport(client.Transport, max(1, cfg.Concurrency))
	}
	request, err := http.NewRequestWithContext(ctx, "HEAD", address, nil)
	if err != nil {
		return err
	}
	response, err := client.Do(request)
	if err != nil {
		return err
	}
	response.Body.Close()
	if response.StatusCode >= 400 && response.StatusCode != http.StatusMethodNotAllowed {
		return fmt.Errorf("HTTP metadata request failed: %s", response.Status)
	}
	size, _ := strconv.ParseInt(response.Header.Get("Content-Length"), 10, 64)
	if response.StatusCode == http.StatusMethodNotAllowed {
		size = 0
	}
	item := PlanItem{RelativePath: filepath.Base(destination), URL: address, Size: size, AcceptRanges: response.Header.Get("Accept-Ranges") == "bytes"}
	callback := func(event ProgressEvent) {
		if emit != nil {
			emit(event)
		}
	}
	callback(ProgressEvent{Event: "plan_item", Path: item.RelativePath, Total: size})
	var downloadErr error
	threshold, err := parseSizeString(cfg.MultipartThreshold, 32<<20)
	if err != nil {
		return err
	}
	if item.AcceptRanges && size >= threshold && cfg.Concurrency > 1 {
		downloadErr = downloadMultipart(ctx, client, "", Job{}, cfg, item, destination, callback)
	} else {
		downloadErr = downloadSingle(ctx, client, "", Job{}, cfg, item, destination, callback)
	}
	if downloadErr != nil {
		return downloadErr
	}
	info, err := os.Stat(destination)
	if err != nil {
		return err
	}
	if size > 0 && info.Size() != size {
		return fmt.Errorf("download size mismatch")
	}
	callback(ProgressEvent{Event: "file_done", Path: item.RelativePath, Downloaded: info.Size(), Total: info.Size()})
	return nil
}
