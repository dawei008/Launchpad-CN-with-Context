# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The functions a grant that restricts tables or columns may call.

A function can read what its argument names: ``query_to_xml('select ...')`` runs
the query in the string, ``table_to_xml('customers', ...)`` reads the table. The
statement's tree shows a string there, so the table and column checks of a
restricted grant see nothing. A block list names the functions known to do this
(:mod:`coa_common.sql_safety`); it cannot name the ones a database upgrade, an
extension or a user-defined function adds. So for a caller whose grant carries
a table allowlist or a column denylist the rule is turned around: only a
function listed here runs, everything else is refused.

Listed are functions whose result depends on their arguments alone (and, for
the date and random families, on the clock or a random source): aggregates,
window functions, arithmetic, strings, dates, JSON, arrays, type conversion.
Not listed, on purpose: anything that takes a query, a table, a file or a
connection as text, anything that reports on the session or the server, and
anything that calls out of the database.

Two lists, because sqlglot reads a call in one of two ways:

* ``ALLOWED_TYPED_FUNCTIONS``: sqlglot node types (``Upper``, ``DateTrunc``).
  The type says what the function is in every dialect.
* ``ALLOWED_PLAIN_FUNCTIONS``: names sqlglot keeps as written. The same name
  reaches every engine unchanged, so a name is listed only when it is a pure
  built-in, or does not exist, in each engine the product runs SQL on.

How the lists are kept, and what to check before adding a name:
``docs/cn/interfaces/sql-function-policy.md``.
"""

from __future__ import annotations

from typing import Any

from .sql_safety import UNREADABLE_FUNCTION_NAME, is_readable_function_name, sql_function_name, sql_function_qualifiers


def _names(text: str) -> frozenset[str]:
    """The names in ``text``, one per word: the lists below stay readable at a few hundred entries each."""
    return frozenset(text.split())


ALLOWED_TYPED_FUNCTIONS = _names(
    """
Abs Acos Acosh AddMonths And AnyValue ApproxDistinct ApproxPercentileAccumulate ApproxPercentileCombine
ApproxPercentileEstimate ApproxQuantile ApproxQuantiles ApproxTopK ApproxTopKAccumulate ApproxTopKCombine
ApproxTopKEstimate ApproxTopSum ApproximateSimilarity ArgMax ArgMin Array ArrayAgg ArrayAll ArrayAny ArrayAppend
ArrayCompact ArrayConcat ArrayConcatAgg ArrayConstructCompact ArrayContains ArrayContainsAll ArrayDistinct
ArrayExcept ArrayFilter ArrayFirst ArrayInsert ArrayIntersect ArrayLast ArrayMax ArrayMin ArrayOverlaps
ArrayPosition ArrayPrepend ArrayRemove ArrayRemoveAt ArrayReverse ArraySize ArraySlice ArraySort ArraySum
ArrayToString ArrayUnionAgg ArrayUniqueAgg ArraysZip Ascii Asin Asinh Atan Atan2 Atanh Avg Base64DecodeBinary
Base64DecodeString Base64Encode BitLength BitmapBitPosition BitmapBucketNumber BitmapConstructAgg BitmapCount
BitmapOrAgg BitwiseAndAgg BitwiseCount BitwiseOrAgg BitwiseXorAgg Booland Boolnot Boolor BoolxorAgg ByteLength
Case Cast CastToStrType Cbrt Ceil CheckJson CheckXml Chr CityHash64 Coalesce CodePointsToBytes
CodePointsToString Collate Collation Compress Concat ConcatWs ConnectByRoot Contains Convert ConvertTimezone
ConvertToCharset Corr Cos Cosh CosineDistance Cot Coth Count CountIf CovarPop CovarSamp Csc Csch CumeDist
CurrentDate CurrentDatetime CurrentTime CurrentTimestamp CurrentTimestampLTZ CurrentTimezone Date DateAdd
DateBin DateDiff DateFromParts DateFromUnixDate DateStrToDate DateSub DateToDateStr DateToDi DateTrunc Datetime
DatetimeAdd DatetimeDiff DatetimeSub DatetimeTrunc Day DayOfMonth DayOfWeek DayOfWeekIso DayOfYear Dayname
Decode DecodeCase DecompressBinary DecompressString Decrypt DecryptRaw Degrees DenseRank DiToDate DotProduct Elt
Encode Encrypt EncryptRaw EndsWith EqualNull EuclideanDistance Exists Exp Explode ExplodingGenerateSeries
Extract Factorial FarmFingerprint First FirstValue Flatten Float64 Floor Format FromBase FromBase32 FromBase64
FromISO8601Timestamp GenerateDateArray GenerateSeries GenerateTimestampArray Generator GetExtract Getbit
Greatest GroupConcat Grouping GroupingId HashAgg Hex HexDecodeString Hll Hour If Initcap Inline Int64 IsArray
IsAscii IsInf IsNan IsNullValue JSONArray JSONArrayAgg JSONArrayAppend JSONArrayContains JSONArrayInsert
JSONBContains JSONBContainsAllTopKeys JSONBContainsAnyTopKeys JSONBDeleteAtPath JSONBExists JSONBExtract
JSONBExtractScalar JSONBObjectAgg JSONBool JSONCast JSONExists JSONExtract JSONExtractArray JSONExtractScalar
JSONFormat JSONKeys JSONKeysAtDepth JSONObject JSONObjectAgg JSONRemove JSONSet JSONStripNulls JSONType
JSONValueArray JarowinklerSimilarity JustifyDays JustifyHours JustifyInterval Kurtosis Lag Last LastDay
LastValue LaxBool LaxFloat64 LaxInt64 LaxString Lead Least Left Length Levenshtein List Ln Localtime
Localtimestamp Log LogicalAnd LogicalOr Lower LowerHex MD5 MD5Digest MD5NumberLower64 MD5NumberUpper64
MakeInterval ManhattanDistance Map MapCat MapContainsKey MapDelete MapFromEntries MapInsert MapKeys MapPick
MapSize MatchAgainst Max Median Min Minhash MinhashCombine Minute Mode Month Monthname MonthsBetween NextDay
Normal Normalize NthValue Ntile Nullif NumberToStr Nvl2 ObjectAgg ObjectInsert ObjectTransform Or Overlay Pad
ParseBignumeric ParseDatetime ParseIp ParseJSON ParseNumeric ParseTime ParseUrl PercentRank PercentileCont
PercentileDisc Pi Posexplode PosexplodeOuter Pow PreviousDay Quantile Quarter Radians Rand Randn Randstr
RangeBucket RangeN Rank Reduce RegDomain RegexpCount RegexpExtract RegexpExtractAll RegexpFullMatch RegexpILike
RegexpInstr RegexpLike RegexpReplace RegexpSplit RegrAvgx RegrAvgy RegrCount RegrIntercept RegrR2 RegrSlope
RegrSxx RegrSxy RegrSyy RegrValx RegrValy Repeat Replace Reverse Right Round RowNumber RtrimmedLength SHA
SHA1Digest SHA2 SHA2Digest SafeAdd SafeConvertBytesToString SafeDivide SafeMultiply SafeNegate SafeSubtract Sec
Sech Second Seq1 Seq2 Seq4 Seq8 Sign Sin Sinh Skewness SortArray Soundex SoundexP123 Space Split SplitPart Sqrt
StDistance StPoint StandardHash StarMap StartsWith Stddev StddevPop StddevSamp StrPosition StrToDate StrToMap
StrToTime StrToUnix String StringToArray StripNullValue Strtok StrtokToArray Struct StructExtract Stuff
Substring SubstringIndex Sum Systimestamp Tan Tanh Time TimeAdd TimeDiff TimeFromParts TimeSlice TimeStrToDate
TimeStrToTime TimeStrToUnix TimeSub TimeToStr TimeToTimeStr TimeToUnix TimeTrunc Timestamp TimestampAdd
TimestampDiff TimestampFromParts TimestampLtzFromParts TimestampSub TimestampTrunc TimestampTzFromParts ToArray
ToBase32 ToBase64 ToBinary ToBoolean ToChar ToCodePoints ToDays ToDecfloat ToDouble ToMap ToNumber ToVariant
Transform Translate Trim Trunc Try TryBase64DecodeBinary TryBase64DecodeString TryCast TryHexDecodeBinary
TryHexDecodeString TryToDecfloat TsOrDiToDi TsOrDsAdd TsOrDsDiff TsOrDsToDate TsOrDsToDateStr TsOrDsToDatetime
TsOrDsToTime TsOrDsToTimestamp Typeof Unhex Unicode Uniform UnixDate UnixMicros UnixMillis UnixSeconds UnixToStr
UnixToTime UnixToTimeStr Unnest Upper UtcDate UtcTime UtcTimestamp Uuid VarMap Variance VariancePop Week
WeekOfYear WeekStart WidthBucket XMLElement XMLGet Xor Year YearOfWeek YearOfWeekIso Zipf _ExplodeOuter
"""
)

# sqlglot function types that were looked at and left off the list above, with
# the reason. A type in neither set is refused as well; the test that compares
# both sets with the installed sqlglot fails when an upgrade adds one, so that
# it is looked at before anybody depends on it.
REVIEWED_REFUSED_TYPED_FUNCTIONS = _names(
    """
AIAgg AIClassify AIEmbed AIForecast AIGenerate AISimilarity AISummarizeAgg Anonymous AnonymousAggFunc Apply
Columns CombinedAggFunc CombinedParameterizedAgg CurrentAccount CurrentAccountName CurrentAvailableRoles
CurrentCatalog CurrentClient CurrentDatabase CurrentIpAddress CurrentOrganizationName CurrentOrganizationUser
CurrentRegion CurrentRole CurrentRoleType CurrentSchema CurrentSchemas CurrentSecondaryRoles CurrentSession
CurrentStatement CurrentTransaction CurrentUser CurrentUserId CurrentVersion CurrentWarehouse FeaturesAtTime
GapFill GenerateBool GenerateDouble GenerateEmbedding GenerateInt GenerateTable GenerateText Host JSONTable
MLForecast MLTranslate NetFunc NextValueFor ObjectId OpenJSON ParameterizedAgg Predict ReadCSV ReadParquet
SafeFunc Search SearchIp SessionUser ToFile VectorSearch XMLTable
"""
)

ALLOWED_PLAIN_FUNCTIONS = _names(
    """
abbrev acosd adddate addtime aes_decrypt aes_encrypt age all_match any_match approx_median approx_most_frequent
approx_percentile approx_percentile_cont approx_percentile_disc approx_set arbitrary area array_dims array_fill
array_flatten array_histogram array_lower array_ndims array_positions array_replace array_sample array_shuffle
array_to_json array_to_tsvector array_union array_upper arrays_overlap asind at_timezone atan2d atand atn2 bar
beta_cdf bin bin_to_uuid bing_tile bing_tile_at bing_tile_coordinates bing_tile_polygon bing_tile_quadkey
bing_tile_zoom_level bing_tiles_around bit_and bit_count bit_or bit_xor bitwise_and bitwise_left_shift
bitwise_not bitwise_or bitwise_right_shift bitwise_right_shift_arithmetic bitwise_xor bound_box box bpcharcmp
broadcast btrim bttext_pattern_cmp can_json_parse cardinality casefold center char2hexint charset checksum
checksum_agg circle classifier codepoint coercibility color combinations contains_sequence conv convert_from
convert_to convert_tz convex_hull_agg cosd cosine_similarity cotd count_big crc32 crc32c curdate curtime
date_bucket date_cmp date_cmp_timestamp date_cmp_timestamptz date_format date_parse date_part date_part_year
date_subtract dateadd datediff datediff_big datename datepart datetime2fromparts datetimefromparts
datetimeoffsetfromparts datetrunc dexp diagonal diameter difference dlog1 dlog10 dow doy e element_at
empty_approx_set enum_first enum_last enum_range eomonth erf erfc every export_set family field find_in_set
fnv_hash format_bytes format_datetime format_number format_pico_time from_base64url from_big_endian_32
from_big_endian_64 from_days from_encoded_polyline from_hex from_ieee754_32 from_ieee754_64 from_iso8601_date
from_iso8601_timestamp_nanos from_unixtime from_unixtime_nanos from_utf8 gamma gcd generate_subscripts
geomcollection geometric_mean geometry_collect_agg geometry_from_hadoop_shape geometry_invalid_reason
geometry_nearest_points geometry_to_bing_tiles geometry_union geometry_union_agg geometrycollection
get_array_length get_byte get_format getdate getutcdate great_circle_distance hamming_distance hash_counts
height histogram hmac_md5 hmac_sha1 hmac_sha256 hmac_sha512 hostmask human_readable_seconds iff index inet_aton
inet_merge inet_ntoa inet_same_family infinity intersection_cardinality interval_cmp inverse_beta_cdf
inverse_normal_cdf is_finite is_infinite is_json_scalar is_uuid isclosed isdate isempty isfinite isjson isnull
isopen jaccard_index json_agg json_agg_strict json_array json_array_elements json_array_elements_text
json_array_get json_array_length json_arrayagg json_build_array json_build_object json_contains
json_contains_path json_depth json_each json_each_text json_exists json_extract_path json_insert json_length
json_merge json_merge_patch json_merge_preserve json_modify json_object_agg json_object_agg_strict
json_object_agg_unique json_object_agg_unique_strict json_object_keys json_overlaps json_path_exists
json_populate_record json_populate_recordset json_pretty json_query json_quote json_replace json_scalar
json_schema_valid json_schema_validation_report json_search json_serialize json_serialize_to_varbyte json_size
json_storage_free json_storage_size json_to_record json_to_recordset json_to_tsvector json_typeof json_unquote
json_valid json_value jsonb_agg jsonb_agg_strict jsonb_array_elements jsonb_array_elements_text
jsonb_array_length jsonb_build_array jsonb_build_object jsonb_each jsonb_each_text jsonb_extract_path
jsonb_extract_path_text jsonb_insert jsonb_object jsonb_object_agg jsonb_object_agg_strict
jsonb_object_agg_unique jsonb_object_agg_unique_strict jsonb_object_keys jsonb_path_exists jsonb_path_exists_tz
jsonb_path_match jsonb_path_match_tz jsonb_path_query jsonb_path_query_array jsonb_path_query_array_tz
jsonb_path_query_first jsonb_path_query_first_tz jsonb_path_query_tz jsonb_populate_record
jsonb_populate_record_valid jsonb_populate_recordset jsonb_pretty jsonb_set jsonb_set_lax jsonb_strip_nulls
jsonb_to_record jsonb_to_recordset jsonb_to_tsvector jsonb_typeof lcm levenshtein_distance lgamma line
line_interpolate_point line_interpolate_points line_locate_point linestring listagg lower_inc lower_inf lseg
luhn_check macaddr8_set7bit make_date make_set make_set_digest make_time make_timestamp make_timestamptz
makedate maketime map_agg map_concat map_entries map_filter map_union map_values map_zip_with masklen
match_number mbrcontains mbrcoveredby mbrcovers mbrdisjoint mbrequals mbrintersects mbroverlaps mbrtouches
mbrwithin merge merge_set_digest microsecond mid millisecond min_scale multilinestring multimap_agg
multimap_from_entries multipoint multipolygon multirange multirange_minus_multi murmur3 murmur3_32_hash nan
netmask network next ngrams none_match normal_cdf npoints nullifzero num_nonnulls num_nulls numeric_histogram
numnode oct octet_length octetindex ord parse parse_data_size parse_duration parse_ident path pclose period_add
period_diff permute phraseto_tsquery plainto_tsquery point polygon popen prev product qdigest_agg querytree
quote quote_ident quote_literal quote_nullable radius random_bytes random_normal range_agg range_intersect_agg
range_merge range_minus_multi ratio_to_report reduce_agg regexp_match regexp_matches regexp_position
regexp_split_to_array regexp_split_to_table regexp_substr render replicate rgb row row_to_json scale sec_to_time
sequence set_bit set_byte set_masklen setweight sha224 sha384 shuffle simplify_geometry sind slice slope
smalldatetimefromparts spatial_partitioning spatial_partitions split_to_array split_to_map split_to_multimap
spooky_hash_v2_32 spooky_hash_v2_64 square st_area st_asbinary st_asgeojson st_astext st_aswkb st_aswkt
st_buffer st_buffer_strategy st_centroid st_collect st_contains st_convexhull st_crosses st_difference
st_dimension st_disjoint st_distance_sphere st_endpoint st_envelope st_equals st_exteriorring st_frechetdistance
st_geohash st_geomcollfromtext st_geomcollfromtxt st_geomcollfromwkb st_geometrycollectionfromtext
st_geometrycollectionfromwkb st_geometryfromtext st_geometryfromwkb st_geometryn st_geometrytype
st_geomfromgeojson st_geomfromtext st_geomfromwkb st_hausdorffdistance st_interiorringn st_intersection
st_intersects st_isclosed st_isempty st_issimple st_isvalid st_latfromgeohash st_latitude st_length
st_linefromtext st_linefromwkb st_lineinterpolatepoint st_lineinterpolatepoints st_linestringfromtext
st_linestringfromwkb st_longfromgeohash st_longitude st_makeenvelope st_mlinefromtext st_mlinefromwkb
st_mpointfromtext st_mpointfromwkb st_mpolyfromtext st_mpolyfromwkb st_multilinestringfromtext
st_multilinestringfromwkb st_multipointfromtext st_multipointfromwkb st_multipolygonfromtext
st_multipolygonfromwkb st_numgeometries st_numinteriorring st_numinteriorrings st_numpoints st_overlaps
st_pointatdistance st_pointfromgeohash st_pointfromtext st_pointfromwkb st_pointn st_polyfromtext st_polyfromwkb
st_polygonfromtext st_polygonfromwkb st_simplify st_srid st_startpoint st_swapxy st_symdifference st_touches
st_transform st_union st_validate st_within st_x st_y std stdevp strcmp string_to_table strip strrpos strtol
subarray subdate subtime switchoffset sysdate sysdatetime sysdatetimeoffset sysutcdatetime tand tdigest_agg
textlen theta_sketch_cardinality theta_sketch_union time_format time_to_sec timediff timestamp_cmp
timestamp_cmp_date timestamp_cmp_timestamptz timestampadd timestamptz_cmp timestamptz_cmp_date
timestamptz_cmp_timestamp timezone timezone_hour timezone_minute title_case to_ascii to_base to_base64url
to_big_endian_32 to_big_endian_64 to_bin to_date to_encoded_polyline to_geometry to_ieee754_32 to_ieee754_64
to_iso8601 to_json to_jsonb to_milliseconds to_oct to_seconds to_spherical_geography to_timestamp to_tsquery
to_tsvector to_unixtime to_utf8 todatetimeoffset transform_keys transform_values trim_array trim_scale try_parse
ts_delete ts_filter ts_headline ts_rank ts_rank_cd tsquery_phrase tsvector_to_array uncompress
uncompressed_length unicode_assigned unistr unix_timestamp upper_inc upper_inf url_decode url_encode
url_extract_fragment url_extract_host url_extract_parameter url_extract_path url_extract_port
url_extract_protocol url_extract_query uuid_extract_timestamp uuid_extract_version uuid_to_bin uuidv4 uuidv7
value_at_quantile values_at_quantiles var varp websearch_to_tsquery weekday weight_string width
wilson_interval_lower wilson_interval_upper with_timezone word_stem xmlagg xxhash64 yearweek yow zeroifnull zip
zip_with
"""
)


def unlisted_function(node: Any) -> str | None:
    """What to call ``node`` in a refusal when a restricted grant may not run it; None when it is listed.

    ``node`` is any sqlglot function node. A call qualified by a schema
    (``reporting.net_revenue(...)``) is refused whatever its name: the name then
    belongs to that schema, not to the engine's built-ins.
    """
    name = sql_function_name(node)
    if name is None:
        type_name = type(node).__name__
        return None if type_name in ALLOWED_TYPED_FUNCTIONS else type_name
    if not is_readable_function_name(name):
        return UNREADABLE_FUNCTION_NAME
    qualifiers = sql_function_qualifiers(node)
    if qualifiers:
        return ".".join([*qualifiers, name])
    return None if name in ALLOWED_PLAIN_FUNCTIONS else name
