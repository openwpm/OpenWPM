from pathlib import Path
from typing import Dict

import pyarrow.parquet as pq
import pytest

from openwpm.storage.local_storage import LocalArrowProvider
from openwpm.storage.storage_providers import TableName
from test.storage.test_values import dt_test_values

pytestmark = pytest.mark.pyonly


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs, expected",
    [({}, "ZSTD"), ({"compression": "snappy"}, "SNAPPY")],
)
async def test_codec_of_written_files(
    tmp_path: Path, test_values: dt_test_values, kwargs: Dict[str, str], expected: str
) -> None:
    provider = LocalArrowProvider(tmp_path, **kwargs)
    await provider.init()
    record = test_values[0][TableName("site_visits")]
    visit_id = record["visit_id"]
    await provider.store_record(TableName("site_visits"), visit_id, record)
    token = await provider.finalize_visit_id(visit_id)
    await provider.flush_cache()
    assert token is not None
    await token
    await provider.shutdown()

    (file,) = (tmp_path / "site_visits").glob("*.parquet")
    column = pq.ParquetFile(file).metadata.row_group(0).column(0)
    assert column.compression == expected


def test_unsupported_codec_fails_at_construction(tmp_path: Path) -> None:
    with pytest.raises(Exception, match="(?i)compression|codec"):
        LocalArrowProvider(tmp_path, compression="bz2")
