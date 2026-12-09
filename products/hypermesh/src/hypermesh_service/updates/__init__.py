"""Signed agent-update relay.

Storage access stays behind ``ArtifactStore``. The Azure user-delegation
adapter is one implementation. The open-source split can swap it without
pulling blob credentials into core.
"""
