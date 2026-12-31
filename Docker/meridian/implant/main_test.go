package main

import (
	"os"
	"testing"
)

func setTestEnv(t *testing.T, key, value string) {
	t.Helper()
	old, had := os.LookupEnv(key)
	if err := os.Setenv(key, value); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if had {
			_ = os.Setenv(key, old)
		} else {
			_ = os.Unsetenv(key)
		}
	})
}

func unsetTestEnv(t *testing.T, key string) {
	t.Helper()
	old, had := os.LookupEnv(key)
	if err := os.Unsetenv(key); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if had {
			_ = os.Setenv(key, old)
		}
	})
}

func TestHTTPHeaderConfigDefaultsWhenUnset(t *testing.T) {
	unsetTestEnv(t, "MERIDIAN_HTTP_HEADER_NAME")
	unsetTestEnv(t, "MERIDIAN_HTTP_HEADER_VALUE")
	name, value := httpHeaderConfig()
	if name != "X-Request-ID" || value != "cadre-c2" {
		t.Fatalf("defaults = (%q, %q), want (X-Request-ID, cadre-c2)", name, value)
	}
}

func TestHTTPHeaderConfigAllowsEmptyOptOut(t *testing.T) {
	setTestEnv(t, "MERIDIAN_HTTP_HEADER_NAME", "")
	setTestEnv(t, "MERIDIAN_HTTP_HEADER_VALUE", "")
	name, value := httpHeaderConfig()
	if name != "" || value != "" {
		t.Fatalf("empty opt-out = (%q, %q), want empty values", name, value)
	}
}

func TestHTTPHeaderConfigUsesExplicitValues(t *testing.T) {
	setTestEnv(t, "MERIDIAN_HTTP_HEADER_NAME", "X-Custom-Gate")
	setTestEnv(t, "MERIDIAN_HTTP_HEADER_VALUE", "custom-token")
	name, value := httpHeaderConfig()
	if name != "X-Custom-Gate" || value != "custom-token" {
		t.Fatalf("explicit = (%q, %q), want custom values", name, value)
	}
}
