package scanstats

import (
	"testing"

	"github.com/cryo-lake/cryo/engine-go/internal/protocol"
)

func TestParseS3LocationAcceptsS3aAndS3nSchemes(t *testing.T) {
	cases := []struct {
		location   string
		wantBucket string
		wantPrefix string
	}{
		{"s3a://acme-lake-gold/gold/revenue/t", "acme-lake-gold", "gold/revenue/t/data/"},
		{"s3n://legacy-bucket/db/table", "legacy-bucket", "db/table/data/"},
		{"s3://bucket/warehouse/db/table", "bucket", "warehouse/db/table/data/"},
	}
	for _, tc := range cases {
		bucket, prefix, ok := parseS3Location(tc.location)
		if !ok {
			t.Fatalf("parseS3Location(%q): expected ok=true", tc.location)
		}
		if bucket != tc.wantBucket || prefix != tc.wantPrefix {
			t.Fatalf("parseS3Location(%q) = (%q, %q), want (%q, %q)",
				tc.location, bucket, prefix, tc.wantBucket, tc.wantPrefix)
		}
	}
}

func TestParseS3LocationRejectsUnrelatedSchemes(t *testing.T) {
	for _, location := range []string{
		"hdfs://namenode/warehouse/db/table",
		"gs://lake-bucket/events",
		"file:///tmp/warehouse/events",
	} {
		if _, _, ok := parseS3Location(location); ok {
			t.Fatalf("parseS3Location(%q): expected ok=false", location)
		}
	}
}

func TestIsExternalDataFileTrueForAFileInTheTableRoot(t *testing.T) {
	// #618: a Redshift UNLOAD file registered into the table root (not under data/) is
	// exactly the fragile pattern this flag exists to catch.
	if !isExternalDataFile(
		"s3://acme-lake-gold/gold/revenue/t/0000_part_00.parquet",
		"s3://acme-lake-gold/gold/revenue/t",
	) {
		t.Fatal("expected a file outside data/ to be flagged external")
	}
}

func TestIsExternalDataFileFalseForAFileUnderData(t *testing.T) {
	if isExternalDataFile(
		"s3://acme-lake-gold/gold/revenue/t/data/00001-0-abc.parquet",
		"s3://acme-lake-gold/gold/revenue/t",
	) {
		t.Fatal("expected a file under data/ not to be flagged external")
	}
}

func TestIsExternalDataFileIsSchemeAgnostic(t *testing.T) {
	// A file referenced as s3:// against a table located at s3a:// is still "under data/" --
	// the scheme-equivalence normalizeS3Path already handles for orphan comparison.
	if isExternalDataFile(
		"s3://acme-lake-gold/gold/revenue/t/data/00001-0-abc.parquet",
		"s3a://acme-lake-gold/gold/revenue/t",
	) {
		t.Fatal("expected scheme mismatch alone not to make a data/ file external")
	}
	if !isExternalDataFile(
		"s3://acme-lake-gold/gold/revenue/t/0000_part_00.parquet",
		"s3a://acme-lake-gold/gold/revenue/t",
	) {
		t.Fatal("expected a file outside data/ to be flagged external across schemes")
	}
}

func TestIsExternalDataFileUnknownForUnsupportedLocations(t *testing.T) {
	// Non-S3 locations can't be evaluated this way -- treat as "not external" (unknown),
	// not a false positive, same as parseS3Location's own unsupported-location handling.
	if isExternalDataFile(
		"hdfs://namenode/warehouse/db/table/data/00001-0-abc.parquet",
		"hdfs://namenode/warehouse/db/table",
	) {
		t.Fatal("expected a non-S3 location to never be flagged external")
	}
}

func TestAggregateFromFixtureFlagsExternalFiles(t *testing.T) {
	req := &protocol.AggregateFixtureRequest{
		SchemaName: "demo",
		TableName:  "events",
		Location:   "s3://bucket/warehouse/t",
		Records: []protocol.AggregateFixtureRecord{
			{SizeBytes: 10 * mb, Content: "DATA", FilePath: "s3://bucket/warehouse/t/0000_part_00.parquet"},
			{SizeBytes: 20 * mb, Content: "DATA", FilePath: "s3://bucket/warehouse/t/data/00001-0-abc.parquet"},
		},
	}

	resp := AggregateFromFixture(req)

	if !resp.OK {
		t.Fatalf("expected OK response, got error: %v", resp.Error)
	}
	if !resp.HasExternalFiles {
		t.Fatal("expected has_external_files=true")
	}
	if resp.ExternalFilesCount != 1 {
		t.Fatalf("expected external_files_count=1, got %d", resp.ExternalFilesCount)
	}
	if resp.ExternalFilesBytes != 10*mb {
		t.Fatalf("expected external_files_bytes=%d, got %d", 10*mb, resp.ExternalFilesBytes)
	}
}

func TestAggregateFromFixtureDoesNotFlagFilesOnlyUnderData(t *testing.T) {
	req := &protocol.AggregateFixtureRequest{
		SchemaName: "demo",
		TableName:  "events",
		Location:   "s3://bucket/warehouse/t",
		Records: []protocol.AggregateFixtureRecord{
			{SizeBytes: 20 * mb, Content: "DATA", FilePath: "s3://bucket/warehouse/t/data/00001-0-abc.parquet"},
		},
	}

	resp := AggregateFromFixture(req)

	if !resp.OK {
		t.Fatalf("expected OK response, got error: %v", resp.Error)
	}
	if resp.HasExternalFiles {
		t.Fatal("expected has_external_files=false")
	}
	if resp.ExternalFilesCount != 0 || resp.ExternalFilesBytes != 0 {
		t.Fatalf("expected zero external files/bytes, got count=%d bytes=%d",
			resp.ExternalFilesCount, resp.ExternalFilesBytes)
	}
}
