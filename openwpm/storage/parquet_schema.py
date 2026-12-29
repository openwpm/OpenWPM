"""Arrow schema for our ArrowProvider.py, built from schema.py"""

from .schema import TABLES

PQ_SCHEMAS = {table.name: table.arrow() for table in TABLES}
