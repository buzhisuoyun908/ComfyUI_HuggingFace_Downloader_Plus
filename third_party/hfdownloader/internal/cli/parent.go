// SPDX-License-Identifier: Apache-2.0

package cli

import (
	"context"
	"os"
	"strconv"
	"time"
)

// watchParent keeps plugin-owned workers from outliving their ComfyUI process.
func watchParent(ctx context.Context, cancel context.CancelFunc) {
	pid, err := strconv.Atoi(os.Getenv("HF_DOWNLOADER_PARENT_PID"))
	if err != nil || pid <= 1 {
		return
	}
	if os.Getppid() != pid {
		cancel()
		return
	}
	go func() {
		ticker := time.NewTicker(250 * time.Millisecond)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				if os.Getppid() != pid {
					cancel()
					return
				}
			}
		}
	}()
}
