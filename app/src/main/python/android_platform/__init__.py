"""ARES POS on Android: the glue between the Android app (Kotlin) and the unchanged Windows `pos` package.

Nothing in `pos/` is edited. This package starts the server with Android paths and replaces the few
Windows-only functions from the outside (see patches.py). The build checks every replaced function
against the release zip, so a Windows release that renames one fails the Android build loudly.
"""

PLATFORM_VERSION = "0.1.0"
