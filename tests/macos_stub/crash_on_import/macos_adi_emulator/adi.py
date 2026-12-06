# pyright: reportAttributeAccessIssue=false
"""A segmentation fault while the emulator module is imported."""

import faulthandler

faulthandler._sigsegv()
