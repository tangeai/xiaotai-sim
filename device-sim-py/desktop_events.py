"""Small local status channel from the device process to its desktop window."""

import json
import os
import sys

WORKER_ENV = "XIAOTAI_DESKTOP_WORKER"
PREFIX = "@xiaotai-ui "


def emit(**fields):
    if os.environ.get(WORKER_ENV) == "1":
        sys.stdout.write(PREFIX + json.dumps(fields, ensure_ascii=True) + "\n")
        sys.stdout.flush()
