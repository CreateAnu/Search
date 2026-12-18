"""Settings you are most likely to tweak, plus the status words stored in the state file."""
from __future__ import annotations


# --------------------------------------------------------------------------
# Settings you will most likely want to tweak
# --------------------------------------------------------------------------
# The instruction sent to the vision model. Edit freely, or override it per
# run with --prompt / --prompt-file.
DEFAULT_PROMPT = (
    "Describe this image the way a person would describe it to a friend, in one "
    "or two plain sentences. Start with the main subject and what it is doing, "
    "then the setting. Mention distinctive colors only if they stand out. "
    "Describe only what can be seen. Do not start with 'This image shows'. No preamble."
)

IMAGE_EXTS = "jpg,jpeg,png,webp,gif,bmp,tif,tiff"
MAX_LIMIT = 100
DRIVE_API_URL = "https://www.googleapis.com/drive/v3"

# Statuses stored in the state file
PROPOSED, RENAMED, DESCRIBED, SKIPPED, REJECTED, ERROR = (
    "proposed", "renamed", "described", "skipped", "rejected", "error",
)
RENAME_PENDING = "rename pending"   # in a record's reason (target "both"): description written, rename cut off - the next run finishes it
EXISTING = "<existing>"  # owner marker for names that already exist on the remote
