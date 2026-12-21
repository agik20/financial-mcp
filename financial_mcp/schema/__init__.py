"""Flexible schema profiling and mapping for financial datasets.

Modules:
- profiler.py   — detect CSV dialect (delimiter, encoding) and profile columns
- aliases.py    — canonical alias table for source column names
- mapper.py     — automatic + explicit source-to-canonical column mapping
- normalizer.py — per-column normalization (dates, amounts, types, IDs)
- capability.py — reusable capability requirement registry + profile computation
"""
