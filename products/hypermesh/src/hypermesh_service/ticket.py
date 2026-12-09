"""Compatibility import for the Hypermesh family ticket package."""
import sys
import hypermesh_ticket as _implementation

sys.modules[__name__] = _implementation
