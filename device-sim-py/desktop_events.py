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


def emit_contacts(kind, contacts):
    if kind == "call":
        contacts = [contact for contact in contacts
                    if contact.get("type") != "voip" and not contact.get("wx_open_id")]
    emit(contacts_kind=kind, contacts=[
        {"name": contact.get("remark") or contact.get("device_id") or "",
         "target": contact.get("wx_open_id") or contact.get("device_id"),
         "offline": not contact.get("wx_open_id") and contact.get("online") is False}
        for contact in contacts if contact.get("wx_open_id") or contact.get("device_id")
    ])
