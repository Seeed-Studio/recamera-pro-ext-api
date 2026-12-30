GO       ?= go
BIN_NAME := webrtc-intercom
DIST_DIR := dist
LDFLAGS  := -s -w

.PHONY: build build-arm64 stage-app-wrapper test clean

build:
	@mkdir -p $(DIST_DIR)
	CGO_ENABLED=0 $(GO) build -trimpath -ldflags="$(LDFLAGS)" -o $(DIST_DIR)/$(BIN_NAME) ./cmd/webrtc-intercom

build-arm64:
	@mkdir -p $(DIST_DIR)
	GOOS=linux GOARCH=arm64 CGO_ENABLED=0 $(GO) build -trimpath -ldflags="$(LDFLAGS)" -o $(DIST_DIR)/$(BIN_NAME)-linux-arm64 ./cmd/webrtc-intercom

# App Center's installer (_set_extracted_modes in market/appmgr/installer.py) sets
# mode 0755 only on root "run" and "*.py" files; other files become 0644.
# Staging the ARM64 Go binary as app_wrapper/run preserves execute permission on install.
stage-app-wrapper: build-arm64
	cp $(DIST_DIR)/$(BIN_NAME)-linux-arm64 app_wrapper/run
	chmod 0755 app_wrapper/run

test:
	$(GO) test -race -count=1 -v ./...

clean:
	rm -rf $(DIST_DIR) app_wrapper/run app_wrapper/bin
