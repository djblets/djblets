"""Extension manager class for supporting extensions to an application."""

from __future__ import annotations

import atexit
import errno
import inspect
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import traceback
import warnings
from contextlib import contextmanager
from importlib import import_module, reload
from typing import TYPE_CHECKING
from weakref import WeakSet, WeakValueDictionary

import importlib_metadata
from django.apps.registry import apps
from django.conf import LazySettings, settings
from django.contrib.admin.sites import AdminSite
from django.core.files import locks
from django.urls import include, path, reverse
from django.utils.module_loading import module_has_submodule
from django.utils.translation import gettext as _
from packaging.version import InvalidVersion, Version, parse as parse_version
from pipeline.conf import settings as pipeline_settings
from typelets.symbols import UNSET

from djblets.deprecation import RemovedInDjblets80Warning

try:
    from django_evolution.evolve import Evolver
except ImportError:
    Evolver = None

from djblets.cache.synchronizer import GenerationSynchronizer
from djblets.deprecation import RemovedInDjblets90Warning
from djblets.extensions.errors import (DisablingExtensionError,
                                       EnablingExtensionError,
                                       InstallExtensionError,
                                       InstallExtensionMediaError,
                                       InvalidExtensionError)
from djblets.extensions.extension import Extension, ExtensionInfo
from djblets.extensions.models import RegisteredExtension
from djblets.extensions.signals import (extension_disabled,
                                        extension_enabled,
                                        extension_initialized,
                                        extension_uninitialized)
from djblets.template.caches import (clear_template_caches,
                                     clear_template_tag_caches)
from djblets.urls.resolvers import DynamicURLResolver

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence
    from types import ModuleType
    from typing import Any

    from django.apps import AppConfig
    from typelets.symbols import Unsettable

    from djblets.extensions.extension import (CSSBundleConfigs,
                                              ExtensionMiddlewareCallable,
                                              JSBundleConfigs)


logger = logging.getLogger(__name__)

_extension_managers: WeakValueDictionary[int, ExtensionManager] = \
    WeakValueDictionary()


#: A lock for changes to the app registry made by extension managers.
#:
#: Version Added:
#:     6.2
_app_registry_lock = threading.RLock()


#: The app configs we last installed in the app registry.
#:
#: This is shared by all extension managers. A single list of installed apps
#: is shared across all extensions across all extension managers, which are
#: then managed on the stack.
#:
#: This value is used to tell if the managed list is still on the top of the
#: installed apps stack, and will be ``None`` if there's no entry.
#:
#: Version Added:
#:     6.2
_app_registry_configs: (Mapping[str, AppConfig] | None) = None


#: The extension managers that have apps in the app registry.
#:
#: This is tracked separately from the list of registered extension managers,
#: since a manager may still be in use after it's been unregistered (such as
#: by unit tests that reuse a manager across tests).
#:
#: Version Added:
#:     6.2
_app_registry_managers: WeakSet[ExtensionManager] = WeakSet()


class _ThreadBatchState(threading.local):
    """Thread-local state for tracking a batch of extension changes.

    This is used to track whether a batch of changes is actively being
    managed and whether the sync generation number needs to be bumped.

    Version Added:
        6.2
    """

    ######################
    # Instance variables #
    ######################

    #: Whether the extension update batch is actively in progress.
    active: bool

    #: Whether the apps registry needs to be synced.
    needs_app_registry_sync: bool

    #: Whether the sync generation number is ready to be bumped.
    needs_sync_gen_bump: bool

    def __init__(self) -> None:
        """Initialize the batch state."""
        super().__init__()

        self.active = False
        self.needs_app_registry_sync = False
        self.needs_sync_gen_bump = False


class SettingListWrapper:
    """Wraps list-based settings to provide management and ref counting.

    This can be used instead of direct access to a list in Django
    settings to ensure items are never added more than once, and only
    removed when nothing needs it anymore.

    Each item in the list is ref-counted. The initial items from the
    setting are populated and start with a ref count of 1. Adding items
    will increment a ref count for the item, adding it to the list
    if it doesn't already exist. Removing items reduces the ref count,
    removing when it hits 0.
    """

    def __init__(
        self,
        setting_name: str,
        display_name: str,
        parent_dict: (dict[str, Any] | LazySettings | None) = None,
    ) -> None:
        """Initialize the settings wrapper.

        Args:
            setting_name (str):
                The name of the setting. This is the key in either
                ``parent_dict`` or ``settings``.

            display_name (str):
                The display name of the setting, for use in error output.

            parent_dict (dict, optional):
                The dictionary containing the setting. If not set, this
                will fall back to ``settings``.
        """
        self.setting_name = setting_name
        self.display_name = display_name
        self.ref_counts = {}

        parent_dict = parent_dict or settings

        if isinstance(parent_dict, dict):
            self.setting = parent_dict[setting_name]
        else:
            self.setting = getattr(parent_dict, setting_name)

        if isinstance(self.setting, tuple):
            self.setting = list(self.setting)

            if isinstance(parent_dict, dict):
                parent_dict[setting_name] = self.setting
            else:
                setattr(parent_dict, setting_name, self.setting)

        for item in self.setting:
            self.ref_counts[item] = 1

    def add(
        self,
        item: Any,
    ) -> None:
        """Add an item to the setting.

        If the item is already in the list, it won't be added again.
        The ref count will just be incremented.

        If it's a new item, it will be added to the list with a ref count
        of 1.

        Args:
            item (object):
                The item to add.
        """
        if item in self.ref_counts:
            self.ref_counts[item] += 1
        else:
            assert item not in self.setting, \
                ("Extension's %s %s is already in %s in settings, with "
                 "ref count of 0."
                 % (self.display_name, item, self.setting_name))

            self.ref_counts[item] = 1
            self.setting.append(item)

    def add_list(
        self,
        items: list[Any],
    ) -> None:
        """Add a list of items to the setting.

        Args:
            item (list of object):
                The list of items to add.
        """
        for item in items:
            self.add(item)

    def remove(
        self,
        item: Any,
    ) -> bool:
        """Remove an item from the setting.

        The item's ref count will be decremented. If it hits 0, it will
        be removed from the list.

        Args:
            item (object):
                The item to remove.

        Returns:
            bool:
            ``True`` if the item was removed from the list. ``False`` if it
            was left in due to still having a reference.
        """
        assert item in self.ref_counts, \
            ("Extension's %s %s is missing a ref count."
             % (self.display_name, item))
        assert item in self.setting, \
            ("Extension's %s %s is not in %s in settings"
             % (self.display_name, item, self.setting_name))

        if self.ref_counts[item] == 1:
            # This is the very last reference to this item in the list. We
            # can now safely remove it from the list and inform the caller.
            del self.ref_counts[item]
            self.setting.remove(item)

            return True
        else:
            # There's still more references to this item in the list. We can't
            # remove it yet.
            self.ref_counts[item] -= 1

            return False

    def remove_list(
        self,
        items: list[Any],
    ) -> list[Any]:
        """Remove a list of items from the setting.

        Args:
            items (list of object):
                The list of items to remove.

        Returns:
            list of object:
            The list of items that were removed (or that did not exist in
            the list).
        """
        removed_items: list[Any] = []

        for item in items:
            try:
                removed = self.remove(item)
            except ValueError:
                # This may have already been removed. Ignore the error.
                removed = True

            if removed:
                removed_items.append(item)

        return removed_items


class ExtensionManager:
    """A manager for all extensions.

    ExtensionManager manages the extensions available to a project. It can
    scan for new extensions, enable or disable them, determine dependencies,
    install into the database, and uninstall.

    An installed extension is one that has been installed by a Python package
    on the system.

    A registered extension is one that has been installed and information then
    placed in the database. This happens automatically after scanning for
    an installed extension. The registration data stores whether or not it's
    enabled, and stores various pieces of information on the extension.

    An enabled extension is one that is actively enabled and hooked into the
    project.

    Each project should have one ExtensionManager.

    Projects can set :py:attr:`enabled_by_default_extension_ids` (or
    ``settings.EXTENSIONS_ENABLED_BY_DEFAULT``) to a list of extension IDs
    (class names) that should be automatically enabled when their registrations
    are first created. This will ensure that those extensions will default to
    being enabled. If an administrator later disables the extension, it won't
    automatically re-renable unless the registration is removed.

    They can also set :py:attr:`always_enabled_extension_ids` (or
    ``settings.EXTENSIONS_ALWAYS_ENABLED``) to a list of extension IDs that
    should be enabled and cannot be disabled.

    Version Changed:
        6.1:
        * Added support for always-enabled extensions.
        * Added an attribute for enabled-by-default extensions (this was
          previously only able to be set via a global setting).
    """

    #: A set of extension IDs that are always enabled.
    #:
    #: These extension IDs cannot be disabled, and considered a core part
    #: of the product.
    #:
    #: This is populated by overriding this variable or setting
    #: ``settings.EXTENSIONS_ALWAYS_ENABLED``.
    #:
    #: Version Added:
    #:     6.1
    always_enabled_extension_ids: Unsettable[set[str]] = UNSET

    #: A set of extension IDs that should be enabled by default.
    #:
    #: These extension IDs can be manually disabled, unless they're also
    #: listed in :py:attr:`always_enabled_extension_ids`.
    #:
    #: This is populated by overriding this variable or setting
    #: ``settings.EXTENSIONS_ENABLED_BY_DEFAULT``.
    #:
    #: Any extension IDs listed in :py:attr:`always_enabled_extension_ids`
    #: will be listed here automatically.
    #:
    #: Version Added:
    #:     6.1
    enabled_by_default_extension_ids: Unsettable[set[str]] = UNSET

    #: Whether to explicitly install static media files from packages.
    #:
    #: By default, we install static media files if
    #: :django:setting:`PRODUCTION` is ``True``. Subclasses can override this
    #: to factor in other settings, if needed.
    should_install_static_media = getattr(settings, 'PRODUCTION',
                                          not settings.DEBUG)

    #: The key in the settings indicating the last known configured version.
    #:
    #: This setting is used to differentiate the version of an extension
    #: installed locally on a system and the last version that completed
    #: database-related installation/upgrade steps.
    #:
    #: This should not be changed by subclasses, and generally is not needed
    #: outside of this class.
    VERSION_SETTINGS_KEY = '_extension_installed_version'

    _MEDIA_LOCK_SLEEP_TIME_SECS = 1

    ######################
    # Instance variables #
    ######################

    #: Extension middleware, ordered by dependencies.
    #:
    #: Type:
    #:     list of callable
    middleware_classes: list[ExtensionMiddlewareCallable]

    #: The IDs of extensions whose apps are in the app registry.
    #:
    #: Version Added:
    #:     6.2
    _app_extension_ids: set[str]

    #: Per-thread state for batching changes to extension state.
    #:
    #: Version Added:
    #:     6.2
    _batch_state: _ThreadBatchState

    #: A mapping of extension ID to extension classes.
    _extension_classes: dict[str, type[Extension]]

    #: A mapping of extension ID to extension class instances.
    _extension_instances: dict[str, Extension]

    #: The URL to the extension list.
    _extension_list_url: str | None

    #: A mapping of extension ID to error message.
    _load_errors: dict[str, str]

    #: The generation synchronizer.
    _gen_sync: GenerationSynchronizer | None

    def __init__(
        self,
        key: str,
        *,
        delay_init: (bool | None) = None,
    ) -> None:
        """Initialize the extension manager.

        Version Changed:
            7.0:
            Added the ``delay_init`` argument.

        Args:
            key (str):
                A key that's unique to this extension manager instance. It
                must also be the same key used to look up Python entry points.

            delay_init (bool, optional):
                Whether to delay initializing parts of the ExtensionManager
                which require database access.

                This will become a required argument in Djblets 8.0.

                Version Added:
                    7.0
        """
        self.key = key

        self._extension_classes = {}
        self._extension_instances = {}
        self._load_errors = {}

        # State synchronization
        self._gen_sync = None
        self._load_lock = threading.Lock()
        self._shutdown_lock = threading.Lock()
        self._batch_state = _ThreadBatchState()

        if not delay_init:
            self.init()

            if delay_init is None:
                RemovedInDjblets90Warning.warn(
                    'The delay_init parameter to ExtensionManager will become '
                    'mandatory in Djblets 9.')

        self.dynamic_urls = DynamicURLResolver()
        self._extension_list_url = None

        self.middleware_classes = []

        # Wrap the INSTALLED_APPS and TEMPLATE_CONTEXT_PROCESSORS settings
        # to allow for ref-counted add/remove operations.
        self._installed_apps_setting = SettingListWrapper('INSTALLED_APPS',
                                                          'installed app')
        self._app_extension_ids = set()

        self._context_processors_setting = SettingListWrapper(
            'context_processors',
            'context processor',
            parent_dict=settings.TEMPLATES[0]['OPTIONS'])

        instance_id = id(self)
        _extension_managers[instance_id] = self

    def init(self) -> None:
        """Initialize parts of the manager which require database access.

        This can either be explicitly called, or will be called as part of
        :py:meth:`load`.

        Version Added:
            7.0
        """
        if self._gen_sync is None:
            self._gen_sync = GenerationSynchronizer(
                f'extensionmgr:{self.key}:gen')

    def get_url_patterns(self) -> list[DynamicURLResolver]:
        """Return the URL patterns for the Extension Manager.

        This should be included in the root urlpatterns for the site.

        Returns:
            list:
            The list of URL patterns for the Extension Manager.
        """
        return [self.dynamic_urls]

    def is_expired(self) -> bool:
        """Returns whether or not the extension state is possibly expired.

        Extension state covers the lists of extensions and each extension's
        configuration. It can expire if the state synchronization value
        falls out of cache or is changed.

        Each ExtensionManager has its own state synchronization cache key.

        Returns:
            bool:
            Whether the state has expired.
        """
        assert self._gen_sync is not None
        return self._gen_sync.is_expired()

    def clear_sync_cache(self) -> None:
        """Clear the extension synchronization state.

        This will force every process to reload the extension list and
        settings.
        """
        assert self._gen_sync is not None
        self._gen_sync.clear()

    def get_absolute_url(self) -> str:
        """Return an absolute URL to the view for listing extensions.

        By default, this simply looks up the "extension-list" URL.

        Subclasses can override this to provide a more specific URL, but should
        take care to cache the result in order to avoid unwanted lookups caused
        by URL resolver cache flushes.

        Returns:
            str:
            The URL to the extension list view.
        """
        if not self._extension_list_url:
            self._extension_list_url = reverse('extension-list')

        assert self._extension_list_url is not None

        return self._extension_list_url

    def get_can_disable_extension(
        self,
        extension_or_id: Unsettable[
            RegisteredExtension |
            Extension |
            str
        ] = UNSET,
        /,
        registered_extension: Unsettable[RegisteredExtension] = UNSET,
    ) -> bool:
        """Return whether an extension registration can be disabled.

        Extension registrations and their instances can only be disabled if
        a matching extension class and instance is found, if they're enabled
        or have a load error, and if all dependent extensions can also be
        disabled.

        Version Changed:
            6.1:
            * This now accepts a registered extension, an extension instance,
              or an extension ID.

            * This now checks dependent extensions.

        Args:
            extension_or_id (djblets.extensions.models.RegisteredExtension or
                             djblets.extensions.extension.Extension or
                             str):
                The extension registration, instance, or ID to check.

            registered_extension (djblets.extensions.models.
                                  RegisteredExtension):
                Legacy argument name for ``extension``, if passing via
                keyword argument.

                This is deprecated and will be removed in Djblets 8.

        Returns:
            bool:
            ``True`` if the extension can be disabled. ``False`` if it cannot.
        """
        if registered_extension is not UNSET:
            RemovedInDjblets80Warning.warn(
                'The registered_extension keyword argument passed to '
                'get_can_disable_extension() is deprecated. Please pass as '
                'a positional argument. This will be required in Djblets 8.'
            )

            # Just override anything that may have been passed for
            # extension_or_id.
            extension_or_id = registered_extension
        elif extension_or_id is UNSET:
            # Raise what Python would normally raise if missing an argument.
            raise TypeError(
                "get_can_disable_extension() missing 1 required positional "
                "argument: 'extension_or_id'"
            )

        extension_id = self._get_extension_id(extension_or_id)

        if extension_id in self._get_always_enabled_extension_ids():
            # This is an always-enabled extension, and cannot be disabled.
            return False

        if (self.get_enabled_extension(extension_id) is None and
            extension_id not in self._load_errors):
            # This extension isn't currently enabled and isn't in an error
            # state from a previous enable attempt.
            return False

        # Check the extensions that depend on this one. If any of them
        # cannot be disabled, don't allow disabling this one.
        for dependent_id in self.get_dependent_extensions(extension_id,
                                                          enabled_only=True):
            if not self.get_can_disable_extension(dependent_id):
                return False

        return True

    def get_can_enable_extension(
        self,
        registered_extension: RegisteredExtension,
    ) -> bool:
        """Return whether an extension can be enabled.

        Extensions can only be enabled if already disabled.

        Args:
            registered_extension (djblets.extensions.models.
                                  RegisteredExtension):
                The registered extension entry representing the extension.

        Returns:
            bool:
            ``True`` if the extension can be enabled. ``False`` if it cannot.
        """
        return (
            registered_extension.extension_class is not None and
            self.get_enabled_extension(registered_extension.class_name) is None
        )

    def get_enabled_extension(
        self,
        extension_id: str,
    ) -> Extension | None:
        """Return an enabled extension for the given exetnsion ID.

        Args:
            extension_id (str):
                The ID of the extension.

        Returns:
            djblets.extensions.extension.Extension:
            The extension matching the given ID, if enabled. If disabled or
            not found, ``None`` will be returned.
        """
        return self._extension_instances.get(extension_id)

    def get_enabled_extensions(self) -> list[Extension]:
        """Return a list of all enabled extensions.

        Returns:
            list of djblets.extensions.extension.Extension:
            All extension instances currently enabled.
        """
        return list(self._extension_instances.values())

    def get_installed_extensions(self) -> list[type[Extension]]:
        """Return a list of all installed extension classes.

        Returns:
            list of type:
            All extension classes currently registered.
        """
        return list(self._extension_classes.values())

    def get_installed_extension(
        self,
        extension_id: str,
    ) -> type[Extension]:
        """Return the installed extension class with the given extension ID.

        The extension class must be available on the system and must be
        importable.

        Args:
            extension_id (str):
                The ID of the extension.

        Returns:
            type:
            The extension class matching the ID.

        Raises:
            djblets.extensions.errors.InvalidExtensionError:
                The extension could not be found.
        """
        try:
            return self._extension_classes[extension_id]
        except KeyError:
            raise InvalidExtensionError(extension_id)

    def get_dependent_extensions(
        self,
        dependency_extension_id: str,
        *,
        enabled_only: bool = False,
    ) -> list[str]:
        """Return a list of all extension IDs requiring an extension.

        Results are not guaranteed to be in any particular order.

        Version Changed:
            6.1:
            Added the ``enabled_only`` argument.

        Args:
            dependency_extension_id (str):
                The ID of the extension to retrieve dependents for.

            enabled_only (bool, optional):
                Whether to filter by enabled extensions.

                Version Added:
                    6.1

        Returns:
            list of str:
            The list of extension IDs requiring this extension.

        Raises:
            djblets.extensions.errors.InvalidExtensionError:
                The extension could not be found.
        """
        # This will raise InvalidExtensionError if not found.
        dependency = self.get_installed_extension(dependency_extension_id)

        extension_candidates: Iterable[tuple[str, Extension | type[Extension]]]

        if enabled_only:
            extension_candidates = self._extension_instances.items()
        else:
            extension_candidates = self._extension_classes.items()

        return [
            extension_id
            for extension_id, extension in extension_candidates
            if (extension_id != dependency_extension_id and
                dependency in extension.info.requirements)
        ]

    def enable_extension(
        self,
        extension_id: str,
    ) -> Extension | None:
        """Enable an extension.

        Enabling an extension will install any data files the extension
        may need, any tables in the database, perform any necessary
        database migrations, and then will start up the extension.

        If the extension is already enabled, this will do nothing.

        After enabling the extension, the
        :py:data:`djblets.extensions.signals.extension_enabled` signal will be
        emitted.

        Args:
            extension_id (str):
                The ID of the extension to enable.

        Returns:
            djblets.extensions.extension.Extension:
            The extension instance.

        Raises:
            djblets.extensions.errors.EnablingExtensionError:
                There was an error enabling an extension. The error
                information will be provided.

            djblets.extensions.errors.InvalidExtensionError:
                The extension could not be found.
        """
        if extension_id in self._extension_instances:
            # It's already enabled.
            return None

        try:
            ext_class = self._extension_classes[extension_id]
        except KeyError:
            if extension_id in self._load_errors:
                raise EnablingExtensionError(
                    _('There was an error loading this extension'),
                    self._load_errors[extension_id],
                    needs_reload=True)

            raise InvalidExtensionError(extension_id)

        with self._batch_changes():
            # Enable the extension's dependencies.
            for requirement_id in ext_class.requirements:
                self.enable_extension(requirement_id)

            extension = self._init_extension(ext_class)

            # Mark this extension as enabled for future threads/processes.
            ext_class.registration.enabled = True
            ext_class.registration.save()

            # Begin updating the settings and synchronization information so
            # that this process and others will update to use the extension's
            # features.
            clear_template_caches()
            self._bump_sync_gen()
            self._recalculate_middleware()

        extension_enabled.send_robust(sender=self, extension=extension)

        return extension

    def disable_extension(
        self,
        extension_id: str,
        *,
        force: bool = False,
    ) -> None:
        """Disable an extension.

        Disabling an extension will remove any data files the extension
        installed and then shut down the extension and all of its hooks.

        It will not delete any data from the database.

        After disabling the extension, the
        :py:data:`djblets.extensions.signals.extension_disabled` signal will be
        emitted.

        Version Changed:
            6.1:
            * Always-enabled extensions cannot be disabled.
            * Added the ``force`` argument.

        Args:
            extension_id (str):
                The ID of the extension to disable.

            force (bool, optional):
                Force disabling the extension.

                This will disable the extension even if it's an always-enabled
                extension. It's intended for use during shutdown.

                Version Added:
                    6.1

        Raises:
            djblets.extensions.errors.InvalidExtensionError:
                The extension could not be found.
        """
        with self._batch_changes():
            has_load_error = extension_id in self._load_errors

            if not has_load_error:
                try:
                    extension = self._extension_instances[extension_id]
                except KeyError:
                    # It's not enabled.
                    return

                if (not force and
                    not self.get_can_disable_extension(extension_id)):
                    raise DisablingExtensionError(_(
                        'This extension cannot be disabled.'
                    ))

                registration = extension.registration

                # Disable each of the extensions that depends on this
                # extension.
                dependent_extensions = self.get_dependent_extensions(
                    extension_id,
                    enabled_only=True,
                )

                for dependent_id in dependent_extensions:
                    try:
                        self.disable_extension(dependent_id,
                                               force=force)
                    except DisablingExtensionError as e:
                        logger.warning(
                            'Cannot disable the dependent extension %r: %s',
                            dependent_id, e,
                        )

                self._uninstall_extension(extension)
                self._uninit_extension(extension)
                self._unregister_static_bundles(extension)
            else:
                extension = None
                del self._load_errors[extension_id]

                if extension_id in self._extension_classes:
                    # The class was loadable, so it just couldn't be
                    # instantiated. Update the registration on the class.
                    ext_class = self._extension_classes[extension_id]
                    registration = ext_class.registration
                else:
                    registration = RegisteredExtension.objects.get(
                        class_name=extension_id)

            registration.enabled = False
            registration.save(update_fields=['enabled'])

            clear_template_caches()
            self._bump_sync_gen()
            self._recalculate_middleware()

        if extension is not None:
            extension_disabled.send_robust(sender=self,
                                           extension=extension)

    def install_extension(
        self,
        install_url: str,
        package_name: str,
    ) -> None:
        """Install an extension from a remote source.

        This will attempt to install or upgrade an extension package using
        :command:`easy_install`.

        Deprecated:
            3.3:
            This support has been removed. It's never worked quite right,
            didn't keep up with modern Python Wheel packages, and was
            previously documented as not being fully-supported.

        Args:
            install_url (str):
                The URL of the package to install.

            package_name (str):
                The name of the package being installed.

        Raises:
            djblets.extensions.errors.InstallExtensionError:
                Always raised to indicate support is unavailable.
        """
        # This did not go through a deprecation cycle, but the implementation
        # is too risky to keep around in the current form. This was never
        # fully supported.
        raise InstallExtensionError(
            'install_extension() has not fully worked in a long time, and '
            'does not work in modern environments. Support is unavailable.')

    def load(
        self,
        full_reload: bool = False,
    ) -> None:
        """Load information on all extensions on the system.

        This will begin looking up all extensions on the system, adding
        registration entries and enabling any that were previously enabled.

        If the extension manager has already been loaded, additional loads
        will bring the extensions in sync with the database and with any
        new extensions installed on the local system. Any new or newly-enabled
        extensions will be initialized, any removed or newly-disabled
        extensions will be shut down, and any extensions that have had
        settings changes will be re-initialized. Other extensions are left
        alone.

        This method is designed to be thread-safe. Only one load across threads
        can occur at once.

        Version Changed:
            6.2:
            A full reload is no longer necessary to sync the local extension
            state to the database.

        Args:
            full_reload (bool, optional):
                If ``True``, a full reload will be performed, disabling all
                enabled extensions, clearing all state, and re-loading
                all extension data.
        """
        if self._gen_sync is None:
            self.init()

        # Load extensions in a lock so multiple threads don't all try to load
        # at the same time.
        with self._load_lock:
            # Load all extensions in a batch, and make sure not to bump the
            # sync generation number. We very well may be loading in response
            # to another process bumping this, so we don't want to bump it
            # again.
            #
            # Failure to do this can result in a loop where the number gets
            # bumped by every process/thread reacting to another
            # process/thread bumping the number, resulting in massive
            # slowdown and errors.
            with self._batch_changes(bump_sync_gen=False):
                self._load_extensions(full_reload=full_reload)

    def shutdown(self) -> None:
        """Shut down the extension manager and all of its extensions.

        This method is designed to be thread-safe. Only one shutdown across
        threads can occur at once.
        """
        with self._shutdown_lock:
            self._clear_extensions()

    def _load_extensions(
        self,
        full_reload: bool = False,
    ) -> None:
        """Load information on all extension on the system.

        This is responsible for the bulk of the work for loading extensions,
        storing registration information and enabling any extensions that need
        to be enabled. It's called by :py:meth:`load` in the thread lock and
        should not otherwise be called directly.

        Args:
            full_reload (bool, optional):
                If ``True``, a full reload will be performed, disabling all
                enabled extensions, clearing all state, and re-loading
                all extension data.
        """
        if full_reload:
            # We're reloading everything, so nuke all the cached copies.
            self._clear_extensions()
            clear_template_caches()

        # Clear any load errors. Any extensions that would have had a load
        # error will be retried, and if it fails again, a new load error
        # will be recorded.
        self._load_errors = {}

        extension_classes = self._extension_classes
        extensions_changed: bool = False

        found_extensions, found_registrations = self._discover_extensions()

        always_enabled = self._get_always_enabled_extension_ids()
        extension_instances = self._extension_instances
        ext_classes_to_init: list[type[Extension]] = []
        extension_ids_to_uninit: list[str] = []
        extension_ids_to_reinit: list[str] = []

        # Now we have all the RegisteredExtension instances. Go through
        # and find the ones we need to initialize, re-initialize, or shut
        # down.
        for class_name, registered_ext in found_registrations.items():
            ext_class = found_extensions[class_name]
            extension_id = ext_class.id

            # Grab a copy of the extension's previous registration. We're
            # going to need to compare settings to see if anything has
            # changed before deciding whether we need to deal with the
            # extension.
            old_registered_ext = getattr(ext_class, 'registration', None)
            ext_class.registration = registered_ext

            if (not registered_ext.enabled and
                extension_id in always_enabled):
                # This extension should always be on. Force it to be enabled
                # so it'll initialize, and save that back out to the database.
                registered_ext.enabled = True
                registered_ext.save(update_fields=('enabled',))

            if registered_ext.enabled:
                # The extension was marked as enabled in the database. If
                # it's not already enabled in the extension manager, queue
                # it to be enabled.
                extension = extension_instances.get(extension_id)

                if extension is None:
                    # This is a newly-enabled extension. Queue it to be
                    # initialized.
                    ext_classes_to_init.append(ext_class)
                elif (old_registered_ext is not None and
                      registered_ext.settings != old_registered_ext.settings):
                    # This extension's settings were changed by another
                    # process. We'll need to re-initialize it so that it can
                    # start fresh with the new settings.
                    extension_ids_to_reinit.append(extension_id)
                    ext_classes_to_init.append(ext_class)
            elif extension_id in extension_instances:
                # This extension was disabled by another process. Prepare to
                # shut it down here.
                extension_ids_to_uninit.append(extension_id)

        # Look for any extensions that are tracked but no longer available.
        # They may have been uninstalled or unavailable for some reason.
        # We'll mark them to be shut down, but otherwise keep their state
        # alone in case it's a temporary issue.
        #
        # Our missing extensions will be any classes we know about that
        # weren't found.
        #
        # Then if there are any, only those that are currently enabled
        # will be uninitialized.
        missing_extension_ids = (extension_classes.keys() -
                                 found_extensions.keys())

        if missing_extension_ids:
            extension_ids_to_uninit.extend(missing_extension_ids &
                                           extension_instances.keys())

        if extension_ids_to_uninit:
            # Include any extensions directly or indirectly depending on the
            # ones we're uninitializing. These will be ordered so that
            # dependents are uninitialized first.
            extension_ids_to_uninit = list(self._iter_dependent_ids_tree_for(
                extension_ids_to_uninit,
            ))

        if extension_ids_to_reinit:
            # Re-initialize these extensions and any that may directly or
            # indirectly depend on them, so that we can be sure that we're
            # working with up-to-date state.
            all_extension_ids_to_reinit = self._iter_dependent_ids_tree_for(
                extension_ids_to_reinit,
                seen_ids=set(extension_ids_to_uninit),
            )

            # Reset the list of extension IDs so we can populate them with
            # the ordered list from the dependency tree.
            extension_ids_to_reinit = []

            for dependent_id in all_extension_ids_to_reinit:
                # This extension isn't being uninitialized or re-initialized
                # as part of an enabled or settings state change, but it does
                # depend on one that's being re-initialized, so include it in
                # our list.
                dependent = extension_instances[dependent_id]
                ext_classes_to_init.append(type(dependent))
                extension_ids_to_reinit.append(dependent_id)

        if extension_ids_to_uninit or extension_ids_to_reinit:
            # Shut down extensions before initializing any others, so that
            # any app registry updates can happen all at once.
            for extension_id in extension_ids_to_uninit:
                extension = extension_instances[extension_id]

                self._uninit_extension(extension)
                self._unregister_static_bundles(extension)

                if ((registration := found_registrations.get(extension_id)) and
                    registration.enabled):
                    # This requires another extension that's being
                    # uninitialized, and is still enabled in the database.
                    # We'll mark this to be initialized, which will then
                    # fail with a recorded load error due to the missing
                    # dependency. That mirrors the behavior we'd get with
                    # a fresh load.
                    ext_classes_to_init.append(type(extension))

            # Separately, uninit any extensions that are being re-initialized,
            # but keep their static bundles registered.
            for extension_id in extension_ids_to_reinit:
                self._uninit_extension(extension_instances[extension_id])

            extensions_changed = True

        if missing_extension_ids:
            # Stop tracking any extension classes we've removed.
            for extension_id in missing_extension_ids:
                del extension_classes[extension_id]

            extensions_changed = True

        if ext_classes_to_init:
            # Initialize all the enabled extension classes we found.
            #
            # If any fail initialization, they won't be loaded and load
            # errors will be recorded.
            self._init_extensions(ext_classes_to_init)
            extensions_changed = True

        # Now that we have the final list of extensions, we can set the
        # ExtensionInfo.requirements for each extension.
        for ext_class in extension_classes.values():
            requirements: list[type[Extension]] = []

            for requirement_id in ext_class.requirements:
                try:
                    requirements.append(
                        self.get_installed_extension(requirement_id))
                except InvalidExtensionError:
                    logger.warning('Extension %s requires extension %s, '
                                   'which is not installed.',
                                   ext_class.id, requirement_id)

            ext_class.info.requirements = requirements

        # Add the sync generation if it doesn't already exist.
        self._gen_sync.refresh()
        settings.AJAX_SERIAL = self._gen_sync.sync_gen

        if extensions_changed:
            clear_template_caches()
            self._recalculate_middleware()

    def _discover_extensions(
        self,
    ) -> tuple[Mapping[str, type[Extension]],
               Mapping[str, RegisteredExtension]]:
        """Discover all installed extensions and their registrations.

        This will scan for all extensions installed on the system, recording
        load errors for any that couldn't be loaded.

        Each extension will have a registration tracked in the database and
        on the instance. If one doesn't already exist, it will be created.

        Version Added:
            6.2

        Returns:
            tuple:
            A 2-tuple containing:

            Tuple:
                0 (dict):
                    A mapping of extension IDs to extension classes for all
                    the extensions found.

                1 (dict):
                    A mapping of extension IDs to registrations for all the
                    extensions found.
        """
        extension_classes = self._extension_classes

        # Preload all the RegisteredExtension objects
        registered_extensions: dict[str, RegisteredExtension] = {
            registered_ext.class_name: registered_ext
            for registered_ext in RegisteredExtension.objects.all()
        }

        found_extensions: dict[str, type[Extension]] = {}
        found_registrations: dict[str, RegisteredExtension] = {}
        registrations_to_create: list[tuple[str, str]] = []

        for entrypoint in self._entrypoint_iterator():
            registered_ext = None

            try:
                ext_class = entrypoint.load()

                if (not inspect.isclass(ext_class) or
                    not issubclass(ext_class, Extension)):
                    raise ValueError(_('This is not an extension subclass.'))
            except Exception as e:
                logger.exception('Error loading extension %s: %s',
                                 entrypoint.name, e)
                extension_id = f'{entrypoint.module}.{entrypoint.attr}'
                self._store_load_error(extension_id, str(e))

                continue

            # A class's extension ID is its class name. We want to
            # make this easier for users to access by giving it an 'id'
            # variable, which will be accessible both on the class and on
            # instances.
            class_name = f'{ext_class.__module__}.{ext_class.__name__}'
            ext_class.id = class_name

            extension_classes[class_name] = ext_class
            found_extensions[class_name] = ext_class

            # Don't override the info if we've previously loaded this
            # class.
            if not getattr(ext_class, 'info', None):
                ext_class.info = ExtensionInfo.create_from_entrypoint(
                    entrypoint, ext_class)

            registered_ext = registered_extensions.get(class_name)

            if registered_ext:
                found_registrations[class_name] = registered_ext
            else:
                assert entrypoint.dist is not None

                registrations_to_create.append(
                    (class_name, entrypoint.dist.name))

        if registrations_to_create:
            enabled_by_default = self._get_enabled_by_default_extension_ids()

            # Go through each registration we couldn't find and create an
            # entry in the database. These are going to be newly discovered
            # extensions.
            for class_name, ext_name in registrations_to_create:
                if class_name not in found_registrations:
                    # Another process may have registered this since we last
                    # looked, so fetch it if it now exists.
                    registered_ext = RegisteredExtension.objects.get_or_create(
                        class_name=class_name,
                        defaults={
                            'enabled': class_name in enabled_by_default,
                            'name': ext_name,
                        },
                    )[0]

                    found_registrations[class_name] = registered_ext

        return found_extensions, found_registrations

    def _clear_extensions(self) -> None:
        """Clear the entire list of known extensions.

        This will bring the ExtensionManager back to the state where
        it doesn't yet know about any extensions, requiring a re-load.
        """
        with self._batch_changes():
            for extension in self.get_enabled_extensions():
                # Make sure this is actually an enabled extension, and not
                # one that's already been shut down by another instance of
                # this ExtensionManager (which should only happen in tests):
                if hasattr(extension.__class__, 'info'):
                    self._uninit_extension(extension)

        for extension_class in self.get_installed_extensions():
            if hasattr(extension_class, 'info'):
                delattr(extension_class, 'info')

            if hasattr(extension_class, 'registration'):
                delattr(extension_class, 'registration')

        self._extension_classes = {}
        self._extension_instances = {}

    def _init_extensions(
        self,
        ext_classes: Sequence[type[Extension]],
    ) -> None:
        """Initialize a list of extensions.

        Extensions are initialized in batches. Each batch contains the
        extensions whose requirements are already enabled, so every extension
        is guaranteed to be initialized only after the extensions they depend
        on.

        Django apps for all the extensions in a batch are installed at the
        same time, avoiding redundant app cache rebuilds.

        If an extension fails to initialize, it won't be loaded and a load
        error will be recorded. Any extensions directly or indirectly
        depending on this extension will also fail to load with their own
        load errors.

        Version Added:
            6.2

        Args:
            ext_classes (list of type):
                The extension classes to initialize.
        """
        extension_classes = self._extension_classes
        extension_instances = self._extension_instances
        load_errors = self._load_errors
        failed_extension_ids: set[str] = set()
        pending_extensions: dict[str, type[Extension]] = {
            ext_class.id: ext_class
            for ext_class in ext_classes
        }

        while pending_extensions:
            batch: dict[str, type[Extension]] = {}
            skipped = False

            for extension_id, ext_class in list(pending_extensions.items()):
                error: (str | None) = None
                pending = False

                # Go through each requirement for this extension and see
                # if it's available.
                #
                # If it's blocked on a pending extension, this extension will
                # have to wait for another batch.
                #
                # If the dependency failed to load, this extension will also
                # fail with a load error recorded.
                for requirement_id in ext_class.requirements:
                    if requirement_id in extension_instances:
                        # This requirement is enabled, so we can move on.
                        continue

                    if requirement_id in failed_extension_ids:
                        error = _(
                            'Required extension {extension_id} failed to '
                            'initialize.'
                        ).format(extension_id=requirement_id)
                        break
                    elif (requirement_id in pending_extensions or
                          requirement_id in batch):
                        # This requirement will be initialized either later in
                        # this batch or in a following batch.
                        pending = True
                    elif requirement_id not in extension_classes:
                        error = _(
                            'Required extension {extension_id} is not '
                            'installed.'
                        ).format(extension_id=requirement_id)
                        break
                    else:
                        error = _(
                            'Required extension {extension_id} is not enabled.'
                        ).format(extension_id=requirement_id)
                        break

                if error is not None:
                    # This outright failed to load, so record the error and
                    # skip the extension.
                    logger.error(
                        'Unable to initialize extension %s: %s',
                        extension_id, error,
                    )

                    del pending_extensions[extension_id]
                    failed_extension_ids.add(extension_id)
                    load_errors[extension_id] = error
                    skipped = True
                elif not pending:
                    # Add this to the current batch.
                    del pending_extensions[extension_id]
                    batch[extension_id] = ext_class

            if batch:
                # We have a batch of extensions we can load. Try initializing
                # them, recording the IDs of any that failed.
                failed_extension_ids.update(
                    self._init_extension_batch(list(batch.values())),
                )
            elif not skipped:
                # At this point, anything left is either part of a circular
                # dependency or depends on one, so we'll be forced to skip
                # them and record load errors.
                for extension_id in pending_extensions:
                    error = _(
                        "This extension's requirements could not be "
                        "resolved because of circular requirements."
                    )

                    logger.error(
                        'Unable to initialize extension %s: %s',
                        extension_id, error,
                    )

                    load_errors[extension_id] = error

                break

    def _init_extension_batch(
        self,
        ext_classes: Sequence[type[Extension]],
    ) -> set[str]:
        """Initialize a batch of extensions.

        This initializes in the following steps:

        1. Each extension will have its initialization started, setting up
           anything that comes before app registration.

        2. All apps across all the extensions in the batch will be registered
           in Django's app registry.

        3. Initialization will finish for each extension.

        If the apps can't be initialized together, the batch will be aborted
        and they'll instead be initialized one-at-a-time. This will isolate
        any failing extensions and let the others go through initialization
        without any side effects.

        Version Added:
            6.2

        Args:
            ext_classes (list of type):
                The extension classes to initialize.

        Returns:
            set of str:
            The IDs of the extensions that failed to initialize.
        """
        failed_extension_ids: set[str] = set()
        extensions: list[Extension] = []

        # Step 1: Start initializing each extension in the batch.
        for ext_class in ext_classes:
            try:
                extensions.append(self._start_extension_init(ext_class))
            except EnablingExtensionError:
                # This extension failed, so record as a failed extension ID.
                failed_extension_ids.add(ext_class.id)

        if not extensions:
            # No extensions were initialized, so we can bail.
            return failed_extension_ids

        # Step 2: Register all the apps in the Django apps registry.
        new_installed_apps_map: dict[str, list[str]]

        try:
            new_installed_apps_map = \
                self._add_extensions_to_installed_apps(extensions)
        except Exception as e:
            # At least one extension has apps that couldn't be installed.
            # Install them one extension at a time, so we can find the ones
            # at fault and initialize the rest.
            logger.exception(
                'Unable to install apps for a batch of extensions. Trying '
                'each extension separately: %s',
                e,
            )

            new_installed_apps_map = {}

            for extension in extensions:
                try:
                    with self._handle_extension_init_errors(extension):
                        new_installed_apps_map[extension.id] = \
                            self._add_to_installed_apps(extension)
                except EnablingExtensionError:
                    # This extension failed, so record as a failed extension
                    # ID.
                    failed_extension_ids.add(extension.id)

        # Mark the apps as registered for any extension that succeeded.
        for extension in extensions:
            if extension.id in new_installed_apps_map:
                extension.info.apps_registered = True

        # Step 3: Perform final initialization of the extensions.
        for extension in extensions:
            extension_id = extension.id

            if extension_id in failed_extension_ids:
                continue

            try:
                self._finish_extension_init(
                    extension,
                    new_installed_apps=new_installed_apps_map[extension_id],
                )
            except EnablingExtensionError:
                # This extension failed, so record as a failed extension ID.
                failed_extension_ids.add(extension_id)

        return failed_extension_ids

    def _init_extension(
        self,
        ext_class: type[Extension],
    ) -> Extension:
        """Initialize an extension.

        This will register the extension, install any URLs that it may need,
        and make it available in Django's list of apps. It will then notify
        that the extension has been initialized.

        Args:
            ext_class (type):
                The extension's class to initialize.
        """
        extension = self._start_extension_init(ext_class)

        with self._handle_extension_init_errors(extension):
            new_installed_apps = self._add_to_installed_apps(extension)
            extension.info.apps_registered = True

        self._finish_extension_init(
            extension,
            new_installed_apps=new_installed_apps,
        )

        return extension

    def _start_extension_init(
        self,
        ext_class: type[Extension],
    ) -> Extension:
        """Start initializing an extension.

        This will create the extension instance and set up its administration
        site, URLs, and static media bundles.

        It does not set up apps. That's managed as a separate step.

        If this fails, the extension will be uninitialized.

        Version Added:
            6.2

        Args:
            ext_class (type):
                The extension's class to initialize.

        Returns:
            djblets.extensions.extension.Extension:
            The new extension instance.

        Raises:
            djblets.extensions.errors.EnablingExtensionError:
                There was an error initializing the extension.
        """
        extension_id = ext_class.id

        assert extension_id not in self._extension_instances

        try:
            extension = ext_class(extension_manager=self)
        except Exception as e:
            logger.exception('Unable to initialize extension %s: %s',
                             ext_class, e)
            raise EnablingExtensionError(
                _('Error initializing extension: %s') % e,
                self._store_load_error(extension_id, str(e)))

        # If this extension previously failed to load, and has a stored error,
        # clear it.
        try:
            del self._load_errors[extension_id]
        except KeyError:
            pass

        self._extension_instances[extension_id] = extension
        ext_class.instance = extension

        with self._handle_extension_init_errors(extension):
            if extension.has_admin_site:
                try:
                    self._init_admin_site(extension)
                except Exception as e:
                    raise EnablingExtensionError(
                        _("Error setting up extension's administration "
                          "site: %s")
                        % e,
                        self._store_load_error(ext_class.id, str(e)))

            # Installing the urls must occur after _init_admin_site(). The urls
            # for the admin site will not be generated until it is called.
            try:
                self._install_admin_urls(extension)
            except Exception as e:
                raise EnablingExtensionError(
                    _('Error setting up administration URLs: %s') % e,
                    self._store_load_error(ext_class.id, str(e)))

            self._register_static_bundles(extension)

            extension.info.installed = extension.registration.installed
            extension.info.enabled = True

        return extension

    def _finish_extension_init(
        self,
        extension: Extension,
        *,
        new_installed_apps: Sequence[str],
    ) -> None:
        """Finish initializing an extension.

        This must be run after the extension's apps have been registered.

        This will register context processors, install static media, update
        the database if needed, and then notify that the extension has been
        initialized.

        If this fails, the extension will be uninitialized.

        Version Added:
            6.2

        Args:
            extension (djblets.extensions.extension.Extension):
                The extension to finish initializing.

            new_installed_apps (list of str):
                The list of apps installed for the extension.

        Raises:
            djblets.extensions.errors.EnablingExtensionError:
                There was an error initializing the extension.
        """
        ext_class = type(extension)
        extension_id = ext_class.id

        with self._handle_extension_init_errors(extension):
            self._context_processors_setting.add_list(
                extension.context_processors)
            extension.info.context_processors_registered = True

            clear_template_tag_caches()

            try:
                self.install_extension_media(ext_class)
            except InstallExtensionMediaError as e:
                raise EnablingExtensionError(str(e), e.load_error)

            # Check if the version information stored along with the extension
            # is stale. If so, we may need to perform some updates.
            cur_version = ext_class.info.version
            assert cur_version is not None

            if ext_class.registration.installed:
                old_version = extension.settings.get(self.VERSION_SETTINGS_KEY)
            else:
                old_version = None

            parsed_old_version = self._parse_version(old_version)
            parsed_cur_version = self._parse_version(cur_version)

            if parsed_cur_version is None:
                logger.warning('Could not parse the version "%s" for '
                               'extension "%s". This is not a valid Python '
                               'package version. Database upgrades will not '
                               'be performed.',
                               cur_version,
                               extension_id)
            elif (parsed_old_version is None or
                  parsed_old_version < parsed_cur_version):
                # If any models are introduced by this extension, we may need
                # to update the database.
                self._sync_database(ext_class, new_installed_apps)

                # Record this version so we don't update the database again.
                extension.settings.set(self.VERSION_SETTINGS_KEY, cur_version)
                extension.settings.save()
            elif (parsed_old_version is not None and
                  parsed_old_version > parsed_cur_version):
                logger.warning(
                    'The version of the "%s" extension installed '
                    'on the server is older than the version '
                    'recorded in the database! Upgrades will not '
                    'be performed.',
                    ext_class)

            # Mark the extension as installed.
            if not ext_class.registration.installed:
                ext_class.registration.installed = True
                ext_class.registration.save(update_fields=('installed',))

        extension_initialized.send_robust(
            self,
            extension=extension,

            # This is a legacy argument and is deprecated as of Djblets 6.2.
            # Despite its name, this is an extension instance, not a class.
            # New code should use ``extension``.
            #
            # There are no plans to remove this, but it's harmless to keep
            # around for legacy listeners.
            ext_class=extension,
        )

    @contextmanager
    def _handle_extension_init_errors(
        self,
        extension: Extension,
    ) -> Iterator[None]:
        """Handle errors while initializing an extension.

        If an error occurs, the extension will be uninitialized and the
        error will be logged and raised as a
        :py:class:`~djblets.extensions.errors.EnablingExtensionError`.

        Version Added:
            6.2

        Args:
            extension (djblets.extensions.extension.Extension):
                The extension being initialized.

        Context:
            The extension can be initialized.

        Raises:
            djblets.extensions.errors.EnablingExtensionError:
                There was an error initializing the extension.
        """
        ext_class = type(extension)

        try:
            yield
        except EnablingExtensionError as e:
            self._uninit_extension(extension)

            logger.exception('Error initializing extension %s: %s',
                             ext_class.id, e)

            # Raise this as-is.
            raise
        except Exception as e:
            self._uninit_extension(extension)

            logger.exception('Unexpected error initializing extension %s: %s',
                             ext_class.id, e)

            raise EnablingExtensionError(
                _('Unexpected error initializing the extension: %s') % e,
                self._store_load_error(ext_class.id, str(e)))

    def _sync_database(
        self,
        ext_class: type[Extension],
        new_installed_app_names: Sequence[str],
    ) -> None:
        """Synchronize extension-provided models to the database.

        This will create any database tables that need to be created and
        the perform a database migration, if needed.

        This requires that Django Evolution be installed. Otherwise, models
        will not be synced to the database.

        Args:
            ext_class (type):
                The extension class owning the database models.

            new_installed_app_names (list of str):
                The list of new Django app names that are installed by an
                extension.

        Raises:
            djblets.extensions.errors.InstallExtensionError:
                The extension's database entries could not be installed to
                the database or upgraded.
        """
        installed_apps = self._get_app_modules_with_models(
            new_installed_app_names)

        if not installed_apps:
            return

        if not Evolver:
            warnings.warn('Extension database models will not be synced '
                          'to the database. Django Evolution must be '
                          'installed.')
            return

        evolver = Evolver()

        for app in installed_apps:
            evolver.queue_evolve_app(app)

        if evolver.get_evolution_required():
            try:
                evolver.evolve()
            except Exception as e:
                logger.exception('Error evolving extension models for %s: %s',
                                 ext_class.id, e)
                msg = str(e)

                raise InstallExtensionError(
                    msg,
                    self._store_load_error(ext_class.id, msg))

    def _get_app_modules_with_models(
        self,
        app_names: Sequence[str],
    ) -> Sequence[ModuleType]:
        """Return app modules containing models for each app name.

        This will iterate through the list of app names for an extension and
        return the app module for each app that contains models.

        Args:
            app_names (list of str):
                The list of Django app names.

        Returns:
            list of module:
            The list of modules for each app that contains models.
        """
        results: list[ModuleType] = []

        # There's no way of looking up an AppConfig based on the app
        # name, so we'll need to start by building our own map.
        all_app_configs = {
            app_config.name: app_config
            for app_config in apps.get_app_configs()
        }

        for app_name in app_names:
            app_config = all_app_configs[app_name]

            if app_config.models and app_config.models_module:
                results.append(app_config.models_module)

        return results

    def _uninit_extension(
        self,
        extension: Extension,
    ) -> None:
        """Uninitialize the extension.

        This will shut down the extension, remove any URLs, remove it from
        Django's list of apps, and send a signal saying the extension was
        shut down.

        Args:
            extension (djblets.extensions.extension.Extension):
                The extension instance to uninitialize.
        """
        try:
            extension.shutdown()
        except Exception as e:
            logger.exception('Unexpected error shutting down extension %s: %s',
                             extension.id, e)

        if getattr(extension, 'admin_urlpatterns', []):
            try:
                self.dynamic_urls.remove_patterns(extension.admin_urlpatterns)
            except Exception as e:
                logger.exception('Unexpected error removing custom admin URL '
                                 'patterns for extension %s: %s',
                                 extension.id, e)

        if getattr(extension, 'admin_site_urlpatterns', []):
            try:
                self.dynamic_urls.remove_patterns(
                    extension.admin_site_urlpatterns)
            except Exception as e:
                logger.exception('Unexpected error removing AdminSite URL '
                                 'patterns for extension %s: %s',
                                 extension.id, e)

        if hasattr(extension, 'admin_site'):
            del extension.admin_site

        if (extension.info.context_processors_registered and
            extension.context_processors):
            try:
                self._context_processors_setting.remove_list(
                    extension.context_processors)
            except Exception as e:
                logger.exception('Unexpected error unregistering context '
                                 'processors for extension %s: %s',
                                 extension.id, e)

        if extension.info.apps_registered:
            try:
                self._remove_from_installed_apps(extension)
            except Exception as e:
                logger.exception('Unexpected error removing installed app '
                                 'modules for extension %s: %s',
                                 extension.id, e)

        extension.info.enabled = False

        extension_uninitialized.send_robust(
            self,
            extension=extension,

            # This is a legacy argument and is deprecated as of Djblets 6.2.
            # Despite its name, this is an extension instance, not a class.
            # New code should use ``extension``.
            #
            # There are no plans to remove this, but it's harmless to keep
            # around for legacy listeners.
            ext_class=extension,
        )

        del self._extension_instances[extension.id]
        extension.__class__.instance = None

    def _store_load_error(
        self,
        extension_id: str,
        err: str,
    ) -> str:
        """Store and return a load error for the extension ID.

        Arg:
            extension_id (str):
                The ID for the exetnsion.

            err (str):
                The error string.

        Returns:
            str:
            A detailed error message indicating a load failure. This will
            contain the provided error message and a traceback.
        """
        error_details = '%s\n\n%s' % (err, traceback.format_exc())
        self._load_errors[extension_id] = error_details

        return error_details

    def install_extension_media(
        self,
        ext_class: type[Extension],
        force: bool = False,
        max_lock_attempts: int = 10,
    ) -> None:
        """Install extension static media.

        This will check whether we actually need to install extension media,
        based on the presence and version of the locally-stored extension
        media. If media needs to be installed, this will pull it out of the
        extension package and place it in the appropriate static media
        location.

        This is thread-safe. If multiple threads are attempting to install
        extension media at the same time, only one will actually perform the
        install and the rest will make use of that new media.

        Args:
            ext_class (type):
                The extension class owning the static media to install.

            force (bool, optional):
                Whether to force installation of static media, regardless of
                the media version.

            max_lock_attempts (int, optional):
                Maximum number of attempts to try to claim a lock in order
                to install media files.

        Raises:
            djblets.extensions.errors.InstallExtensionMediaError:
                There was an error installing extension media. Details are in
                the error message.
        """
        # If we're not installing static media, it's assumed that media will
        # be looked up using the static media finders instead. In that case,
        # media will be served directly out of the extension's static/
        # directory. We won't want to be storing version files there.
        if not self.should_install_static_media:
            return

        cur_version = ext_class.info.version

        # We only want to fetch the existing version information if the
        # extension is already installed. We remove this key when
        # disabling an extension, so if it were there, it was either
        # copy/pasted, or something went wrong. Either way, we wouldn't
        # be able to trust it.
        if force:
            logger.debug('Forcing installation of extension media for %s',
                         ext_class.info)
            old_version = None
        else:
            if ext_class.registration.installed:
                # There may be a static media version stamp we can fetch from
                # this site. This also might be ``None``, if the file does not
                # exist.
                old_version = ext_class.info.get_installed_static_version()
            else:
                # This is either a new install, or an older one from before the
                # media version stamp files.
                old_version = None

            if old_version == cur_version:
                # Nothing to do
                return

            if old_version:
                logger.debug('Upgrading/re-installing extension media for '
                             '%s from version %s to %s',
                             ext_class.info, old_version, cur_version)
            else:
                logger.debug('Installing extension media for %s',
                             ext_class.info)

        if old_version == cur_version:
            # Nothing to do. The media is up-to-date.
            return

        lockfile = f'{ext_class.id}.lock'
        attempt = 0

        while old_version != cur_version and attempt < max_lock_attempts:
            try:
                with self._open_lock_file(ext_class, lockfile):
                    if not force:
                        # Re-check the version now that we hold the lock.
                        # Another thread/process may have installed media
                        # while we were waiting to acquire it.
                        old_version = (
                            ext_class.info
                            .get_installed_static_version())

                        if old_version == cur_version:
                            break

                    # These will raise exceptions if there's a fatal error,
                    # such as permission issues with the destination directory
                    # for static media files and the version file.
                    self._install_extension_media_internal(ext_class)
                    ext_class.info.write_installed_static_version()

                    old_version = cur_version
            except IOError as e:
                # There was an error writing or locking the lock file.
                # Depending on the error, we may want to try again.
                if e.errno not in (errno.EACCES, errno.EAGAIN, errno.EINTR):
                    raise InstallExtensionMediaError(
                        _('Unexpected error installing extension media files '
                          'for this extension. A lock file could not be '
                          'established: %s')
                        % e)

                # See if the version has changed at all. If so, we'll be able
                # to break the loop. Otherwise, we're going to try for the
                # lock again.
                temp_version = ext_class.info.get_installed_static_version()

                if temp_version != cur_version:
                    if temp_version is not None:
                        cur_version = temp_version

                    # Sleep for one second before we try again.
                    attempt += 1

                    if attempt < max_lock_attempts:
                        time.sleep(self._MEDIA_LOCK_SLEEP_TIME_SECS)

        if old_version != cur_version:
            # We never succeeded. We probably hit the maximum number of
            # attempts.
            raise InstallExtensionMediaError(
                _('Unable to install static media files for this extension. '
                  'There have been %(attempts)d attempts to install the '
                  'media files. Please make sure that "%(static_path)s", its '
                  'contents, its parent directory, and "%(temp_path)s" are '
                  'writable by the web server.')
                % {
                    'attempts': attempt,
                    'static_path': ext_class.info.installed_static_path,
                    'temp_path': tempfile.gettempdir(),
                })

    def _install_extension_media_internal(
        self,
        ext_class: type[Extension],
    ) -> None:
        """Install static media for an extension.

        This performs any installation necessary for an extension. If the
        extension has a modern :file:`static/` directory, they will be
        installed into :file:`{settings.STATIC_ROOT}/ext/`.

        Args:
            ext_class (type):
                The extension class owning the static media to install.

        Raises:
            djblets.extensions.errors.InstallExtensionMediaError:
                There was a fatal error writing static media files. The
                error will be logged and details will be in the error
                message.
        """
        ext_info = ext_class.info

        if ext_info.has_resource('htdocs'):
            # This is an older extension that doesn't use the static file
            # support. Log a notice that the files won't be installed.
            logger.error('The %s extension uses the deprecated "htdocs" '
                         'directory for static files. This is no longer '
                         'supported. It must be updated to use a "static" '
                         'directory instead.',
                         ext_info.name)

        ext_static_path = ext_info.installed_static_path

        if os.path.exists(ext_static_path):
            # Get rid of the old static contents.
            shutil.rmtree(ext_static_path, ignore_errors=True)

            if os.path.exists(ext_static_path):
                # We'll warn here, but we're probably going to fail further
                # down. We'll raise a suitable error at that time.
                logger.critical('Unable to remove old extension media for %s '
                                'at %s. Make sure this path, its parent, and '
                                'everything under it is writable by your '
                                'web server.',
                                ext_info.name, ext_static_path)

        try:
            extracted_path = ext_info.extract_resource('static')

            if extracted_path:
                shutil.copytree(extracted_path, ext_static_path, symlinks=True)
        except Exception as e:
            logger.exception('Unable to install extension media for %s to '
                             '%s: %s. The extension may not work, and '
                             'pages may crash.',
                             ext_info.name, ext_static_path, e)

            raise InstallExtensionMediaError(
                _('Unable to install static media files for this extension. '
                  'The extension will not work correctly without them. Please '
                  'make sure that "%(path)s", its contents, and its parent '
                  'directory are owned by the web server.')
                % {
                    'path': ext_class.info.installed_static_path,
                })

    def _uninstall_extension(
        self,
        extension: Extension,
    ) -> None:
        """Uninstall extension data.

        This performs any uninstallation necessary for an extension. That
        includes the removal of static media, and will disable the registration
        for the extension.

        Args:
            extension (djblets.extensions.extension.Extension):
                The extension being uninstalled.
        """
        extension.settings.set(self.VERSION_SETTINGS_KEY, None)
        extension.settings.save()

        extension.registration.installed = False
        extension.registration.save()

        for media_path in (extension.info.installed_htdocs_path,
                           extension.info.installed_static_path):
            if os.path.exists(media_path):
                shutil.rmtree(media_path, ignore_errors=True)

    def _install_admin_urls(
        self,
        extension: Extension,
    ) -> None:
        """Install administration URLs.

        This provides URLs for configuring an extension, plus any additional
        admin urlpatterns that the extension provides.

        Args:
            extension (djblets.extensions.extension.Extension):
                The extension being installed.
        """
        prefix = self.get_absolute_url()

        if hasattr(settings, 'SITE_ROOT'):
            prefix = prefix[len(settings.SITE_ROOT):]

        # Note that we're adding to the resolve list on the root of the
        # install, and prefixing it with the admin extensions path.
        # The reason we're not just making this a child of our extensions
        # urlconf is that everything in there gets passed an
        # extension_manager variable, and we don't want to force extensions
        # to handle this.
        if extension.is_configurable:
            urlconf = extension.admin_urlconf

            if hasattr(urlconf, 'urlpatterns'):
                extension.admin_urlpatterns = [
                    path(f'{prefix}{extension.id}/config/',
                         include(urlconf.__name__)),
                ]

                self.dynamic_urls.add_patterns(extension.admin_urlpatterns)

        if (admin_site := getattr(extension, 'admin_site', None)) is not None:
            extension.admin_site_urlpatterns = [
                path(f'{prefix}{extension.id}/db/',
                     admin_site.urls)
            ]

            self.dynamic_urls.add_patterns(extension.admin_site_urlpatterns)

    def _register_static_bundles(
        self,
        extension: Extension,
    ) -> None:
        """Register the extension's static bundles with Pipeline.

        Each static bundle will appear as an entry in Pipeline. The
        bundle name and filenames will be changed to include the extension
        ID for the static file lookups.

        Args:
            extension (djblets.extensions.extension.Extension):
                The extension containing the static media bundles to register.
        """
        def _add_prefix(
            filename: str,
        ) -> str:
            return f'ext/{extension.id}/{filename}'

        def _add_bundles(
            *,
            pipeline_bundles: dict[str, dict[str, Any]],
            extension_bundles: CSSBundleConfigs | JSBundleConfigs,
            default_dir: str,
            ext: str,
        ) -> None:
            for name, bundle in extension_bundles.items():
                pipeline_bundles[extension.get_bundle_id(name)] = {
                    **bundle,
                    'source_filenames': [
                        _add_prefix(filename)
                        for filename in bundle.get('source_filenames', [])
                    ],
                    'output_filename': _add_prefix(bundle.get(
                        'output_filename',
                        f'{default_dir}/{name}.min{ext}')),
                }

        _add_bundles(pipeline_bundles=pipeline_settings.STYLESHEETS,
                     extension_bundles=extension.css_bundles,
                     default_dir='css',
                     ext='.css')

        _add_bundles(pipeline_bundles=pipeline_settings.JAVASCRIPT,
                     extension_bundles=extension.js_bundles,
                     default_dir='js',
                     ext='.js')

    def _unregister_static_bundles(
        self,
        extension: Extension,
    ) -> None:
        """Unregister the extension's static bundles from Pipeline.

        Every static bundle previously registered for this extension will be
        removed. Further static media lookups involving the extension will
        fail.

        Args:
            extension (djblets.extensions.extension.Extension):
                The extension containing the static media bundles to
                unregister.
        """
        def _remove_bundles(
            *,
            pipeline_bundles: dict[str, dict[str, Any]],
            extension_bundles: CSSBundleConfigs | JSBundleConfigs,
        ) -> None:
            for name, bundle in extension_bundles.items():
                try:
                    del pipeline_bundles[extension.get_bundle_id(name)]
                except KeyError:
                    pass

        if hasattr(settings, 'PIPELINE'):
            _remove_bundles(pipeline_bundles=pipeline_settings.STYLESHEETS,
                            extension_bundles=extension.css_bundles)

            _remove_bundles(pipeline_bundles=pipeline_settings.JAVASCRIPT,
                            extension_bundles=extension.js_bundles)

    def _init_admin_site(
        self,
        extension: Extension,
    ) -> None:
        """Create and initialize an administration site for an extension.

        The administration site is used for browsing extension-owned database
        models and providing configuration or other administration-specific
        views.

        This creates the admin site and imports the extensions admin
        module to register the models.

        Args:
            extension (djblets.extensions.extension.Extension):
                The extension to create the administration site for.
        """
        extension.admin_site = AdminSite(extension.info.app_name)

        # Import each app's admin module.
        for app_name in (extension.apps or [extension.info.app_name]):
            admin_module_name = f'{app_name}.admin'

            try:
                if admin_module_name in sys.modules:
                    # If the extension has been loaded previously and we are
                    # re-enabling it, we must reload the module. Just importing
                    # again will not cause the ModelAdmins to be registered.
                    reload(sys.modules[admin_module_name])
                else:
                    import_module(admin_module_name)
            except ImportError:
                mod = import_module(app_name)

                # Decide whether to bubble up this error. If the app just
                # doesn't have an admin module, we can ignore the error
                # attempting to import it, otherwise we want it to bubble up.
                if module_has_submodule(mod, 'admin'):
                    raise ImportError(
                        f'Importing admin module for extension "{app_name}" '
                        f'failed'
                    )

    def _add_to_installed_apps(
        self,
        extension: Extension,
    ) -> list[str]:
        """Add an extension's apps to the list of installed apps.

        This will register each app with Django and clear any caches needed
        to load the extension's modules.

        Args:
            extension (djblets.extensions.extension.Extension):
                The extension whose apps are being added.

        Returns:
            list of str:
            The list of newly-installed apps.
        """
        return (
            self._add_extensions_to_installed_apps([extension])
            [extension.id]
        )

    def _add_extensions_to_installed_apps(
        self,
        extensions: Sequence[Extension],
    ) -> dict[str, list[str]]:
        """Add apps for a batch of extensions to the list of installed apps.

        This will register each app with Django's app registry in one go.

        If the app registry can't be updated, none of the apps will be added.

        Version Added:
            6.2

        Args:
            extensions (list of djblets.extensions.extension.Extension):
                The extensions whose apps are being added.

        Returns:
            dict:
            A mapping of extension IDs to the list of newly-installed apps
            for each.
        """
        installed_apps_setting = self._installed_apps_setting
        app_extension_ids = self._app_extension_ids
        new_installed_apps_map: dict[str, list[str]] = {}

        # Keep track of every app we add, so we can roll back exactly those
        # if anything fails, even partway through an extension's apps.
        added_apps: list[str] = []

        try:
            for extension in extensions:
                new_installed_apps = (
                    extension.apps or
                    [extension.info.app_name]
                )

                for app in new_installed_apps:
                    installed_apps_setting.add(app)
                    added_apps.append(app)

                app_extension_ids.add(extension.id)
                new_installed_apps_map[extension.id] = new_installed_apps

            # The rest of the extensions' setup needs the apps to be
            # available, so this can't wait for the end of a batch.
            self._sync_app_registry()
        except Exception:
            # Something went wrong when adding the apps or syncing the app
            # registry. We'll need to remove these extensions' apps so they
            # don't break future syncs, and bring back the apps for any other
            # extensions.
            installed_apps_setting.remove_list(added_apps)
            app_extension_ids.difference_update(new_installed_apps_map)

            self._sync_app_registry()

            raise

        return new_installed_apps_map

    def _remove_from_installed_apps(
        self,
        extension: Extension,
    ) -> None:
        """Remove an extension's apps from the list of installed apps.

        This will unregister each app with Django and clear any caches
        storing the apps' models.

        Args:
            extension (djblets.extensions.extension.Extension):
                The extension whose apps are being removed.
        """
        # Remove the extension's apps from INSTALLED_APPS.
        self._installed_apps_setting.remove_list(
            extension.apps or [extension.info.app_name])
        self._app_extension_ids.discard(extension.id)

        batch_state = self._batch_state

        if batch_state.active:
            # We're in a batch, so queue a registry sync once the batch is
            # done.
            batch_state.needs_app_registry_sync = True
        else:
            # Immediately sync the registry.
            self._sync_app_registry()

    def _sync_app_registry(self) -> None:
        """Update Django's app registry to match the installed apps.

        This updates the registry for all extension managers. See
        :py:func:`_sync_shared_app_registry` for details.

        Version Added:
            6.2
        """
        with _app_registry_lock:
            if self._app_extension_ids:
                _app_registry_managers.add(self)
            else:
                _app_registry_managers.discard(self)

            _sync_shared_app_registry()

        # If in a batch, mark that an app registry sync is no longer needed.
        batch_state = self._batch_state

        if batch_state.active:
            batch_state.needs_app_registry_sync = False

    def _entrypoint_iterator(
        self,
    ) -> Iterator[importlib_metadata.EntryPoint]:
        """Iterate through registered Python entry points.

        This is a thin wrapper around
        :py:func:`importlib.metadata.entry_points`. It's primarily here for
        unit test purposes.

        Yields:
            importlib.metadata.EntryPoint:
            A Python entry point for the extension manager's key.
        """
        return iter(importlib_metadata.entry_points(group=self.key))

    @contextmanager
    def _batch_changes(
        self,
        *,
        bump_sync_gen: bool = True,
    ) -> Iterator[None]:
        """Batch changes to extension state.

        Anything that would bump the synchronization generation within the
        context will instead bump it once when the context exits. This keeps
        other processes from reloading more than once for a single change.

        Removing apps from the app registry is also held until the context
        exits, so that removing apps for several extensions only rebuilds the
        registry once.

        Batches can be nested. Only the outermost batch will bump the
        synchronization generation.

        Batches only apply to the thread they were started in.

        Version Added:
            6.2

        Args:
            bump_sync_gen (bool, optional):
                Whether to bump the synchronization generation when the batch
                ends, if needed.

                This only applies to the outermost batch.

        Context:
            Changes will be batched until the context exits.
        """
        batch_state = self._batch_state

        if batch_state.active:
            # There's already a batch in progress. It will take care of
            # everything when it ends.
            yield
            return

        batch_state.active = True
        batch_state.needs_app_registry_sync = False
        batch_state.needs_sync_gen_bump = False

        try:
            yield
        finally:
            needs_app_registry_sync = batch_state.needs_app_registry_sync
            needs_sync_gen_bump = batch_state.needs_sync_gen_bump

            batch_state.active = False
            batch_state.needs_app_registry_sync = False
            batch_state.needs_sync_gen_bump = False

            if needs_app_registry_sync:
                self._sync_app_registry()

            if needs_sync_gen_bump and bump_sync_gen:
                self._bump_sync_gen()

    def _bump_sync_gen(self) -> None:
        """Bump the synchronization generation value.

        If there's an existing synchronization generation in cache,
        increment it. Otherwise, start fresh with a new one.

        This will also set ``settings.AJAX_SERIAL``, which will guarantee any
        cached objects that depends on templates and use this serial number
        will be invalidated, allowing TemplateHooks and other hooks
        to be re-run.

        Any calls made within a batch will trigger a single bump once the
        batch is done.
        """
        batch_state = self._batch_state

        if batch_state.active:
            # We're in a batch. We'll bump once when the batch ends.
            batch_state.needs_sync_gen_bump = True
            return

        if self._gen_sync is None:
            # This can occur in some unit testing scenarios with extensions
            # that try to save extension settings during test case init.
            self.init()

        assert self._gen_sync is not None
        self._gen_sync.mark_updated()
        settings.AJAX_SERIAL = self._gen_sync.sync_gen

    def _recalculate_middleware(self) -> None:
        """Recalculate the list of middleware.

        All middleware provided by extensions will be registered in the
        Django settings and will be used for future requests.
        """
        middleware_classes: list[ExtensionMiddlewareCallable] = []

        done: set[Extension] = set()

        for e in self.get_enabled_extensions():
            middleware_classes += self._get_extension_middleware(e, done)

        self.middleware_classes = middleware_classes

    def _get_extension_middleware(
        self,
        extension: Extension,
        done: set[Extension],
    ) -> list[ExtensionMiddlewareCallable]:
        """Return a list of middleware for an extension and its dependencies.

        This is a recursive utility function initially called by
        :py:meth:`_recalculate_middleware` that ensures that middleware for all
        dependencies are inserted before that of the given extension. It also
        ensures that each extension's middleware is inserted only once.

        Args:
            extension (djblets.extensions.extension.Extension):
                The extension to load middleware from.

            done (set):
                A set of middleware that's already been loaded. Any middleware
                found that exist in this set will be ignored.

        Returns:
            list:
            A list of classes for middleware.
        """
        middleware: list[ExtensionMiddlewareCallable] = []

        if extension in done:
            return middleware

        done.add(extension)

        for req in extension.requirements:
            if (e := self.get_enabled_extension(req)):
                middleware += self._get_extension_middleware(e, done)

        middleware += extension.middleware_classes

        return middleware

    def _parse_version(
        self,
        version: str | None,
    ) -> Version | None:
        """Parse and return a Version for a package.

        If the version can't be parsed, ``None`` will be returned.

        Version Added:
            3.3

        Args:
            version (str):
                The version string.

        Returns:
            packaging.version.Version:
            The parsed version, or ``None`` if the version could not be
            parsed.
        """
        if version is not None:
            try:
                return parse_version(version)
            except InvalidVersion:
                pass

        return None

    @contextmanager
    def _open_lock_file(
        self,
        ext_class: type[Extension],
        filename: str,
        lock_flags: int = locks.LOCK_EX | locks.LOCK_NB,
    ) -> Iterator[None]:
        """Open a lock file for a multi-threaded/process operation.

        This will attempt to create a lock file and acquire a lock on it,
        yielding to the caller if a lock is acquired, and cleaning up after
        if it is not.

        If a lock file cannot be written or a lock cannot be acquired, this
        will raise immediately.

        Args:
            ext_class (type):
                The extension class that this lock file pertains to.

            filename (str):
                The name of the lock file. This will be created within the
                temp directory, and should just be a filename.

            lock_flags (int, optional):
                Flags to specify when acquiring a lock.

        Context:
            The lock will be acquired. The caller can successfully perform
            its operations.

        Raises:
            IOError:
                The lock file could not be written or a lock could not be
                acquired.
        """
        if not os.path.isabs(filename):
            filename = os.path.join(tempfile.gettempdir(), filename)

        with open(filename, mode='w', encoding='utf-8') as fp:
            # As of Django 3.2, ``locks.lock()`` returns ``False`` when a
            # non-blocking lock cannot be acquired. Raise an IOError(EAGAIN) to
            # mimic the older behavior that this was initially written against.
            if not locks.lock(fp, lock_flags):
                raise BlockingIOError(
                    errno.EAGAIN,
                    f'Could not acquire lock on "{filename}"')

            try:
                yield
            finally:
                locks.unlock(fp)

                try:
                    os.unlink(filename)
                except OSError as e:
                    # A "No such file or directory" (ENOENT) is most likely
                    # due to another thread removing the lock file before
                    # this thread could. It's safe to ignore. We want to
                    # handle all others, though.
                    if e.errno != errno.ENOENT:
                        logger.exception(
                            'Failed to unlock lock file "%s" for extension '
                            '"%s": %s',
                            filename, ext_class.info, e)

    def _get_always_enabled_extension_ids(self) -> set[str]:
        """Return the extension IDs that should always be enabled.

        This will return :py:attr:`always_enabled_extension_ids`, unless it's
        unset. If unset, it will be populated from
        ``settings.EXTENSIONS_ALWAYS_ENABLED``.

        Returns:
            set:
            The set of extension IDs to always enable.

        Version Added:
            6.1
        """
        always_enabled = self.always_enabled_extension_ids

        if always_enabled is UNSET:
            always_enabled = set(
                getattr(settings, 'EXTENSIONS_ALWAYS_ENABLED', [])
            )
            self.always_enabled_extension_ids = always_enabled

        return always_enabled

    def _get_enabled_by_default_extension_ids(self) -> set[str]:
        """Return the extension IDs that should be enabled by default.

        This will return :py:attr:`enabled_by_default_extension_ids`, unless
        it's unset. If unset, it will be populated from both
        ``settings.EXTENSIONS_ENABLED_BY_DEFAULT`` and
        :py:attr:`always_enabled_extension_ids`.

        Returns:
            set:
            The set of extension IDs to enable by default.

        Version Added:
            6.1
        """
        enabled_by_default = self.enabled_by_default_extension_ids

        if enabled_by_default is UNSET:
            enabled_by_default = set(
                getattr(settings, 'EXTENSIONS_ENABLED_BY_DEFAULT', [])
            )
            self.enabled_by_default_extension_ids = enabled_by_default

        return enabled_by_default | self._get_always_enabled_extension_ids()

    def _get_extension_id(
        self,
        extension: RegisteredExtension | Extension | str,
        /,
    ) -> str:
        """Return the ID for an extension, registration, or string.

        If either a registered extension or instance is provided, its
        associated ID will be returned.

        If a string is provided, it will be assumed to be the ID and will be
        returned.

        Version Added:
            6.1

        Args:
            extension_or_id (djblets.extensions.models.RegisteredExtension or
                             djblets.extensions.extension.Extension or
                             str):
                The registered extension, extension instance, or extension ID
                string for which to return an ID.

        Returns:
            str:
            The extension's ID.

        Raises:
            TypeError:
                An invalid type was provided.
        """
        if isinstance(extension, str):
            return extension
        elif isinstance(extension, Extension):
            return extension.id
        elif isinstance(extension, RegisteredExtension):
            return extension.class_name

        raise TypeError(
            f'{extension!r} is not an extension instance, registration, or ID.'
        )

    def _iter_dependent_ids_tree_for(
        self,
        extension_ids: Sequence[str],
        seen_ids: (set[str] | None) = None,
    ) -> Iterator[str]:
        """Iterate through the dependency tree for a list of extension IDs.

        This will walk through the extension ID tree, yielding the IDs of
        each extension from the bottom of the dependency tree to the top.
        This is used to ensure that extensions can be processed in the correct
        dependency order.

        Version Added:
            6.2

        Args:
            extension_ids (list of str):
                The list of extension IDs to iterate through.

            seen_ids (set of str, optional):
                The set of extension IDs that have already been processed.

                If not provided, a set will be created and passed in for
                each layer of the tree.

        Yields:
            str:
            Each extension ID in reverse-dependency order.
        """
        if seen_ids is None:
            seen_ids = set()

        for extension_id in extension_ids:
            if extension_id in seen_ids:
                continue

            seen_ids.add(extension_id)

            dependent_ids = self.get_dependent_extensions(
                extension_id,
                enabled_only=True,
            )

            for dependent_id in dependent_ids:
                yield from self._iter_dependent_ids_tree_for(
                    extension_ids=[dependent_id],
                    seen_ids=seen_ids,
                )

            yield extension_id


def get_extension_managers() -> list[ExtensionManager]:
    """Return all extension manager instances.

    This will return all the extension managers that have been constructed.
    The order is not guaranteed.

    Returns:
        list of ExtensionManager:
        The list of all extension manager instances currently registered.
    """
    return list(_extension_managers.values())


def shutdown_extension_managers() -> None:
    """Shut down all extension managers.

    This is called automatically when the process exits, but can be run
    manually.
    """
    for extension_manager in get_extension_managers():
        extension_manager.shutdown()


def _sync_shared_app_registry() -> None:
    """Update Django's app registry to match the installed apps.

    This will manage Django's app registry stack, keeping a single entry on
    top of it for the apps of all extension managers, and replacing it
    whenever extensions change. When there are no extension apps left, the
    entry will be removed.

    If something else has changed the stack since our last change (such as
    a unit test overriding ``INSTALLED_APPS``), we'll leave their entries
    alone and add ours on top. Note that this might result in inconsistent
    state (depending on the order of pushes and pops), but in practice,
    extension managers are the only things that change the app registry
    outside of unit tests.

    Version Added:
        6.2
    """
    global _app_registry_configs

    with _app_registry_lock:
        if (_app_registry_configs is not None and
            apps.app_configs is _app_registry_configs):
            # Our entry is on top of the stack. Pop it and replace it.
            apps.unset_installed_apps()

        _app_registry_configs = None

        has_extension_apps = any(
            extension_manager._app_extension_ids
            for extension_manager in _app_registry_managers
        )

        if has_extension_apps:
            stored_app_configs = apps.stored_app_configs
            stack_size = len(stored_app_configs)

            try:
                apps.set_installed_apps(settings.INSTALLED_APPS)
            except Exception:
                if len(stored_app_configs) > stack_size:
                    # Django has already pushed the previous state onto the
                    # stack. The registry won't be usable until it's restored.
                    apps.unset_installed_apps()
                    clear_template_tag_caches()

                raise

            # Django's set_installed_apps() calls clear_cache() twice (its
            # own, and the one at the end of populate()), but both run while
            # Apps.ready is False. clear_cache() only calls _expire_cache() on
            # each model when the registry is ready, so neither call rebuilds
            # the per-model caches.
            #
            # Without this, a model's relation tree may have been cached
            # before an extension providing a related model was registered,
            # leaving that relation permanently missing from the tree.
            apps.clear_cache()

            _app_registry_configs = apps.app_configs

        # Template tag libraries are found through the app registry and may
        # have been rebuilt while a batch was waiting to remove apps, so they
        # need to be rebuilt too.
        clear_template_tag_caches()


# When the process ends, shut down the extensions on this manager.
# That will help work around bugs in Django where it attempts to
# work with garbage state being held onto by extensions.
atexit.register(shutdown_extension_managers)
