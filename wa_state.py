"""Atomic JSON state store for WhatsApp notifier state."""

from __future__ import annotations

import json
import logging
import os

logger = logging.getLogger(__name__)

SENT_PATH = "state/sent.json"
PENDING_PATH = "state/pending.json"


def load(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as exc:
        logger.warning("wa_state: cannot read %s: %s", path, exc)
        return {}
    if not isinstance(data, dict):
        logger.warning("wa_state: %s is not a JSON object; ignoring", path)
        return {}
    return data


def save(path: str, data: dict) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)
