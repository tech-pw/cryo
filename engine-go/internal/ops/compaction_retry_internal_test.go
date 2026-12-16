package ops

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/apache/iceberg-go/table"
)

func TestExecuteGroupWithRetrySucceedsOnFirstAttempt(t *testing.T) {
	calls := 0
	exec := func(context.Context) (table.CompactionGroupResult, error) {
		calls++
		return table.CompactionGroupResult{BytesAfter: 42}, nil
	}

	gr, err := executeGroupWithRetry(context.Background(), exec, 4, nil)

	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if gr.BytesAfter != 42 {
		t.Fatalf("expected result to be returned, got %+v", gr)
	}
	if calls != 1 {
		t.Fatalf("expected 1 call, got %d", calls)
	}
}

func TestExecuteGroupWithRetrySucceedsAfterTransientDialFailures(t *testing.T) {
	calls := 0
	exec := func(context.Context) (table.CompactionGroupResult, error) {
		calls++
		if calls < 3 {
			return table.CompactionGroupResult{}, errors.New(
				`blob (key "x.parquet") (code=Unknown): Get "https://storage.googleapis.com/x": http2: client conn could not be established`,
			)
		}
		return table.CompactionGroupResult{BytesAfter: 7}, nil
	}
	backoff := []time.Duration{time.Millisecond, time.Millisecond, time.Millisecond}

	gr, err := executeGroupWithRetry(context.Background(), exec, 4, backoff)

	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if gr.BytesAfter != 7 {
		t.Fatalf("expected the successful attempt's result, got %+v", gr)
	}
	if calls != 3 {
		t.Fatalf("expected 3 calls (2 failures + 1 success), got %d", calls)
	}
}

func TestExecuteGroupWithRetryExhaustsAttemptsAndReturnsLastError(t *testing.T) {
	calls := 0
	wantErr := errors.New("http2: client conn could not be established")
	exec := func(context.Context) (table.CompactionGroupResult, error) {
		calls++
		return table.CompactionGroupResult{}, wantErr
	}
	backoff := []time.Duration{time.Millisecond, time.Millisecond, time.Millisecond}

	_, err := executeGroupWithRetry(context.Background(), exec, 4, backoff)

	if !errors.Is(err, wantErr) {
		t.Fatalf("expected the last transient error, got %v", err)
	}
	if calls != 4 {
		t.Fatalf("expected exactly 4 attempts, got %d", calls)
	}
}

// TestExecuteGroupWithRetryDoesNotRetryNonTransientErrors guards the critical safety property:
// a real data problem (corruption, a missing object, a permissions 403) must fail immediately,
// not be masked by retries that cannot fix it.
func TestExecuteGroupWithRetryDoesNotRetryNonTransientErrors(t *testing.T) {
	calls := 0
	wantErr := errors.New("parquet: magic bytes mismatch")
	exec := func(context.Context) (table.CompactionGroupResult, error) {
		calls++
		return table.CompactionGroupResult{}, wantErr
	}
	backoff := []time.Duration{time.Second, time.Second, time.Second}

	_, err := executeGroupWithRetry(context.Background(), exec, 4, backoff)

	if !errors.Is(err, wantErr) {
		t.Fatalf("expected the original error, got %v", err)
	}
	if calls != 1 {
		t.Fatalf("expected exactly 1 call (no retry for a non-transient error), got %d", calls)
	}
}

func TestExecuteGroupWithRetryRespectsContextCancellation(t *testing.T) {
	calls := 0
	ctx, cancel := context.WithCancel(context.Background())
	exec := func(context.Context) (table.CompactionGroupResult, error) {
		calls++
		if calls == 1 {
			cancel()
		}
		return table.CompactionGroupResult{}, errors.New("connection reset by peer")
	}
	backoff := []time.Duration{time.Second, time.Second, time.Second}

	_, err := executeGroupWithRetry(ctx, exec, 4, backoff)

	if !errors.Is(err, context.Canceled) {
		t.Fatalf("expected context.Canceled, got %v", err)
	}
	if calls != 1 {
		t.Fatalf("expected retry loop to stop after cancellation, got %d calls", calls)
	}
}

func TestIsTransientObjectStoreDialError(t *testing.T) {
	cases := []struct {
		name string
		err  error
		want bool
	}{
		{"nil error", nil, false},
		{
			"http2 dial failure",
			errors.New(`Get "https://storage.googleapis.com/x": http2: client conn could not be established`),
			true,
		},
		{"connection reset", errors.New("read tcp: connection reset by peer"), true},
		{"connection refused", errors.New("dial tcp: connection refused"), true},
		{"tls handshake timeout", errors.New("net/http: TLS handshake timeout"), true},
		{"io timeout", errors.New("read tcp: i/o timeout"), true},
		{"parquet corruption", errors.New("parquet: magic bytes mismatch"), false},
		{"permissions", errors.New("403 Forbidden"), false},
		{"missing object", errors.New("blob (key \"x\") (code=NotFound): no such object"), false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := isTransientObjectStoreDialError(tc.err); got != tc.want {
				t.Fatalf("isTransientObjectStoreDialError(%v) = %v, want %v", tc.err, got, tc.want)
			}
		})
	}
}
