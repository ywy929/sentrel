"""Vendor secrets live in the server's environment, never in the database.

An integration stores only a reference (``credential_ref``); the secret is the environment
variable ``SENTREL_VENDOR_SECRET_<ref>``. Nothing here logs or returns a secret to the API.
"""

import os

PREFIX = "SENTREL_VENDOR_SECRET_"


def resolve(ref: str) -> str | None:
    """The secret for ``ref``, or ``None`` when the variable is unset or empty."""
    return os.environ.get(PREFIX + ref) or None
