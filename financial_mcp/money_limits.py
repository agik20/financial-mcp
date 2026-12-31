"""Financial value limits shared by normalization and Elasticsearch mapping."""

ELASTICSEARCH_LONG_MIN = -(1 << 63)
ELASTICSEARCH_LONG_MAX = (1 << 63) - 1

SUBUNIT_DECIMAL_PLACES = 2
SUBUNIT_SCALING_FACTOR = 10 ** SUBUNIT_DECIMAL_PLACES

# 64 characters comfortably covers a signed 64-bit amount with two fractional
# digits, grouping separators, a currency prefix, and scientific notation.
# A positive Decimal exponent above 18 necessarily exceeds the signed-long
# amount range when its coefficient is nonzero. Legacy whole-unit parsing
# rounds fractions, so negative exponents are allowed through -64; together
# with the token and digit limits this keeps Decimal context precision bounded.
MAX_AMOUNT_TOKEN_CHARS = 64
MAX_AMOUNT_POSITIVE_EXPONENT = 18
MAX_AMOUNT_NEGATIVE_EXPONENT = 64
MAX_AMOUNT_SIGNIFICANT_DIGITS = 64
