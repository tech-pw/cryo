package scanstats

import (
	"net/url"
	"strings"
)

// s3Schemes mirrors cryo.scanner.orphans._S3_SCHEMES: s3a/s3n are the Hadoop/Spark-ecosystem
// conventions for the exact same bucket/key structure as s3://, common for tables written via
// Spark rather than AWS-native tooling.
var s3Schemes = map[string]struct{}{"s3": {}, "s3a": {}, "s3n": {}}

// normalizeS3Path mirrors cryo.scanner.orphans._normalize_s3_path: a scheme-agnostic
// "bucket/key" form for equality comparison only, so a file referenced with a different S3
// scheme string than the table's own location doesn't falsely compare as different.
func normalizeS3Path(path string) string {
	parsed, err := url.Parse(path)
	if err != nil {
		return path
	}
	if _, ok := s3Schemes[parsed.Scheme]; ok {
		return parsed.Host + "/" + strings.TrimLeft(parsed.Path, "/")
	}
	return path
}

// parseS3Location mirrors cryo.scanner.orphans.parse_s3_location: bucket + data-prefix from a
// table location URI. Returns ok=false for a scheme parseS3Location does not recognize.
func parseS3Location(location string) (bucket, dataPrefix string, ok bool) {
	parsed, err := url.Parse(location)
	if err != nil {
		return "", "", false
	}
	if _, isS3 := s3Schemes[parsed.Scheme]; !isS3 {
		return "", "", false
	}
	prefix := strings.TrimLeft(parsed.Path, "/")
	if prefix != "" && !strings.HasSuffix(prefix, "/") {
		prefix += "/"
	}
	if prefix != "" {
		dataPrefix = prefix + "data/"
	} else {
		dataPrefix = "data/"
	}
	return parsed.Host, dataPrefix, true
}

// isExternalDataFile mirrors cryo.scanner.orphans.is_external_data_file (#618): whether a data
// file's path falls outside <tableLocation>/data/. Non-S3 locations can't be evaluated this
// way and are treated as "not external" (unknown), never as a false positive.
func isExternalDataFile(filePath, tableLocation string) bool {
	bucket, dataPrefix, ok := parseS3Location(tableLocation)
	if !ok {
		return false
	}
	normalizedFile := normalizeS3Path(filePath)
	expectedPrefix := bucket + "/" + dataPrefix
	return !strings.HasPrefix(normalizedFile, expectedPrefix)
}
