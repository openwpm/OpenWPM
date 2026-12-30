"""Read what extract.py wrote."""
import json
from functools import lru_cache
import pandas as pd, pyarrow as pa, pyarrow.parquet as pq
from common import HERE

EXT = HERE / "ext"


def table(name, t, columns=None):
    parts = []
    for f in sorted((EXT / name / t).glob("*.parquet")):
        x = pq.read_table(f, columns=columns)
        if x.num_rows:
            parts.append(x)
    schema = {}
    for x in parts:  # a column that is empty in one shard has no type there
        for f in x.schema:
            if f.name not in schema or pa.types.is_null(schema[f.name]):
                schema[f.name] = f.type
    out = []
    for x in parts:
        x = x.select(list(schema)).cast(pa.schema(list(schema.items())))
        out.append(x)
    x = pa.concat_tables(out)
    x = pa.table({c: x[c].combine_chunks().dictionary_encode() if pa.types.is_string(x[c].type) or pa.types.is_large_string(x[c].type) else x[c] for c in x.column_names})
    return x.to_pandas()


@lru_cache(None)
def final(name):
    """The visit to use per site: the first ok one. Status rule of v0.39.0 on both sides:
    GetCommand and FinalizeCommand ok; incomplete_visits is ignored (v0.39.0 lists good visits)."""
    v = table(name, "visits")
    v["start"] = pd.to_datetime(v.dtg.astype(str), errors="coerce")
    return v[v.ok].sort_values("start").drop_duplicates("site").set_index("site")
