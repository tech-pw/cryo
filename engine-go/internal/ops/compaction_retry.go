package ops

import (
	"context"
	"strings"
	"time"

	"github.com/apache/iceberg-go/table"
)

// groupReadRetryAttempts/groupReadRetryBackoff: #619 -- a compaction group's blob reads
// intermittently fail with a transport-level dial error rather than a storage error, e.g.
//
//	parquet: tried reading from file, but got error: blob (key "...") (code=Unknown):
//	Get "https://storage.googleapis.com/...": http2: client conn could not be established
//
// Verified live against a failing key: the object exists, is the expected size, and reads
// cleanly outside the engine and on a bare retry -- this is not corruption, a missing object,
// or a permissions problem (that would be a 403, not a dial failure). It clusters on tables
// with high file counts (a rewrite group opening many concurrent reads) and on batches running
// many jobs concurrently, pointing at total simultaneous connections to the object store as the
// trigger rather than anything about a particular file. Same reasoning as catalog.go's
// loadCatalogWithRetry for a Hive Metastore timeout: each independent attempt has roughly
// constant, mostly-unrelated odds of hitting the same transient condition, so a few retries
// meaningfully raise the end-to-end success rate without configuration.
const groupReadRetryAttempts = 4

var groupReadRetryBackoff = []time.Duration{1 * time.Second, 2 * time.Second, 4 * time.Second}

// isTransientObjectStoreDialError reports whether err looks like the dial-level failure
// groupReadRetryAttempts exists for, as opposed to a real data problem (corruption, a missing
// object, permissions) that retrying cannot fix. Matched by substring against the underlying
// Go net/http2 and net error strings, which are stable across the gocloud/blob and iceberg-go
// versions this engine vendors -- there is no typed error to assert on across that boundary.
func isTransientObjectStoreDialError(err error) bool {
	if err == nil {
		return false
	}
	msg := err.Error()
	for _, substr := range []string{
		"client conn could not be established",
		"connection reset by peer",
		"connection refused",
		"TLS handshake timeout",
		"i/o timeout",
	} {
		if strings.Contains(msg, substr) {
			return true
		}
	}
	return false
}

// executeCompactionGroupWithRetry wraps table.ExecuteCompactionGroup with a bounded retry for
// transient object-store dial errors (#619). Every call site previously failed the entire
// rewrite_data_files job on the first such error, discarding whatever groups had already
// committed even with partial_progress on. A non-transient error (including ctx cancellation)
// is returned immediately on the first attempt, unchanged from calling ExecuteCompactionGroup
// directly.
func executeCompactionGroupWithRetry(
	ctx context.Context,
	stageTbl *table.Table,
	group table.CompactionTaskGroup,
	opts ...table.CompactionGroupOption,
) (table.CompactionGroupResult, error) {
	exec := func(ctx context.Context) (table.CompactionGroupResult, error) {
		return table.ExecuteCompactionGroup(ctx, stageTbl, group, opts...)
	}
	return executeGroupWithRetry(ctx, exec, groupReadRetryAttempts, groupReadRetryBackoff)
}

// executeGroupWithRetry is the retry/backoff loop itself, with the actual group execution
// injected so it is unit-testable without a real catalog table (same split as catalog.go's
// loadCatalogWithRetry / LoadTable).
func executeGroupWithRetry(
	ctx context.Context,
	exec func(context.Context) (table.CompactionGroupResult, error),
	attempts int,
	backoff []time.Duration,
) (table.CompactionGroupResult, error) {
	var lastErr error
	for attempt := 0; attempt < attempts; attempt++ {
		if attempt > 0 {
			select {
			case <-ctx.Done():
				return table.CompactionGroupResult{}, ctx.Err()
			case <-time.After(backoff[attempt-1]):
			}
		}
		gr, err := exec(ctx)
		if err == nil {
			return gr, nil
		}
		lastErr = err
		if !isTransientObjectStoreDialError(err) {
			return table.CompactionGroupResult{}, err
		}
	}
	return table.CompactionGroupResult{}, lastErr
}
