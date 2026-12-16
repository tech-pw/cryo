package protocol

// ScanStatsRequest is the stdin JSON for `cryo-engine-go scan-stats`.
// Catalog/S3 fields mirror ExecuteRequest so we can reuse catalog.LoadTable helpers.
type ScanStatsRequest struct {
	TableRef          string            `json:"table_ref"`
	CatalogURI        string            `json:"catalog_uri"`
	CatalogType       string            `json:"catalog_type,omitempty"`
	Warehouse         string            `json:"warehouse"`
	S3Endpoint        *string           `json:"s3_endpoint,omitempty"`
	S3AccessKey       *string           `json:"s3_access_key,omitempty"`
	S3SecretKey       *string           `json:"s3_secret_key,omitempty"`
	CatalogProperties map[string]string `json:"catalog_properties,omitempty"`
	// SmallFileMB is the compaction small-file threshold (default 89.6).
	SmallFileMB float64 `json:"small_file_mb,omitempty"`
	// HealthSmallFileBytes defaults to 8 MiB when zero.
	HealthSmallFileBytes int64 `json:"health_small_file_bytes,omitempty"`
	// MaxPartitions caps partitions_to_rewrite / returned partition rows (0 = 5000).
	MaxPartitions int `json:"max_partitions,omitempty"`
	// MaxFileSamples caps deterministic file-bound evidence retained for offline WAIR.
	MaxFileSamples int `json:"max_file_samples,omitempty"`
	// SampleColumns limits file-bound samples to these columns (WAIR clustering-key
	// candidates). Empty means no samples are kept.
	SampleColumns []string `json:"sample_columns,omitempty"`
	// ManifestCacheDir enables local immutable manifest summary caching (#532).
	ManifestCacheDir string `json:"manifest_cache_dir,omitempty"`
	// ManifestCacheMaxBytes bounds the local manifest cache size with mtime LRU eviction.
	ManifestCacheMaxBytes int64 `json:"manifest_cache_max_bytes,omitempty"`
}

// ToExecuteRequest adapts scan-stats catalog fields for catalog.LoadTable.
func (r *ScanStatsRequest) ToExecuteRequest() *ExecuteRequest {
	return &ExecuteRequest{
		TableRef:          r.TableRef,
		CatalogURI:        r.CatalogURI,
		CatalogType:       r.CatalogType,
		Warehouse:         r.Warehouse,
		S3Endpoint:        r.S3Endpoint,
		S3AccessKey:       r.S3AccessKey,
		S3SecretKey:       r.S3SecretKey,
		CatalogProperties: r.CatalogProperties,
	}
}

// ScanStatsPartitionField mirrors analyze.py partition_fields entries.
type ScanStatsPartitionField struct {
	BaseColumn     string `json:"base_column"`
	PartitionField string `json:"partition_field"`
	Transform      string `json:"transform"`
	TransformParam *int   `json:"transform_param"`
	ColType        string `json:"col_type"`
	// FieldID is the Iceberg partition field id (used by Go to map Partition()).
	FieldID int `json:"field_id,omitempty"`
}

// ScanStatsPartitionAccum is one partition aggregate from the current snapshot.
type ScanStatsPartitionAccum struct {
	PartitionKey    string         `json:"partition_key"`
	PartitionValue  string         `json:"partition_value"`
	PartitionValues map[string]any `json:"partition_values"`
	PartitionSpecID *int32         `json:"partition_spec_id,omitempty"`
	// PartitionFields is set only on rows written under a spec other than the table's
	// default one: their values are keyed by that older spec's fields, not the top-level
	// partition_fields.
	PartitionFields []ScanStatsPartitionField `json:"partition_fields,omitempty"`
	Files           int                       `json:"files"`
	Small           int                       `json:"small"`
	SizeBytes       int64                     `json:"size_bytes"`
	// DeleteFiles is position+equality delete files whose partition value maps to this
	// partition -- tracked separately from Files/Small (which are data-file-only as of
	// 2026-07-28) so callers can scope delete-cleanup work by where deletes are actually
	// concentrated, independent of where small data files are concentrated.
	DeleteFiles         int   `json:"delete_files"`
	EqualityDeleteFiles int   `json:"equality_delete_files"`
	EqualityDeleteBytes int64 `json:"equality_delete_bytes"`
	// LastWriteAt is the max snapshot commit time of this partition's live manifest
	// entries. UTC ISO-8601 with millisecond precision (2006-01-02T15:04:05.000Z).
	// Omitted when no entry snapshot timestamp could be resolved.
	LastWriteAt *string `json:"last_write_at,omitempty"`
	// SampleFilePath is one live data-file path, used for storage-class spot checks.
	SampleFilePath *string `json:"sample_file_path,omitempty"`
}

// ScanStatsColumnQuality mirrors analyze.py raw.column_quality entries.
type ScanStatsColumnQuality struct {
	FieldID    int     `json:"field_id"`
	ColumnName string  `json:"column_name"`
	ColumnType string  `json:"column_type,omitempty"`
	NullCount  int64   `json:"null_count"`
	ValueCount int64   `json:"value_count"`
	NullRate   float64 `json:"null_rate"`
	LowerBound any     `json:"lower_bound,omitempty"`
	UpperBound any     `json:"upper_bound,omitempty"`
	// Set for bound-safe (numeric/temporal) columns: false when some file holding non-null
	// values carried no bounds, so lower/upper cover only part of the data.
	BoundsComplete *bool `json:"bounds_complete,omitempty"`
}

type ScanStatsFileBoundSample struct {
	FilePath    string         `json:"file_path"`
	SizeBytes   int64          `json:"size_bytes"`
	LowerBounds map[string]any `json:"lower_bounds"`
	UpperBounds map[string]any `json:"upper_bounds"`
}

// ScanStatsResponse is stdout JSON for `cryo-engine-go scan-stats`.
// Python maps this into TableAnalysis (health/cost still computed in Python).
type ScanStatsResponse struct {
	OK    bool    `json:"ok"`
	Error *string `json:"error,omitempty"`

	SchemaName string `json:"schema_name,omitempty"`
	TableName  string `json:"table_name,omitempty"`

	TotalFiles       int64 `json:"total_files"`
	TotalRecords     int64 `json:"total_records"`
	TotalSizeBytes   int64 `json:"total_size_bytes"`
	HealthSmallFiles int64 `json:"health_small_files"`
	SmallFilesCount  int64 `json:"small_files_count"`
	// FilesBelowTarget / BytesBelowTarget: data files smaller than ReductionTargetBytes (the
	// table's write.target-file-size-bytes, else 256 MiB) -- AutoComp's file-count reduction.
	FilesBelowTarget     int64 `json:"files_below_target"`
	BytesBelowTarget     int64 `json:"bytes_below_target"`
	ReductionTargetBytes int64 `json:"reduction_target_bytes"`
	DeleteFiles          int64 `json:"delete_files"`
	EqualityDeleteFiles  int64 `json:"equality_delete_files"`
	PositionDeleteFiles  int64 `json:"position_delete_files"`
	DeleteBytes          int64 `json:"delete_bytes"`
	ManifestCount        int   `json:"manifest_count"`
	ManifestTotalBytes   int64 `json:"manifest_total_bytes"`
	TotalSnapshots       int   `json:"total_snapshots"`
	// TotalPartitions is the full distinct-partition count before MaxPartitions truncation.
	TotalPartitions int `json:"total_partitions"`
	// Full-map partition distribution (computed before MaxPartitions truncation).
	MaxFilesPerPartition int     `json:"max_files_per_partition"`
	AvgFilesPerPartition float64 `json:"avg_files_per_partition"`
	PartitionSkewRatio   float64 `json:"partition_skew_ratio"`
	// DefaultSpecID is the spec new writes use. Partitions written under any other spec
	// keep the old layout until a rewrite moves them; the OldSpec* totals count them over
	// the full map, before MaxPartitions truncation.
	DefaultSpecID     *int32 `json:"default_spec_id,omitempty"`
	OldSpecPartitions int    `json:"old_spec_partitions"`
	OldSpecFiles      int64  `json:"old_spec_files"`
	OldSpecBytes      int64  `json:"old_spec_bytes"`

	FirstSnapshotAt       *string                   `json:"first_snapshot_at,omitempty"`
	LastSnapshotAt        *string                   `json:"last_snapshot_committed_at,omitempty"`
	CurrentSnapshotID     *int64                    `json:"current_snapshot_id,omitempty"`
	FileFormats           []string                  `json:"file_formats"`
	PartitionFields       []ScanStatsPartitionField `json:"partition_fields"`
	Partitions            []ScanStatsPartitionAccum `json:"partitions"`
	WriteDistributionMode *string                   `json:"write_distribution_mode,omitempty"`
	HasSortOrder          *bool                     `json:"has_sort_order,omitempty"`
	TargetFileSizeBytes   *int64                    `json:"target_file_size_bytes,omitempty"`
	IcebergProperties     map[string]string         `json:"iceberg_properties"`
	GCEnabled             *bool                     `json:"gc_enabled"`
	Location              string                    `json:"location,omitempty"`
	FormatVersion         *int                      `json:"format_version,omitempty"`
	ManifestReadErrors    []string                  `json:"manifest_read_errors,omitempty"`

	ColumnQuality          []ScanStatsColumnQuality   `json:"column_quality,omitempty"`
	AvgNullRate            *float64                   `json:"avg_null_rate,omitempty"`
	MaxNullRate            *float64                   `json:"max_null_rate,omitempty"`
	WorstNullColumn        *string                    `json:"worst_null_column,omitempty"`
	WairFileSample         []ScanStatsFileBoundSample `json:"wair_file_sample,omitempty"`
	WairFileSampleComplete bool                       `json:"wair_file_sample_complete"`
	Commits                []ScanStatsCommit          `json:"commits"`
	FileSizeBins           ScanStatsFileSizeBins      `json:"file_size_bins"`
	ManifestCacheHits      int                        `json:"manifest_cache_hits,omitempty"`
	ManifestCacheMisses    int                        `json:"manifest_cache_misses,omitempty"`
	ObjectStoreRequests    int                        `json:"object_store_requests,omitempty"`

	// HasExternalFiles/ExternalFilesCount/ExternalFilesBytes: #618 -- data files registered on
	// the table but living outside its own <location>/data/.
	HasExternalFiles   bool  `json:"has_external_files"`
	ExternalFilesCount int64 `json:"external_files_count"`
	ExternalFilesBytes int64 `json:"external_files_bytes"`
}

// ScanStatsFileSizeBins matches cryo.scanner.analyze file_size_bins: 40 log-2 buckets.
type ScanStatsFileSizeBins struct {
	Data    []int64 `json:"data"`
	Delete  []int64 `json:"delete"`
	Unknown int64   `json:"unknown"`
}

// ScanStatsCommit is one retained snapshot's commit metadata (newest last). Summary counters
// are nil when the writer did not record them.
type ScanStatsCommit struct {
	CommittedAtMs        int64  `json:"committed_at_ms"`
	Operation            string `json:"operation,omitempty"`
	AddedRecords         *int64 `json:"added_records,omitempty"`
	DeletedRecords       *int64 `json:"deleted_records,omitempty"`
	TotalRecords         *int64 `json:"total_records,omitempty"`
	TotalPositionDeletes *int64 `json:"total_position_deletes,omitempty"`
}

// AggregateFixtureRequest drives `cryo-engine-go aggregate-fixture` for parity tests
// without needing a live catalog.
type AggregateFixtureRequest struct {
	SchemaName            string                    `json:"schema_name"`
	TableName             string                    `json:"table_name"`
	SmallFileMB           float64                   `json:"small_file_mb,omitempty"`
	HealthSmallFileBytes  int64                     `json:"health_small_file_bytes,omitempty"`
	MaxPartitions         int                       `json:"max_partitions,omitempty"`
	PartitionFields       []ScanStatsPartitionField `json:"partition_fields"`
	Records               []AggregateFixtureRecord  `json:"records"`
	TotalSnapshots        int                       `json:"total_snapshots"`
	FirstSnapshotAt       *string                   `json:"first_snapshot_at,omitempty"`
	LastSnapshotAt        *string                   `json:"last_snapshot_committed_at,omitempty"`
	CurrentSnapshotID     *int64                    `json:"current_snapshot_id,omitempty"`
	ManifestCount         int                       `json:"manifest_count"`
	ManifestTotalBytes    int64                     `json:"manifest_total_bytes"`
	WriteDistributionMode *string                   `json:"write_distribution_mode,omitempty"`
	HasSortOrder          *bool                     `json:"has_sort_order,omitempty"`
	TargetFileSizeBytes   *int64                    `json:"target_file_size_bytes,omitempty"`
	IcebergProperties     map[string]string         `json:"iceberg_properties"`
	GCEnabled             *bool                     `json:"gc_enabled"`
	Location              string                    `json:"location,omitempty"`
	FormatVersion         *int                      `json:"format_version,omitempty"`
	Columns               []AggregateFixtureColumn  `json:"columns,omitempty"`
	Commits               []ScanStatsCommit         `json:"commits,omitempty"`
}

// AggregateFixtureRecord is one synthetic data/delete file.
type AggregateFixtureRecord struct {
	SizeBytes       int64            `json:"size_bytes"`
	RecordCount     int64            `json:"record_count"`
	Content         string           `json:"content"`
	FileFormat      string           `json:"file_format"`
	SpecID          int32            `json:"spec_id"`
	Partition       map[string]any   `json:"partition"`
	NullValueCounts map[string]int64 `json:"null_value_counts,omitempty"` // field_id string → count
	ValueCounts     map[string]int64 `json:"value_counts,omitempty"`
	// FilePath: #618 external-files detection needs the data file's own path to compare
	// against the table's <location>/data/ prefix.
	FilePath string `json:"file_path,omitempty"`
}

// AggregateFixtureColumn names a schema field for column-quality aggregation.
type AggregateFixtureColumn struct {
	FieldID    int    `json:"field_id"`
	ColumnName string `json:"column_name"`
	ColumnType string `json:"column_type"`
}
