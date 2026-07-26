from __future__ import annotations

import os
from functools import lru_cache

from .base import StorageProvider
from .r2 import R2Storage

_PROVIDERS: dict[str, type[StorageProvider]] = {"r2": R2Storage}


@lru_cache(maxsize=1)
def get_storage() -> StorageProvider:
    name = os.environ.get("STORAGE_PROVIDER", "r2")
    return _PROVIDERS.get(name, R2Storage)()
