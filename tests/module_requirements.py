"""Skip a test of a module that is not in this tree.

Some modules live in repositories of their own and reach the tree only in an
image built with them (``NETSANCTUM_EXTERNAL_MODULES``); there these tests run.
"""

import unittest
from importlib.util import find_spec


def requires_modules(*module_ids: str):
    missing = [module_id for module_id in module_ids if find_spec(f"app.modules.{module_id}") is None]
    return unittest.skipIf(missing, f"not in this tree: {', '.join(missing)}")
