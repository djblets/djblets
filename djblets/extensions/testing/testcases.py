"""Mixins for test cases that need to test enabled extensions."""

from __future__ import annotations

import os
import shutil
import tempfile
import uuid
import weakref
from contextlib import contextmanager
from typing import Generic, TYPE_CHECKING, overload

from django.conf import settings
from django.test import override_settings
from housekeeping import deprecate_non_keyword_only_args
from typing_extensions import TypeVar

from djblets.deprecation import RemovedInDjblets80Warning
from djblets.extensions.extension import Extension, ExtensionInfo
from djblets.extensions.manager import (ExtensionManager,
                                        get_extension_managers,
                                        _extension_managers)
from djblets.extensions.models import RegisteredExtension
from djblets.extensions.tests.base import FakeEntryPoint

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from typing import Literal

    import kgb
    from django.test import TestCase

    from djblets.extensions.extension import ExtensionMetadata

    class MixinParent(kgb.SpyAgency, TestCase):
        pass
else:
    MixinParent = object


#: Type variable for an extension.
#:
#: Version Added:
#:     6.2
_TExtension = TypeVar(
    '_TExtension',
    bound=Extension,
    default=Extension,
)


#: Type variable for an extension being set up during a test run.
#:
#: Version Added:
#:     6.2
_TSetupExtension = TypeVar(
    '_TSetupExtension',
    bound=Extension,
    default=Extension,
)


class DefaultTestsExtensionManager(ExtensionManager):
    """Default extension manager for unit tests.

    Version Added:
        2.3
    """


class ExtensionTestCaseMixin(Generic[_TExtension], MixinParent):
    """Unit tests mixin for more easily testing extensions.

    This will do the hard work of creating the fake registration information
    needed for an extension and to instantiate an instance for testing.

    Subclasses need to define :py:attr:`extension_class` and may want to
    implement :py:meth:`get_extension_manager` (by default, the first
    registered extension manager will be used).

    Projects may want to provide their own subclass for their extensions to use
    that implements :py:meth:`get_extension_manager`, so extensions won't have
    to.

    Version Changed:
        6.2:
        This is now a generic, allowing :py:attr:`extension_class` and
        :py:attr:`extension` to accurately represent the extension class being
        tested.

    Version Changed:
        2.3:
        Extensions and extension managers are now cleaned up and removed after
        test runs.

        Subclasses can more easily set up default extension state, or create
        new extensions as needed.
    """

    #: The extension class to test.
    extension_class: (type[_TExtension] | None) = None

    #: Optional metadata to use for the extension information.
    extension_metadata: ExtensionMetadata = {
        'Version': '1.0',
    }

    #: Optional package name to use for the extension information.
    extension_package_name: str = 'TestPackage'

    #: Whether to enable the extension by default.
    #:
    #: Version Added:
    #:     2.3
    #:
    #: Type:
    #:     bool
    extension_enable_by_default: bool = True

    #: The default extension manager to use if one is not instantiated.
    #:
    #: This will be created only if the consuming project hasn't already
    #: instantiated an extension manager.
    #:
    #: Version Added:
    #:     2.3
    #:
    #: Type:
    #:     type
    default_extension_manager_cls: type[ExtensionManager] = \
        DefaultTestsExtensionManager

    #: Whether to allow use of an existing registered extension manager.
    #:
    #: If disabled, a new extension manager will be created for the test run.
    #: This is enabled by default for backwards-compatibility.
    #:
    #: Version Added:
    #:     2.3
    #:
    #: Type:
    #:     bool
    allow_existing_extension_manager: bool = True

    ######################
    # Instance variables #
    ######################

    #: The extension instance being tested.
    extension: _TExtension | None

    #: The extension manager owning the extension.
    #:
    #: Tests can use this to manually enable/disable the extension, if needed.
    extension_mgr: ExtensionManager | None

    #: The custom extension classes set up during this test run.
    _extension_classes: weakref.WeakSet[type[Extension]]

    #: The custom extension instances set up during this test run.
    _extension_instances: weakref.WeakSet[Extension]

    #: The static root set up for the test.
    #:
    #: Version Added:
    #:     7.0.7
    _static_root: str

    #: The settings override used during the test.
    #:
    #: Version Added:
    #:     7.0.7
    _settings_override: override_settings

    def setUp(self) -> None:
        """Set up the test case."""
        super().setUp()

        # Keep track of the extension managers that are already registered.
        # We're going to be micromanaging this one, and we don't want to
        # risk removing any that might be part of the system setup or we
        # can break an extension's unit tests.
        self._orig_extension_managers = set(get_extension_managers())

        # Install extension media into a private directory. The shared
        # STATIC_ROOT can be wiped by other test processes running in parallel.
        # Everything else is linked from the real STATIC_ROOT, so other static
        # files still resolve.
        orig_static_root = settings.STATIC_ROOT
        static_root = tempfile.mkdtemp()
        self._static_root = static_root

        if orig_static_root and os.path.isdir(orig_static_root):
            for name in os.listdir(orig_static_root):
                if name != 'ext':
                    os.symlink(os.path.join(orig_static_root, name),
                               os.path.join(static_root, name))

        settings_override = override_settings(STATIC_ROOT=static_root)
        settings_override.enable()
        self._settings_override = settings_override

        self.extension_mgr = self.get_extension_manager()

        self._extension_classes = weakref.WeakSet()
        self._extension_instances = weakref.WeakSet()

        if (extension_class := self.extension_class) is not None:
            self.extension = self.setup_extension(
                extension_cls=extension_class,
                package_name=self.extension_package_name,
                metadata=self.extension_metadata,
                enable=self.extension_enable_by_default,
            )
        else:
            self.extension = None

    def tearDown(self) -> None:
        """Tear down the test case."""
        super().tearDown()

        self.reset_extensions()
        shutil.rmtree(self._static_root, ignore_errors=True)
        self._settings_override.disable()

    def get_extension(self) -> _TExtension:
        """Return the extension instance used for testing.

        If the instance is set, it will be returned. Otherwise, an
        assertion error will be raised.

        Version Added:
            6.2

        Returns:
            djblets.extensions.extension.Extension:
            The extension instance.

        Raises:
            AssertionError:
                The extension instance is ``None``.
        """
        if (extension := self.extension) is not None:
            return extension

        class_name = type(self).__name__

        raise self.failureException(
            f'{class_name}.extension is currently None'
        )

    def reset_extensions(self) -> None:
        """Unregister and clean up all extensions and extension managers.

        This will disable and unregister any extensions that have been set
        up using :py:meth:`setup_extension`. It will also shut down and
        unregister all extension managers created during the test run.

        This is normally called when a unit test has finished. Tests can
        explicitly call this to reset the extension management state.

        Version Added:
            2.3
        """
        extension_mgr: ExtensionManager | None

        for extension in self._extension_instances:
            if getattr(extension, 'info', None):
                extension_mgr = extension.extension_manager

                if extension.info.enabled:
                    # Manually shut down the extension first, before we have
                    # the extension manager disable it. This will help ensure
                    # we have the right state up-front.
                    extension.shutdown()

                extension_mgr.disable_extension(extension.id,
                                                force=True)

        # Shut down our extension manager and any new extension managers
        # created during the test.
        orig_extension_mgrs = self._orig_extension_managers
        new_extension_mgrs = (
            set(get_extension_managers()) -
            orig_extension_mgrs
        )
        extension_mgrs = set(new_extension_mgrs)

        if (extension_mgr := self.extension_mgr) is not None:
            extension_mgrs.add(extension_mgr)

        for extension_mgr in extension_mgrs:
            extension_mgr.clear_sync_cache()
            extension_mgr.shutdown()

            # Only unregister extension managers created during the test.
            # Pre-existing ones may still be in use by the project (such as
            # a project-wide extension manager reused across tests).
            if extension_mgr in new_extension_mgrs:
                _extension_managers.pop(id(extension_mgr), None)

        self._extension_classes = weakref.WeakSet()
        self._extension_instances = weakref.WeakSet()
        self._orig_extension_managers = set(get_extension_managers())
        self.extension_mgr = None
        self.extension = None

    @contextmanager
    @deprecate_non_keyword_only_args(RemovedInDjblets80Warning)
    def scanned_extensions(
        self,
        extension_classes: (
            Sequence[
                type[Extension] |
                tuple[type[Extension], str]
            ] |
            None
        ) = None,
        *,
        extension_mgr: (ExtensionManager | None) = None,
    ) -> Iterator[None]:
        """Make the specified extension classes available for scanning.

        This should be called before calling :py:meth:`ExtensionManager.load()
        <djblets.extensions.manager.ExtensionManager.load>` in order to ensure
        the specified list of extension classes are available to be scanned.

        Version Changed:
            6.2:
            ``extension_mgr`` is now keyword-only. Support for passing as a
            positional argument will be removed in Djblets 8.

        Version Added:
            2.3

        Args:
            extension_classes (list, optional):
                The list of extensions to be made available.

                Each entry can be an extension class, or a tuple of
                ``(extension_class, package_name)``.

                If any extension is not registered, it will be assigned
                a default package name of :py:attr:`extension_package_name`.

            extension_mgr (djblets.extensions.manager.ExtensionManager,
                           optional):
                An explicit extension manager that will be used to scan,
                rather than the test suite's :py:attr:`extension_mgr`
                attribute.

        Context:
            The provided extensions will be available for scanning.
        """
        assert hasattr(self, 'spy_on'), (
            '%r must inherit from kgb.SpyAgency.' % type(self))

        if extension_mgr is None:
            extension_mgr = self.extension_mgr

        assert extension_mgr is not None

        def _entrypoint_iterator(_self) -> Sequence[FakeEntryPoint]:
            results: list[FakeEntryPoint] = []

            for entry in extension_classes or []:
                if isinstance(entry, tuple):
                    extension_cls, package_name = entry
                else:
                    extension_cls = entry
                    info = getattr(extension_cls, 'info', None)

                    if info is not None:
                        package_name = info.package_name
                    else:
                        package_name = self.extension_package_name

                results.append(FakeEntryPoint(extension_cls,
                                              project_name=package_name))

            return results

        spy = self.spy_on(extension_mgr._entrypoint_iterator,
                          call_fake=_entrypoint_iterator)

        try:
            yield
        finally:
            spy.unspy()

    @overload
    def setup_extension(
        self,
        extension_cls: None = ...,
        *,
        package_name: (str | None) = ...,
        metadata: (ExtensionMetadata | None) = ...,
        enable: Literal[True] = ...,
        extension_mgr: (ExtensionManager | None) = ...,
    ) -> _TExtension:
        ...

    @overload
    def setup_extension(
        self,
        extension_cls: None = ...,
        *,
        package_name: (str | None) = ...,
        metadata: (ExtensionMetadata | None) = ...,
        enable: Literal[False],
        extension_mgr: (ExtensionManager | None) = ...,
    ) -> None:
        ...

    @overload
    def setup_extension(
        self,
        extension_cls: None = ...,
        *,
        package_name: (str | None) = ...,
        metadata: (ExtensionMetadata | None) = ...,
        enable: bool,
        extension_mgr: (ExtensionManager | None) = ...,
    ) -> _TExtension | None:
        ...

    @overload
    def setup_extension(
        self,
        extension_cls: type[_TSetupExtension],
        *,
        package_name: (str | None) = ...,
        metadata: (ExtensionMetadata | None) = ...,
        enable: Literal[True] = ...,
        extension_mgr: (ExtensionManager | None) = ...,
    ) -> _TSetupExtension:
        ...

    @overload
    def setup_extension(
        self,
        extension_cls: type[_TSetupExtension],
        *,
        package_name: (str | None) = ...,
        metadata: (ExtensionMetadata | None) = ...,
        enable: Literal[False],
        extension_mgr: (ExtensionManager | None) = ...,
    ) -> None:
        ...

    @overload
    def setup_extension(
        self,
        extension_cls: type[_TSetupExtension],
        *,
        package_name: (str | None) = ...,
        metadata: (ExtensionMetadata | None) = ...,
        enable: bool,
        extension_mgr: (ExtensionManager | None) = ...,
    ) -> _TSetupExtension | None:
        ...

    @deprecate_non_keyword_only_args(RemovedInDjblets80Warning)
    def setup_extension(
        self,
        extension_cls: (type[Extension] | None) = None,
        *,
        package_name: (str | None) = None,
        metadata: (ExtensionMetadata | None) = None,
        enable: bool = True,
        extension_mgr: (ExtensionManager | None) = None,
    ) -> Extension | None:
        """Set up a new extension instance.

        This will construct an new extension of the provided type with the
        provided information.

        The extension will be registered in the extension manager, and cleaned
        up when the unit test has finished.

        Version Changed:
            6.2:
            All arguments other than ``extension_cls`` are now keyword-only.
            Support for those as positional arguments will be removed in
            Djblets 8.

        Version Added:
            2.3

        Args:
            extension_cls (type, optional):
                The extension's class.

                Defaults to :py:attr:`extension_class`.

            package_name (str, optional):
                The package name assigned as the owner of the extension.

                Defaults to :py:attr:`extension_package_name`.

            metadata (dict, optional):
                The extension package metadata.

                Defaults to :py:attr:`metadata`.

            enable (bool, optional):
                Whether to enable the extension.

                If not enabled, ``None`` will be returned.

            extension_mgr (djblets.extensions.manager.ExtensionManager,
                           optional):
                An explicit extension manager to register this extension in.

                Defaults to the result of :py:meth:`get_extension_manager`.

        Returns:
            djblets.extensions.extension.Extension:
            The extension instance, if enabling. Otherwise, ``None`` will be
            returned.

        Raises:
            ValueError:
                One or more values were not provided or extension state
                was missing. Details will be in the error message.
        """
        if extension_cls is None:
            extension_cls = self.extension_class

        if package_name is None:
            package_name = self.extension_package_name

        if metadata is None:
            metadata = self.extension_metadata

        if extension_cls is None:
            raise ValueError('extension_cls cannot be None.')

        if package_name is None:
            raise ValueError('package_name cannot be None.')

        if metadata is None:
            raise ValueError('metadata cannot be None.')

        if extension_cls in self._extension_classes:
            raise ValueError(
                '%r has already been registered during this test run.'
                % extension_cls)

        extension_mgr = extension_mgr or self.extension_mgr
        assert extension_mgr is not None

        # We want to override all the information, even if a previous test
        # already set it. The metadata may be different, and the registration
        # definitely needs to be replaced (as it contains extension settings).
        extension_id = '%s.%s' % (extension_cls.__module__,
                                  extension_cls.__name__)

        extension_cls.id = extension_id
        extension_cls.info = ExtensionInfo(ext_class=extension_cls,
                                           package_name=package_name,
                                           metadata=metadata)

        extension_cls.registration = RegisteredExtension.objects.create(
            class_name=extension_id,
            name=extension_cls.info.name,
            enabled=enable,
            installed=True)

        # We're going to manually inject the extension, instead of calling
        # load(), since it might not be found otherwise.
        extension_mgr._extension_classes[extension_id] = extension_cls
        self._extension_classes.add(extension_cls)

        if enable:
            extension = extension_mgr.enable_extension(extension_id)
            assert extension is not None
            assert isinstance(extension, extension_cls)

            self._extension_instances.add(extension)
        else:
            extension = None

        return extension

    def get_extension_manager(self) -> ExtensionManager:
        """Return the extension manager used for the tests.

        Subclasses may want to override this to pick a specific extension
        manager, if the project uses more than one. The default behavior is
        to return the first registered extension manager, or create one if
        one is not available.

        If :py:attr:`self.allow_existing_extension_manager` is ``False``, this
        will always create a new extension manager.

        Version Changed:
            2.3:
            This is now guaranteed to return an extension manager instance,
            and that instance is guaranteed to be cleaned up after the test
            has finished.

        Returns:
            djblets.extensions.manager.ExtensionManager:
            The extension manager used for tests.
        """
        extension_manager: (ExtensionManager | None) = None

        if self.allow_existing_extension_manager:
            try:
                extension_manager = get_extension_managers()[0]
            except IndexError:
                pass

        if extension_manager is None:
            extension_manager = self.default_extension_manager_cls(
                key=f'tests-{uuid.uuid4()}',
                delay_init=False)

        return extension_manager
