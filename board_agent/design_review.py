"""Compatibility shim.

The two incompatible parsers that used to live here are gone; everything now
goes through :mod:`board_agent.eda_parser`.  This module keeps the old import
path working for external callers.
"""
from .eda_parser import (  # noqa: F401
    AmbiguousDesignator,
    EPSILON,
    ParseError,
    ordered,
    parse_document,
    parse_epro,
    parse_files,
    parse_path,
    summarize_design,
    summarize_document,
)

__all__ = ["AmbiguousDesignator", "EPSILON", "ParseError", "ordered", "parse_document",
           "parse_epro", "parse_files", "parse_path", "summarize_design",
           "summarize_document"]
