import pytest

from ibi.core.maintenance import maintenance
from ibi.telegram import runner


def test_shared_directory_lock_and_legacy_import(tmp_path):
    assert runner.maintenance is maintenance
    with pytest.raises(ValueError, match="interrupted work"), maintenance(tmp_path):
        with pytest.raises(TimeoutError, match="Maintenance lock busy"), runner.maintenance(
            tmp_path, timeout=0
        ):
            pytest.fail("overlapping maintenance acquired the directory lock")
        raise ValueError("interrupted work")
    with runner.maintenance(tmp_path, timeout=0):
        pass
