"""Extension-related signals."""

from __future__ import annotations

from django.dispatch import Signal


#: A signal fired when an extension is disabled.
#:
#: Args:
#:     extension (djblets.extensions.extension.Extension):
#:         The extension that was disabled.
extension_disabled = Signal()


#: A signal fired when an extension is enabled.
#:
#: Args:
#:     extension (djblets.extensions.extension.Extension):
#:         The extension that was enabled.
extension_enabled = Signal()


#: A signal fired when an extension is initialized.
#:
#: Version Changed:
#:     6.2:
#:     Added the ``extension`` argument.
#:     * Deprecated the ``ext_class`` argument.
#:
#: Args:
#:     extension (djblets.extensions.extension.Extension):
#:         The extension instance that was initialized.
#:
#:         Version Added:
#:             6.2
#:
#:     ext_class (djblets.extensions.extension.Extension):
#:         The extension instance that was initialized.
#:
#:         Deprecated:
#:             6.2:
#:             This was improperly-named, and replaced by ``extension``.
#:             There are no current plans to remove this, but signal
#:             handlers should use the new argument instead.
extension_initialized = Signal()


#: A signal fired when an extension is uninitialized.
#:
#: Version Changed:
#:     6.2:
#:     * Added the ``extension`` argument.
#:     * Deprecated the ``ext_class`` argument.
#:
#: Args:
#:     extension (djblets.extensions.extension.Extension):
#:         The extension instance that was initialized.
#:
#:         Version Added:
#:             6.2
#:
#:     ext_class (djblets.extensions.extension.Extension):
#:         The extension instance that was uninitialized.
#:
#:         Deprecated:
#:             6.2:
#:             This was improperly-named, and replaced by ``extension``.
#:             There are no current plans to remove this, but signal
#:             handlers should use the new argument instead.
extension_uninitialized = Signal()


#: A signal fired when an extension's settings are saved.
settings_saved = Signal()
