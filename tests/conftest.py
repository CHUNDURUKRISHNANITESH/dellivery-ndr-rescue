from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.brands import seed_brand_configs
from app.config import get_settings
from app.db import get_session_factory, reset_db_engine


@pytest.fixture()
def isolated_db(tmp_path):
    db_file = tmp_path / "test.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file.as_posix()}"
    os.environ["ENABLE_EVAL_HOOKS"] = "true"
    os.environ["ENABLE_TMS_POLLER"] = "false"
    get_settings.cache_clear()
    reset_db_engine(f"sqlite:///{db_file.as_posix()}")
    with get_session_factory()() as db:
        seed_brand_configs(db)
        yield db
    reset_db_engine(None)
