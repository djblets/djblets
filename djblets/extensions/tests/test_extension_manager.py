"""Unit tests for djblets.extensions.manager.ExtensionManager."""

from __future__ import annotations

import errno
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from typing import TYPE_CHECKING

import kgb
from django.apps.registry import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.db.models import Q
from django.template import Context, Template, TemplateSyntaxError
from django.test.utils import override_settings
from django_assert_queries import assert_queries
from django_evolution.evolve import Evolver
from pipeline.conf import settings as pipeline_settings

from djblets.deprecation import RemovedInDjblets80Warning
from djblets.extensions import manager as manager_mod
from djblets.extensions.errors import (DisablingExtensionError,
                                       EnablingExtensionError)
from djblets.extensions.extension import Extension
from djblets.extensions.hooks import URLHook
from djblets.extensions.manager import (ExtensionManager,
                                        get_extension_managers,
                                        logger as manager_logger)
from djblets.extensions.models import RegisteredExtension
from djblets.extensions.testing import ExtensionTestCaseMixin
from djblets.extensions.tests.base import FakeEntryPoint
from djblets.testing.testcases import TestCase

if TYPE_CHECKING:
    from typing import Any

    from django_assert_queries import ExpectedQuery


logger = logging.getLogger(__name__)


class MyTestExtension(Extension):
    # We set this to djblets.util to avoid an issue unique to tests
    # involving multiple ExtensionManagers. They'd both try wrapping
    # INSTALLED_APPS, and would try adding the same default app for the
    # extension upon load. While doing that, they'd assert that the extension
    # wasn't in INSTALLED_APPS, and that'd fail. The issue should only occur in
    # this test, or in a case of an app with multiple extension managers
    # loading the same list of apps.
    #
    # Prior to 6.0, we used djblets.extensions for the test, but with the
    # fix to reloading the `.admin` module for each app, we ended up hitting
    # issues with djblets.extensions.admin. So we now use an app that isn't
    # going to include an `.admin` module.
    apps = [
        'djblets.util',
    ]


class DependentExtension1(Extension):
    """A test extension depending on MyTestExtension.

    Version Added:
        6.1
    """

    requirements = [
        'djblets.extensions.tests.test_extension_manager.MyTestExtension',
    ]


class DependentExtension2(Extension):
    """A test extension depending on MyTestExtension.

    Version Added:
        6.1
    """

    requirements = [
        'djblets.extensions.tests.test_extension_manager.MyTestExtension',
    ]


class DependentExtension3(Extension):
    """A test extension depending on MyTestExtension.

    Version Added:
        6.2
    """

    requirements = [
        'djblets.extensions.tests.test_extension_manager.MyTestExtension',
        'djblets.extensions.tests.test_extension_manager.DependentExtension2',
    ]


class HooksTestExtension(MyTestExtension):
    def initialize(self):
        self.url_hook = URLHook(self, ())


class ExtensionManagerTests(kgb.SpyAgency, ExtensionTestCaseMixin, TestCase):
    """Unit tests for djblets.extensions.manager.ExtensionManager."""

    @classmethod
    def setUpClass(cls):
        connection.disable_constraint_checking()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        connection.enable_constraint_checking()

    def tearDown(self):
        super(ExtensionManagerTests, self).tearDown()

        self.assertEqual(len(URLHook.hooks), 0)

    def test_added_to_extension_managers(self):
        """Testing ExtensionManager registration"""
        manager = ExtensionManager('unit-tests',
                                   delay_init=False)
        self.assertIn(manager, get_extension_managers())

    def test_get_enabled_extensions_returns_empty(self):
        """Testing ExtensionManager.get_enabled_extensions with no
        extensions
        """
        manager = ExtensionManager('unit-tests',
                                   delay_init=False)
        manager.load()

        self.assertEqual(len(manager.get_enabled_extensions()), 0)

    def test_load(self):
        """Testing ExtensionManager.get_installed_extensions with loaded
        extensions
        """
        self.setup_extension(MyTestExtension, enable=False)

        self.assertEqual(self.extension_mgr.get_installed_extensions(),
                         [MyTestExtension])
        self.assertEqual(len(self.extension_mgr.get_enabled_extensions()), 0)
        self.assertTrue(hasattr(MyTestExtension, 'info'))
        self.assertEqual(MyTestExtension.info.name,
                         self.extension_package_name)
        self.assertTrue(hasattr(MyTestExtension, 'registration'))
        self.assertEqual(MyTestExtension.registration.name,
                         self.extension_package_name)

    def test_load_full_reload_hooks(self):
        """Testing ExtensionManager.load with full_reload=True"""
        # NOTE: We're not using HooksTestExtension here, because we want to
        #       manually set up a hook and not have to return once we
        #       perform a reload.
        extension = self.setup_extension(MyTestExtension)

        self.assertEqual(len(self.extension_mgr.get_installed_extensions()), 1)
        self.assertEqual(len(self.extension_mgr.get_enabled_extensions()), 1)

        URLHook(extension, ())
        self.assertEqual(len(URLHook.hooks), 1)
        self.assertEqual(URLHook.hooks[0].extension, extension)

        with self.scanned_extensions([MyTestExtension]):
            self.extension_mgr.load(full_reload=True)

        self.assertEqual(len(URLHook.hooks), 0)

    def test_load_concurrent_threads(self):
        """Testing ExtensionManager.load with concurrent threads"""
        # There are a number of things that could go wrong both during
        # uninitialization and during initialization of extensions, if
        # two threads attempt to reload at the same time and locking isn't
        # properly implemented.
        #
        # Extension uninit could be called twice, resulting in one thread
        # attempting to access state that's already been destroyed. We
        # could end up hitting:
        #
        #     "Extension's installed app <app> is missing a ref count."
        #     "'<Extension>' object has no attribute 'info'."
        #
        # (Without locking, we end up hitting the latter in this test.)
        #
        # If an extension is being initialized twice simultaneously, then
        # it can hit other errors. An easy one to hit is this assertion:
        #
        #     assert extension_id not in self._extension_instances
        #
        # With proper locking, these issues don't come up. That's what
        # this test case is attempting to check for.
        extension_mgr = self.extension_mgr

        # Enable one extension. This extension's state will get a bit messed
        # up if the thread locking fails. We only need one to trigger this.
        self.setup_extension(MyTestExtension)

        self.spy_on(extension_mgr._load_extensions)
        self._spy_sleep_and_call(extension_mgr._init_extensions)
        self._spy_sleep_and_call(extension_mgr._uninit_extension)

        with self.scanned_extensions([MyTestExtension]):
            self._run_thread_test(lambda: extension_mgr.load(full_reload=True))

        self.assertSpyCallCount(extension_mgr._load_extensions, 2)
        self.assertSpyCallCount(extension_mgr._uninit_extension, 2)
        self.assertSpyCallCount(extension_mgr._init_extensions, 2)
        self.assertEqual(self.exceptions, [])

    @override_settings(EXTENSIONS_ALWAYS_ENABLED=[
        'djblets.extensions.tests.test_extension_manager.MyTestExtension',
    ])
    def test_load_with_always_enabled(self):
        """Testing ExtensionManager.load with
        settings.EXTENSIONS_ALWAYS_ENABLED
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension, enable=False)

        # Make sure it's registered but not enabled.
        self.assertEqual(extension_mgr.get_installed_extensions(),
                         [MyTestExtension])
        self.assertEqual(extension_mgr.get_enabled_extensions(), [])

        with self.scanned_extensions([MyTestExtension]):
            extension_mgr.load()

        self.assertEqual(extension_mgr.get_installed_extensions(),
                         [MyTestExtension])

        enabled_extensions = extension_mgr.get_enabled_extensions()
        self.assertEqual(len(enabled_extensions), 1)
        self.assertIsInstance(enabled_extensions[0], MyTestExtension)

        self.assertTrue(hasattr(MyTestExtension, 'info'))
        self.assertEqual(MyTestExtension.info.name,
                         self.extension_package_name)
        self.assertIsNotNone(MyTestExtension.instance)
        self.assertTrue(hasattr(MyTestExtension, 'registration'))
        self.assertEqual(MyTestExtension.registration.name,
                         self.extension_package_name)
        self.assertTrue(MyTestExtension.registration.enabled)

    @override_settings(EXTENSIONS_ENABLED_BY_DEFAULT=[
        'djblets.extensions.tests.test_extension_manager.MyTestExtension',
    ])
    def test_load_with_enabled_by_default(self):
        """Testing ExtensionManager.load with
        settings.EXTENSIONS_ENABLED_BY_DEFAULT
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        with self.scanned_extensions([MyTestExtension]):
            extension_mgr.load()

        self.assertEqual(extension_mgr.get_installed_extensions(),
                         [MyTestExtension])

        enabled_extensions = extension_mgr.get_enabled_extensions()
        self.assertEqual(len(enabled_extensions), 1)
        self.assertIsInstance(enabled_extensions[0], MyTestExtension)

        self.assertTrue(hasattr(MyTestExtension, 'info'))
        self.assertEqual(MyTestExtension.info.name,
                         self.extension_package_name)
        self.assertIsNotNone(MyTestExtension.instance)
        self.assertTrue(hasattr(MyTestExtension, 'registration'))
        self.assertEqual(MyTestExtension.registration.name,
                         self.extension_package_name)
        self.assertTrue(MyTestExtension.registration.enabled)

    def test_load_with_new_extension(self) -> None:
        """Testing ExtensionManager.load with a newly-discovered extension"""
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.assertFalse(RegisteredExtension.objects.exists())

        # Perform a scan with an extension that has never been registered.
        # This should fetch all registrations once, check for the new one,
        # and then create it.
        queries: list[ExpectedQuery] = [
            {
                'model': RegisteredExtension,
            },
            {
                'model': RegisteredExtension,
                'where': Q(class_name=f'{__name__}.MyTestExtension'),
                'limit': 21,  # Django default that may change.
            },
            {
                'model': RegisteredExtension,
                'type': 'INSERT',
            },
        ]

        with self.scanned_extensions([MyTestExtension]):
            with assert_queries(queries):
                extension_mgr.load()

        registration = RegisteredExtension.objects.get()

        self.assertEqual(registration.class_name, MyTestExtension.id)
        self.assertEqual(registration.name, self.extension_package_name)
        self.assertFalse(registration.enabled)
        self.assertEqual(MyTestExtension.registration, registration)

        self.assertEqual(
            extension_mgr._extension_classes,
            {
                MyTestExtension.id: MyTestExtension,
            },
        )
        self.assertEqual(extension_mgr._extension_instances, {})

    def test_load_with_new_extension_newly_registered_in_db(self) -> None:
        """Testing ExtensionManager.load with a newly-discovered extension
        registered by another process during the load
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.assertFalse(RegisteredExtension.objects.exists())

        # Simulate another process registering the extension after we've
        # fetched the registrations, but before we create the new one.
        @self.spy_for(extension_mgr._get_enabled_by_default_extension_ids)
        def _get_enabled_by_default_extension_ids(
            _self: ExtensionManager,
        ) -> set[str]:
            RegisteredExtension.objects.create(
                class_name=MyTestExtension.id,
                enabled=True,
                name=self.extension_package_name,
            )

            return set()

        with transaction.atomic():
            with self.scanned_extensions([MyTestExtension]):
                extension_mgr.load()

            # The transaction should still be usable.
            registration = RegisteredExtension.objects.get()

        self.assertEqual(registration.class_name, MyTestExtension.id)
        self.assertTrue(registration.enabled)
        self.assertEqual(MyTestExtension.registration, registration)

        self.assertEqual(
            extension_mgr._extension_classes,
            {
                MyTestExtension.id: MyTestExtension,
            },
        )
        self.assertEqual(
            list(extension_mgr._extension_instances),
            [MyTestExtension.id],
        )

    def test_load_with_removed_extension(self) -> None:
        """Testing ExtensionManager.load with an extension no longer available
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        # Set up two extensions that we'll want the extension manager to
        # keep state on.
        extension1 = self.setup_extension(MyTestExtension)
        extension2 = self.setup_extension(DependentExtension1)

        self.assertEqual(
            extension_mgr.get_installed_extensions(),
            [
                MyTestExtension,
                DependentExtension1,
            ],
        )
        self.assertEqual(
            extension_mgr._extension_classes,
            {
                DependentExtension1.id: DependentExtension1,
                MyTestExtension.id: MyTestExtension,
            },
        )
        self.assertEqual(
            extension_mgr._extension_instances,
            {
                DependentExtension1.id: extension2,
                MyTestExtension.id: extension1,
            },
        )

        # Now perform a scan but with only one of those two extensions being
        # available. The scan should delete information on the now-removed
        # extension.
        with self.scanned_extensions([MyTestExtension]):
            extension_mgr.load()

        extension1 = extension_mgr.get_enabled_extension(MyTestExtension.id)
        extension2 = extension_mgr.get_enabled_extension(
            DependentExtension1.id,
        )

        self.assertIsNotNone(extension1)
        self.assertIsNone(extension2)
        self.assertEqual(
            extension_mgr.get_installed_extensions(),
            [MyTestExtension],
        )
        self.assertEqual(
            extension_mgr._extension_classes,
            {
                MyTestExtension.id: MyTestExtension,
            },
        )
        self.assertEqual(
            extension_mgr._extension_instances,
            {
                MyTestExtension.id: extension1,
            },
        )

    def test_load_with_removed_failed_extension(self) -> None:
        """Testing ExtensionManager.load with an extension that failed to
        load and is no longer available
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        # Set up an extension that's not enabled locally, but is enabled in
        # the database.
        self.setup_extension(
            MyTestExtension,
            enable=False,
        )

        registration = MyTestExtension.registration
        registration.enabled = True
        registration.save(update_fields=('enabled',))

        # Simulate a failure to initialize that extension.
        self.spy_on(
            MyTestExtension.initialize,
            owner=MyTestExtension,
            op=kgb.SpyOpRaise(Exception('Oh no')),
        )

        with self.assertLogs() as logs:
            # That failure should trigger a load error here.
            with self.scanned_extensions([MyTestExtension]):
                extension_mgr.load()

        self.assertEqual(len(logs.output), 1)
        self.assertRegex(
            logs.output[0],
            r'ERROR:djblets\.extensions\.manager:Unable to initialize '
            r'extension %s: Oh no\n'
            r'Traceback \(most recent call last\):\n.+'
            % re.escape(repr(MyTestExtension))
        )

        self.assertEqual(
            set(extension_mgr._load_errors.keys()),
            {MyTestExtension.id},
        )
        self.assertRegex(
            extension_mgr._load_errors[MyTestExtension.id],
            r'Oh no\n\n'
            r'Traceback \(most recent call last\):\n.+'
        )

        # Now load without the extension being available. Its load error
        # should be gone.
        with self.scanned_extensions([]):
            extension_mgr.load()

        self.assertEqual(extension_mgr._extension_classes, {})
        self.assertEqual(extension_mgr._extension_instances, {})
        self.assertEqual(extension_mgr._load_errors, {})

    def test_load_with_removed_requirement(self) -> None:
        """Testing ExtensionManager.load with a required extension no longer
        available
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        # Set up an extension and another extension that requires it.
        extension1 = self.setup_extension(MyTestExtension)
        extension2 = self.setup_extension(DependentExtension1)

        self.assertEqual(
            extension_mgr._extension_classes,
            {
                DependentExtension1.id: DependentExtension1,
                MyTestExtension.id: MyTestExtension,
            },
        )
        self.assertEqual(
            extension_mgr._extension_instances,
            {
                DependentExtension1.id: extension2,
                MyTestExtension.id: extension1,
            },
        )

        # Load our two known extensions.
        with self.scanned_extensions([MyTestExtension, DependentExtension1]):
            extension_mgr.load()

        self.assertEqual(DependentExtension1.info.requirements,
                         [MyTestExtension])

        # Now perform a scan with only the dependent extension available.
        # The required extension should be removed, and the dependent
        # extension should be shut down along with it.
        with self.assertLogs(manager_logger, level='WARNING') as logs:
            with self.scanned_extensions([DependentExtension1]):
                extension_mgr.load()

        self.assertEqual(
            extension_mgr._extension_classes,
            {
                DependentExtension1.id: DependentExtension1,
            },
        )
        self.assertEqual(extension_mgr._extension_instances, {})
        self.assertEqual(DependentExtension1.info.requirements, [])
        self.assertEqual(
            extension_mgr._load_errors,
            {
                DependentExtension1.id: (
                    f'Required extension {MyTestExtension.id} is not '
                    f'installed.'
                ),
            },
        )

        self.assertEqual(
            list(
                RegisteredExtension.objects
                .filter(class_name__in=[
                    MyTestExtension.id,
                    DependentExtension1.id,
                ])
                .values_list('class_name', 'enabled')
            ),
            [
                (DependentExtension1.id, True),
                (MyTestExtension.id, True),
            ],
        )

        self.assertEqual(
            logs.output,
            [
                f'ERROR:djblets.extensions.manager:Unable to initialize '
                f'extension {DependentExtension1.id}: Required extension '
                f'{MyTestExtension.id} is not installed.',

                f'WARNING:djblets.extensions.manager:Extension '
                f'{DependentExtension1.id} requires extension '
                f'{MyTestExtension.id}, which is not installed.',
            ],
        )

    def test_load_with_removed_extension_failing_import(self) -> None:
        """Testing ExtensionManager.load with an extension that can no longer
        be imported, and then becomes available again
        """
        class BrokenEntryPoint(FakeEntryPoint):
            name = 'MyTestExtension'
            value = f'{__module__}:MyTestExtension'

            def load(self) -> Any:
                raise ImportError('Oh no')

        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        extension1 = self.setup_extension(MyTestExtension)
        extension2 = self.setup_extension(DependentExtension1)

        assert extension1 is not None
        assert extension2 is not None

        all_ext_classes = (
            MyTestExtension,
            DependentExtension1,
        )

        # Perform an initial scan to set up the database and extension state
        # for our loaded extensions.
        with self.scanned_extensions(all_ext_classes):
            extension_mgr.load()

        # Simulate MyTestExtension failing to import.
        package_name = self.extension_package_name

        broken_entrypoint = BrokenEntryPoint(
            MyTestExtension,
            project_name=package_name,
        )

        entrypoint_iterator_spy = self.spy_on(
            extension_mgr._entrypoint_iterator,
            op=kgb.SpyOpReturn([
                broken_entrypoint,
                FakeEntryPoint(
                    DependentExtension1,
                    project_name=package_name,
                ),
            ]),
        )
        self.spy_on(extension_mgr._uninstall_extension)

        with self.assertLogs(manager_logger) as logs:
            extension_mgr.load()

        entrypoint_iterator_spy.unspy()

        # Both extensions should be uninitialized but not uninstalled.
        self.assertSpyNotCalled(extension_mgr._uninstall_extension)

        self.assertIsNone(MyTestExtension.instance)
        self.assertIsNone(DependentExtension1.instance)
        self.assertFalse(extension1.info.enabled)
        self.assertFalse(extension2.info.enabled)

        self.assertEqual(
            extension_mgr._extension_classes,
            {
                DependentExtension1.id: DependentExtension1,
            },
        )
        self.assertEqual(extension_mgr._extension_instances, {})

        # There should be load errors for both the extension's import error
        # and the dependent's inability to be enabled due to this extension.
        load_errors = extension_mgr._load_errors

        self.assertEqual(
            set(load_errors.keys()),
            {
                MyTestExtension.id,
                DependentExtension1.id,
            },
        )
        self.assertRegex(
            load_errors[MyTestExtension.id],
            r'^Oh no\n\nTraceback \(most recent call last\):\n.+',
        )
        self.assertEqual(
            load_errors[DependentExtension1.id],
            f'Required extension {MyTestExtension.id} is not installed.',
        )

        self.assertEqual(len(logs.output), 3)
        self.assertTrue(logs.output[0].startswith(
            f'ERROR:djblets.extensions.manager:Error loading extension '
            f'{broken_entrypoint.name}: Oh no\n'
        ))
        self.assertEqual(
            logs.output[1:],
            [
                f'ERROR:djblets.extensions.manager:Unable to initialize '
                f'extension {DependentExtension1.id}: Required extension '
                f'{MyTestExtension.id} is not installed.',

                f'WARNING:djblets.extensions.manager:Extension '
                f'{DependentExtension1.id} requires extension '
                f'{MyTestExtension.id}, which is not installed.',
            ],
        )

        # The registrations shouldn't have been updated.
        self.assertEqual(
            list(
                RegisteredExtension.objects
                .filter(class_name__in=[
                    ext_class.id
                    for ext_class in all_ext_classes
                ])
                .values_list('class_name', 'enabled')
            ),
            [
                (DependentExtension1.id, True),
                (MyTestExtension.id, True),
            ],
        )
        self.assertTrue(
            RegisteredExtension.objects
            .get(class_name=MyTestExtension.id)
            .installed
        )

        # Now make the extension available again. Both should come back.
        with self.scanned_extensions(all_ext_classes):
            extension_mgr.load()

        new_extension1 = extension_mgr.get_enabled_extension(
            MyTestExtension.id)
        new_extension2 = extension_mgr.get_enabled_extension(
            DependentExtension1.id)

        self.assertIsNotNone(new_extension1)
        self.assertIsNotNone(new_extension2)
        self.assertEqual(extension_mgr._load_errors, {})

    def test_load_with_extension_newly_enabled_in_db(self) -> None:
        """Testing ExtensionManager.load with an extension newly enabled in
        the database
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(
            MyTestExtension,
            enable=False,
        )

        # Mark the extension as enabled in the database.
        RegisteredExtension.objects.filter(
            class_name=MyTestExtension.id,
        ).update(enabled=True)

        self.spy_on(manager_mod.clear_template_caches)

        with self.scanned_extensions([MyTestExtension]):
            extension_mgr.load()

        extension = extension_mgr.get_enabled_extension(MyTestExtension.id)

        self.assertIsNotNone(extension)
        self.assertEqual(
            extension_mgr._extension_instances,
            {
                MyTestExtension.id: extension,
            },
        )

        self.assertSpyCalled(manager_mod.clear_template_caches)

    def test_load_with_extension_newly_disabled_in_db(self) -> None:
        """Testing ExtensionManager.load with an extension newly-disabled in
        the database
        """
        class MyTestExtension2(Extension):
            apps = [
                'djblets.extensions.tests.apps.templatetag_tests',
            ]

        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        extension1 = self.setup_extension(MyTestExtension)
        extension2 = self.setup_extension(MyTestExtension2)
        extension3 = self.setup_extension(DependentExtension1)
        extension4 = self.setup_extension(DependentExtension2)
        extension5 = self.setup_extension(DependentExtension3)

        assert extension1 is not None
        assert extension2 is not None
        assert extension3 is not None
        assert extension4 is not None
        assert extension5 is not None

        # Perform an initial scan to set up the database and extension state
        # for our loaded extensions.
        with self.scanned_extensions([DependentExtension1,
                                      DependentExtension2,
                                      DependentExtension3,
                                      MyTestExtension,
                                      MyTestExtension2]):
            extension_mgr.load()

        # Mark the currently-enabled extension as disabled in the database.
        RegisteredExtension.objects.filter(
            class_name=MyTestExtension.id,
        ).update(enabled=False)

        uninit_extension_spy = self.spy_on(extension_mgr._uninit_extension)
        self.spy_on(extension_mgr.disable_extension)
        self.spy_on(extension_mgr._bump_sync_gen)
        self.spy_on(extension1.shutdown)
        self.spy_on(extension2.shutdown)
        self.spy_on(extension3.shutdown)
        self.spy_on(extension4.shutdown)
        self.spy_on(extension5.shutdown)

        # Perform a load of these extensions. We should see extension1's
        # entire dependency tree shut down in the proper dependency order
        # before shutting down extension1. Extension2 should stay running
        # without being re-initialized.
        with self.assertLogs(manager_logger) as logs, \
             self.scanned_extensions([DependentExtension1,
                                      DependentExtension2,
                                      DependentExtension3,
                                      MyTestExtension,
                                      MyTestExtension2]):
            extension_mgr.load()

        self.assertSpyCalled(extension1.shutdown)
        self.assertSpyCalled(extension3.shutdown)
        self.assertSpyCalled(extension4.shutdown)
        self.assertSpyCalled(extension5.shutdown)
        self.assertSpyNotCalled(extension2.shutdown)
        self.assertSpyNotCalled(extension_mgr.disable_extension)
        self.assertSpyNotCalled(extension_mgr._bump_sync_gen)

        # Make sure that the extensions were uninitialized in the correct
        # order.
        self.assertSpyCalledWith(uninit_extension_spy.calls[0], extension3)
        self.assertSpyCalledWith(uninit_extension_spy.calls[1], extension5)
        self.assertSpyCalledWith(uninit_extension_spy.calls[2], extension4)
        self.assertSpyCalledWith(uninit_extension_spy.calls[3], extension1)

        # Check extension 1's state. It shouldn't be enabled.
        self.assertIsNone(MyTestExtension.instance)
        self.assertFalse(extension1.info.enabled)

        # Check extension 2's state. It shouldn't have changed instances.
        self.assertEqual(
            extension_mgr._extension_instances,
            {
                MyTestExtension2.id: extension2,
            },
        )
        self.assertIs(extension_mgr._extension_instances[MyTestExtension2.id],
                      extension2)

        # Check the rest of extension1's dependency tree.
        self.assertIsNone(DependentExtension1.instance)
        self.assertFalse(extension3.info.enabled)

        self.assertIsNone(DependentExtension2.instance)
        self.assertFalse(extension4.info.enabled)

        self.assertIsNone(DependentExtension3.instance)
        self.assertFalse(extension5.info.enabled)

        # Check the extension manager state. The dependents are still
        # enabled in the database and should have load errors.
        self.assertEqual(
            extension_mgr._load_errors,
            {
                DependentExtension1.id: (
                    f'Required extension {MyTestExtension.id} is not enabled.'
                ),
                DependentExtension2.id: (
                    f'Required extension {MyTestExtension.id} is not enabled.'
                ),
                DependentExtension3.id: (
                    f'Required extension {MyTestExtension.id} is not enabled.'
                ),
            },
        )
        self.assertEqual(extension_mgr._app_extension_ids,
                         {MyTestExtension2.id})

        self.assertEqual(
            logs.output,
            [
                f'ERROR:djblets.extensions.manager:Unable to initialize '
                f'extension {DependentExtension1.id}: Required extension '
                f'{MyTestExtension.id} is not enabled.',

                f'ERROR:djblets.extensions.manager:Unable to initialize '
                f'extension {DependentExtension3.id}: Required extension '
                f'{MyTestExtension.id} is not enabled.',

                f'ERROR:djblets.extensions.manager:Unable to initialize '
                f'extension {DependentExtension2.id}: Required extension '
                f'{MyTestExtension.id} is not enabled.',
            ],
        )

        # Check the registration in the database.
        registration = RegisteredExtension.objects.get(
            class_name=MyTestExtension.id,
        )
        self.assertFalse(registration.enabled)
        self.assertTrue(registration.installed)

        # The dependents should still be enabled in the database.
        dependent_registrations = list(RegisteredExtension.objects.filter(
            class_name__in=[
                DependentExtension1.id,
                DependentExtension2.id,
                DependentExtension3.id,
            ],
        ))
        self.assertEqual(len(dependent_registrations), 3)

        self.assertTrue(dependent_registrations[0].enabled)
        self.assertTrue(dependent_registrations[1].enabled)
        self.assertTrue(dependent_registrations[2].enabled)

        # Check the apps registry.
        self.assertTrue(apps.ready)
        self.assertFalse(apps.is_installed(
            'djblets.extensions.tests.apps.model_tests',
        ))
        self.assertTrue(apps.is_installed(
            'djblets.extensions.tests.apps.templatetag_tests',
        ))

    def test_load_with_failed_extension_newly_disabled_in_db(self) -> None:
        """Testing ExtensionManager.load with an extension newly-disabled in
        the database that previously failed to load
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(
            MyTestExtension,
            enable=False,
        )

        registration = MyTestExtension.registration
        registration.enabled = True
        registration.save(update_fields=('enabled',))

        self.spy_on(
            MyTestExtension.initialize,
            owner=MyTestExtension,
            op=kgb.SpyOpRaise(Exception('Oh no')),
        )

        with self.assertLogs():
            with self.scanned_extensions([MyTestExtension]):
                extension_mgr.load()

        self.assertEqual(extension_mgr._extension_instances, {})
        self.assertIn(MyTestExtension.id, extension_mgr._load_errors)

        # Mark the currently-enabled extension as disabled in the database.
        RegisteredExtension.objects.filter(
            class_name=MyTestExtension.id,
        ).update(enabled=False)

        with self.scanned_extensions([MyTestExtension]):
            extension_mgr.load()

        self.assertEqual(extension_mgr._extension_instances, {})
        self.assertEqual(extension_mgr._load_errors, {})

    def test_load_with_settings_changed_in_db(self) -> None:
        """Testing ExtensionManager.load with extension settings changed in
        the database
        """
        class MyTestExtension1(Extension):
            apps = [
                'djblets.extensions.tests.apps.model_tests',
            ]

        class MyTestExtension2(Extension):
            apps = [
                'djblets.extensions.tests.apps.templatetag_tests',
            ]

        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        extension1 = self.setup_extension(MyTestExtension1)
        extension2 = self.setup_extension(MyTestExtension2)

        assert extension1 is not None
        assert extension2 is not None

        # Update the in-database settings for extension1. We'll add a new key.
        RegisteredExtension.objects.filter(
            class_name=MyTestExtension1.id,
        ).update(settings={
            **MyTestExtension1.registration.settings,
            'test-key': 'test-value',
        })

        self.spy_on(extension_mgr.disable_extension)
        self.spy_on(extension_mgr._bump_sync_gen)
        self.spy_on(extension1.shutdown)
        self.spy_on(extension2.shutdown)
        self.spy_on(apps.set_installed_apps)

        # Load extensions. This should pick up the settings change for
        # extension1 and re-init.
        with self.scanned_extensions([MyTestExtension1, MyTestExtension2]):
            extension_mgr.load()

        self.assertSpyCalled(extension1.shutdown)
        self.assertSpyNotCalled(extension2.shutdown)
        self.assertSpyNotCalled(extension_mgr.disable_extension)
        self.assertSpyNotCalled(extension_mgr._bump_sync_gen)
        self.assertSpyCalledOnce(apps.set_installed_apps)

        # Check that extension1 has a fresh instance and the updated settings.
        new_extension1 = extension_mgr.get_enabled_extension(
            MyTestExtension1.id,
        )
        assert new_extension1 is not None

        self.assertIsNot(new_extension1, extension1)
        self.assertEqual(new_extension1.settings.get('test-key'),
                         'test-value')
        self.assertEqual(
            extension_mgr._extension_instances,
            {
                MyTestExtension1.id: new_extension1,
                MyTestExtension2.id: extension2,
            },
        )
        self.assertEqual(extension_mgr._load_errors, {})
        self.assertEqual(
            extension_mgr._app_extension_ids,
            {
                MyTestExtension1.id,
                MyTestExtension2.id,
            },
        )

        self.assertTrue(apps.ready)
        self.assertTrue(apps.is_installed(
            'djblets.extensions.tests.apps.model_tests',
        ))
        self.assertTrue(apps.is_installed(
            'djblets.extensions.tests.apps.templatetag_tests',
        ))

    def test_load_with_settings_changed_in_db_with_dependents(self) -> None:
        """Testing ExtensionManager.load with extension settings changed in
        the database and with dependent extensions
        """
        class UnrelatedExtension(Extension):
            pass

        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        all_ext_classes = (
            MyTestExtension,
            DependentExtension2,
            DependentExtension3,
            UnrelatedExtension,
        )

        for ext_class in all_ext_classes:
            self.setup_extension(ext_class)

        # Load our tree of extensions and their dependents.
        with self.scanned_extensions(all_ext_classes):
            extension_mgr.load()

        old_instances = dict(extension_mgr._extension_instances)

        # Update the in-database settings for an extension. We'll add a new
        # key.
        RegisteredExtension.objects.filter(
            class_name=MyTestExtension.id,
        ).update(settings={
            **MyTestExtension.registration.settings,
            'test-key': 'test-value',
        })

        start_extension_init_spy = \
            self.spy_on(extension_mgr._start_extension_init)

        # Load extensions again. This should pick up the settings change for
        # the extension and re-init it and its dependents.
        with self.scanned_extensions(all_ext_classes):
            extension_mgr.load()

        self.assertEqual(
            [
                call.args[0]
                for call in start_extension_init_spy.calls
            ],
            [
                MyTestExtension,
                DependentExtension2,
                DependentExtension3,
            ],
        )

        new_instances = extension_mgr._extension_instances

        self.assertEqual(set(new_instances.keys()),
                         set(old_instances.keys()))

        # The unmodified extension shouldn't have changed instances.
        self.assertIs(new_instances[UnrelatedExtension.id],
                      old_instances[UnrelatedExtension.id])

        # The modified one and its dependents should.
        for ext_class in (MyTestExtension,
                          DependentExtension2,
                          DependentExtension3):
            self.assertIsNot(new_instances[ext_class.id],
                             old_instances[ext_class.id])

        self.assertEqual(extension_mgr._load_errors, {})

    def test_load_with_settings_changed_in_db_and_requirement_disabled(
        self,
    ) -> None:
        """Testing ExtensionManager.load with extension settings changed in
        the database and its required extension newly-disabled
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        all_ext_classes = [
            MyTestExtension,
            DependentExtension1,
        ]

        for ext_class in all_ext_classes:
            self.setup_extension(ext_class)

        # Perform an initial scan to set up the database and extension state
        # for our loaded extensions.
        with self.scanned_extensions(all_ext_classes):
            extension_mgr.load()

        # Disable the required extension and change the dependent extension's
        # settings.
        RegisteredExtension.objects.filter(
            class_name=MyTestExtension.id,
        ).update(enabled=False)

        RegisteredExtension.objects.filter(
            class_name=DependentExtension1.id,
        ).update(settings={
            **DependentExtension1.registration.settings,
            'test-key': 'test-value',
        })

        uninit_extension_spy = self.spy_on(extension_mgr._uninit_extension)

        with self.assertLogs(manager_logger) as logs, \
             self.scanned_extensions(all_ext_classes):
            extension_mgr.load()

        # The dependent extension should only have been shut down once.
        self.assertEqual(
            [
                type(call.args[0])
                for call in uninit_extension_spy.calls
            ],
            [
                DependentExtension1,
                MyTestExtension,
            ],
        )

        self.assertEqual(extension_mgr._extension_instances, {})
        self.assertEqual(
            extension_mgr._load_errors,
            {
                DependentExtension1.id: (
                    f'Required extension {MyTestExtension.id} is not '
                    f'enabled.'
                ),
            },
        )
        self.assertEqual(
            logs.output,
            [
                f'ERROR:djblets.extensions.manager:Unable to initialize '
                f'extension {DependentExtension1.id}: Required extension '
                f'{MyTestExtension.id} is not enabled.',
            ],
        )

    def test_load_with_settings_saved_locally(self) -> None:
        """Testing ExtensionManager.load with extension settings saved in
        this process
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        extension = self.setup_extension(MyTestExtension)
        extension.settings['test-key'] = 'test-value'
        extension.settings.save()

        self.spy_on(extension.shutdown)

        with self.scanned_extensions([MyTestExtension]):
            extension_mgr.load()

        # This process already has the latest settings, so the extension
        # shouldn't be re-initialized.
        self.assertSpyNotCalled(extension.shutdown)
        self.assertEqual(
            extension_mgr._extension_instances,
            {
                MyTestExtension.id: extension,
            },
        )
        self.assertEqual(extension.settings.get('test-key'), 'test-value')

    def test_load_with_multiple_extensions(self) -> None:
        """Testing ExtensionManager.load with multiple extensions"""
        class MyTestExtension1(Extension):
            apps = [
                'djblets.extensions.tests.apps.model_tests',
            ]

        class MyTestExtension2(Extension):
            apps = [
                'djblets.extensions.tests.apps.templatetag_tests',
            ]

        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension1)
        self.setup_extension(MyTestExtension2)

        self.spy_on(apps.set_installed_apps)

        # Reload everything. Both extensions should come back with a single
        # app registry update.
        with self.scanned_extensions([MyTestExtension1, MyTestExtension2]):
            extension_mgr.load(full_reload=True)

        self.assertSpyCalledOnce(apps.set_installed_apps)

        self.assertEqual(
            set(extension_mgr._extension_instances.keys()),
            {
                MyTestExtension1.id,
                MyTestExtension2.id,
            },
        )
        self.assertEqual(extension_mgr._load_errors, {})
        self.assertTrue(apps.is_installed(
            'djblets.extensions.tests.apps.model_tests',
        ))
        self.assertTrue(apps.is_installed(
            'djblets.extensions.tests.apps.templatetag_tests',
        ))

    def test_load_with_requirement(self) -> None:
        """Testing ExtensionManager.load with a required extension initializes
        it first
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension)
        self.setup_extension(DependentExtension1)
        self.setup_extension(DependentExtension2)
        self.setup_extension(DependentExtension3)

        start_extension_init_spy = \
            self.spy_on(extension_mgr._start_extension_init)
        self.spy_on(apps.set_installed_apps)

        # Reload everything, and be sure to list the dependent extensions
        # first. The extension manager should reorder them to make sure the
        # dependency is first.
        with self.scanned_extensions([DependentExtension3,
                                      DependentExtension1,
                                      DependentExtension2,
                                      MyTestExtension]):
            extension_mgr.load(full_reload=True)

        self.assertEqual(
            [
                call.args[0]
                for call in start_extension_init_spy.calls
            ],
            [
                MyTestExtension,
                DependentExtension1,
                DependentExtension2,
                DependentExtension3,
            ],
        )
        self.assertSpyCallCount(apps.set_installed_apps, 3)

        self.assertEqual(
            set(extension_mgr._extension_instances.keys()),
            {
                DependentExtension1.id,
                DependentExtension2.id,
                DependentExtension3.id,
                MyTestExtension.id,
            },
        )
        self.assertEqual(extension_mgr._load_errors, {})

    def test_load_with_requirement_error(self) -> None:
        """Testing ExtensionManager.load with a required extension that failed
        to initialize
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension)
        self.setup_extension(DependentExtension1)

        self.spy_on(
            MyTestExtension.initialize,
            owner=MyTestExtension,
            op=kgb.SpyOpRaise(Exception('oh no')),
        )

        # Reload the extensions. We should see MyTestExtension fail, and
        # DependentExtension1 fail as a result.
        with self.assertLogs() as logs:
            with self.scanned_extensions([MyTestExtension,
                                          DependentExtension1]):
                extension_mgr.load(full_reload=True)

        self.assertEqual(extension_mgr._extension_instances, {})

        # We caused the "oh no" error above (which will have a traceback). So
        # just check DependentExtension1.
        self.assertEqual(
            set(extension_mgr._load_errors.keys()),
            {
                DependentExtension1.id,
                MyTestExtension.id,
            },
        )
        self.assertEqual(
            extension_mgr._load_errors[DependentExtension1.id],
            f'Required extension {MyTestExtension.id} failed to initialize.',
        )
        self.assertEqual(
            [
                record.getMessage()
                for record in logs.records
            ],
            [
                f'Unable to initialize extension {MyTestExtension!r}: '
                f'oh no',

                f'Unable to initialize extension {DependentExtension1.id}: '
                f'Required extension {MyTestExtension.id} failed to '
                f'initialize.',
            ],
        )

    def test_load_with_requirement_disabled(self) -> None:
        """Testing ExtensionManager.load with a required extension that's
        disabled
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(
            MyTestExtension,
            enable=False,
        )
        self.setup_extension(
            DependentExtension1,
            enable=False,
        )

        # Enable only the dependent extension.
        registration = DependentExtension1.registration
        registration.enabled = True
        registration.save(update_fields=('enabled',))

        with self.assertLogs() as logs:
            with self.scanned_extensions([MyTestExtension,
                                          DependentExtension1]):
                extension_mgr.load()

        self.assertEqual(extension_mgr._extension_instances, {})
        self.assertEqual(
            extension_mgr._load_errors,
            {
                DependentExtension1.id: (
                    f'Required extension {MyTestExtension.id} is not '
                    f'enabled.'
                ),
            },
        )
        self.assertEqual(
            [
                record.getMessage()
                for record in logs.records
            ],
            [
                f'Unable to initialize extension {DependentExtension1.id}: '
                f'Required extension {MyTestExtension.id} is not enabled.',
            ],
        )

    def test_load_with_requirement_not_installed(self) -> None:
        """Testing ExtensionManager.load with a required extension that's
        not installed
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        requirement_id = (
            'djblets.extensions.tests.test_extension_manager.MyTestExtension'
        )

        self.setup_extension(
            DependentExtension1,
            enable=False,
        )

        # Enable the dependent extension, but leave out its requirement.
        registration = DependentExtension1.registration
        registration.enabled = True
        registration.save(update_fields=('enabled',))

        with self.assertLogs() as logs:
            with self.scanned_extensions([DependentExtension1]):
                extension_mgr.load()

        self.assertEqual(extension_mgr._extension_instances, {})
        self.assertEqual(
            extension_mgr._load_errors,
            {
                DependentExtension1.id: (
                    f'Required extension {requirement_id} is not '
                    f'installed.'
                ),
            },
        )
        self.assertEqual(
            [
                record.getMessage()
                for record in logs.records
            ],
            [
                f'Unable to initialize extension {DependentExtension1.id}: '
                f'Required extension {requirement_id} is not installed.',
                f'Extension {DependentExtension1.id} requires extension '
                f'{requirement_id}, which is not installed.',
            ],
        )

    def test_load_with_circular_requirements(self) -> None:
        """Testing ExtensionManager.load with extensions with circular
        dependencies are skipped
        """
        class MyTestExtension1(Extension):
            requirements = [
                f'{__module__}.MyTestExtension2',
            ]

        class MyTestExtension2(Extension):
            requirements = [
                f'{__module__}.MyTestExtension1',
            ]

        class MyTestExtension3(Extension):
            requirements = [
                f'{__module__}.MyTestExtension1',
            ]

        MyTestExtension1.__qualname__ = 'MyTestExtension1'
        MyTestExtension2.__qualname__ = 'MyTestExtension2'
        MyTestExtension3.__qualname__ = 'MyTestExtension3'

        extension_classes = (
            MyTestExtension1,
            MyTestExtension2,
            MyTestExtension3,
        )

        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(
            MyTestExtension1,
            enable=False,
        )
        self.setup_extension(
            MyTestExtension2,
            enable=False,
        )
        self.setup_extension(
            MyTestExtension3,
            enable=False,
        )

        for ext_class in extension_classes:
            registration = ext_class.registration
            registration.enabled = True
            registration.save(update_fields=('enabled',))

        with self.assertLogs() as logs:
            with self.scanned_extensions(extension_classes):
                extension_mgr.load()

        self.assertEqual(extension_mgr._extension_instances, {})
        self.assertEqual(
            extension_mgr._load_errors,
            {
                MyTestExtension1.id: (
                    "This extension's requirements could not be resolved "
                    "because of circular requirements."
                ),
                MyTestExtension2.id: (
                    "This extension's requirements could not be resolved "
                    "because of circular requirements."
                ),
                MyTestExtension3.id: (
                    "This extension's requirements could not be resolved "
                    "because of circular requirements."
                ),
            },
        )
        self.assertEqual(
            [
                record.getMessage()
                for record in logs.records
            ],
            [
                f'Unable to initialize extension {MyTestExtension1.id}: '
                f"This extension's requirements could not be resolved "
                f"because of circular requirements.",

                f'Unable to initialize extension {MyTestExtension2.id}: '
                f"This extension's requirements could not be resolved "
                f"because of circular requirements.",

                f'Unable to initialize extension {MyTestExtension3.id}: '
                f"This extension's requirements could not be resolved "
                f"because of circular requirements.",
            ],
        )

    def test_load_with_app_error(self) -> None:
        """Testing ExtensionManager.load with an extension with an app
        registration error
        """
        class MyTestExtension1(Extension):
            apps = [
                'djblets.extensions.tests.apps.model_tests',
            ]

        class MyTestExtensionBadApp(Extension):
            apps = [
                'djblets.extensions.tests.apps.does_not_exist',
            ]

        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension1)
        self.setup_extension(
            MyTestExtensionBadApp,
            enable=False,
        )

        registration = MyTestExtensionBadApp.registration
        registration.enabled = True
        registration.save(update_fields=('enabled',))

        with self.assertLogs() as logs:
            with self.scanned_extensions([MyTestExtension1,
                                          MyTestExtensionBadApp]):
                extension_mgr.load(full_reload=True)

        self.assertEqual(
            set(extension_mgr._extension_instances.keys()),
            {
                MyTestExtension1.id,
            },
        )
        self.assertEqual(
            set(extension_mgr._load_errors.keys()),
            {
                MyTestExtensionBadApp.id,
            },
        )
        self.assertTrue(apps.ready)
        self.assertTrue(apps.is_installed(
            'djblets.extensions.tests.apps.model_tests',
        ))
        self.assertNotIn('djblets.extensions.tests.apps.does_not_exist',
                         settings.INSTALLED_APPS)
        self.assertEqual(extension_mgr._app_extension_ids,
                         {MyTestExtension1.id})
        self.assertEqual(
            [
                record.getMessage()
                for record in logs.records
            ],
            [
                'Unable to install apps for a batch of extensions. Trying '
                "each extension separately: No module named "
                "'djblets.extensions.tests.apps.does_not_exist'",

                f'Unexpected error initializing extension '
                f'{MyTestExtensionBadApp.id}: No module named '
                f"'djblets.extensions.tests.apps.does_not_exist'",
            ],
        )

    def test_load_with_app_add_error(self) -> None:
        """Testing ExtensionManager.load with an error adding an app to
        INSTALLED_APPS partway through a batch
        """
        class MyTestExtension1(Extension):
            apps = [
                'djblets.extensions.tests.apps.model_tests',
            ]

        class MyTestExtension2(Extension):
            apps = [
                'djblets.extensions.tests.apps.evolve_tests',
            ]

        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension1)
        self.setup_extension(
            MyTestExtension2,
            enable=False,
        )

        registration = MyTestExtension2.registration
        registration.enabled = True
        registration.save(update_fields=('enabled',))

        installed_apps_setting = extension_mgr._installed_apps_setting

        @self.spy_for(installed_apps_setting.add)
        def _add(_self, item) -> None:
            if item == 'djblets.extensions.tests.apps.evolve_tests':
                raise Exception('Oh no')

            self.get_spy(installed_apps_setting.add).call_original(item)

        with self.assertLogs():
            with self.scanned_extensions([MyTestExtension1,
                                          MyTestExtension2]):
                extension_mgr.load(full_reload=True)

        self.assertEqual(
            set(extension_mgr._extension_instances.keys()),
            {
                MyTestExtension1.id,
            },
        )
        self.assertEqual(
            set(extension_mgr._load_errors.keys()),
            {
                MyTestExtension2.id,
            },
        )
        self.assertTrue(apps.ready)
        self.assertEqual(
            installed_apps_setting.ref_counts.get(
                'djblets.extensions.tests.apps.model_tests'),
            1)
        self.assertNotIn('djblets.extensions.tests.apps.evolve_tests',
                         settings.INSTALLED_APPS)
        self.assertEqual(extension_mgr._app_extension_ids,
                         {MyTestExtension1.id})

    def test_load_with_admin_site(self):
        """Testing ExtensionManager.load with has_admin_site=True"""
        class AdminSiteMyTestExtension(HooksTestExtension):
            has_admin_site = True

        manager = self.extension_mgr

        @self.spy_for(manager._init_admin_site)
        def _init_admin_site(_self, *args, **kwargs):
            self.assertIsNotNone(AdminSiteMyTestExtension.instance)
            self.assertIsInstance(AdminSiteMyTestExtension.instance,
                                  AdminSiteMyTestExtension)

            return manager._init_admin_site.call_original(*args, **kwargs)

        extension = self.setup_extension(AdminSiteMyTestExtension)

        self.assertEqual(manager.get_installed_extensions(),
                         [AdminSiteMyTestExtension])
        self.assertEqual(manager.get_enabled_extensions(), [extension])
        self.assertIs(AdminSiteMyTestExtension.instance, extension)

        self.assertIsNotNone(extension.admin_site)
        self.assertEqual(extension.admin_site.name, 'djblets.extensions.tests')

    def test_load_with_admin_site_failure(self):
        """Testing ExtensionManager.load with extension error setting up
        admin site
        """
        class AdminSiteMyTestExtension(HooksTestExtension):
            has_admin_site = True

        extension = self.setup_extension(AdminSiteMyTestExtension)
        manager = self.extension_mgr

        self.assertEqual(manager.get_installed_extensions(),
                         [AdminSiteMyTestExtension])
        self.assertEqual(manager.get_enabled_extensions(), [extension])
        self.assertIs(AdminSiteMyTestExtension.instance, extension)
        self.assertEqual(len(URLHook.hooks), 1)

        @self.spy_for(manager._init_admin_site)
        def _init_admin_site(*args, **kwargs):
            raise Exception('admin site failed!')

        with self.scanned_extensions([AdminSiteMyTestExtension]):
            self.extension_mgr.load(full_reload=True)

        self.assertEqual(manager.get_installed_extensions(),
                         [AdminSiteMyTestExtension])
        self.assertEqual(manager.get_enabled_extensions(), [])
        self.assertIsNone(AdminSiteMyTestExtension.instance)
        self.assertEqual(len(URLHook.hooks), 0)
        self.assertTrue(manager._load_errors[extension.id].startswith(
            'admin site failed!\n\nTraceback'))

    def test_load_with_admin_urls_failure(self):
        """Testing ExtensionManager.load with extension error setting up
        admin URLs
        """
        extension = self.setup_extension(HooksTestExtension)
        manager = self.extension_mgr

        self.assertEqual(manager.get_installed_extensions(),
                         [HooksTestExtension])
        self.assertEqual(manager.get_enabled_extensions(), [extension])
        self.assertIs(HooksTestExtension.instance, extension)
        self.assertEqual(len(URLHook.hooks), 1)
        self.assertEqual(manager._load_errors, {})

        @self.spy_for(manager._install_admin_urls)
        def _install_admin_urls(*args, **kwargs):
            raise Exception('admin URLs failed!')

        with self.scanned_extensions([HooksTestExtension]):
            self.extension_mgr.load(full_reload=True)

        self.assertEqual(manager.get_installed_extensions(),
                         [HooksTestExtension])
        self.assertEqual(manager.get_enabled_extensions(), [])
        self.assertIsNone(HooksTestExtension.instance)
        self.assertEqual(len(URLHook.hooks), 0)
        self.assertIn(extension.id, manager._load_errors)
        self.assertTrue(manager._load_errors[extension.id].startswith(
            'admin URLs failed!\n\nTraceback'))

    def test_sync_database_with_no_settings_version(self):
        """Testing ExtensionManager synchronizes database when no version
        found in settings (new install)
        """
        extension_mgr = self.extension_mgr

        self.setup_extension(MyTestExtension, enable=False)
        extension = MyTestExtension(extension_mgr)
        extension.registration.installed = True
        extension.registration.save()

        self.assertNotIn(extension_mgr.VERSION_SETTINGS_KEY,
                         extension.settings)

        self.spy_on(extension_mgr._sync_database, call_original=False)

        extension = extension_mgr.enable_extension(MyTestExtension.id)

        self.assertTrue(extension.registration.installed)
        self.assertSpyCalled(extension_mgr._sync_database)
        self.assertIn(extension_mgr.VERSION_SETTINGS_KEY, extension.settings)
        self.assertEqual(
            extension.settings[extension_mgr.VERSION_SETTINGS_KEY],
            extension.info.version)

    def test_sync_database_with_old_settings_version(self):
        """Testing ExtensionManager synchronizes database when old version
        found in settings (upgrade)
        """
        extension_mgr = self.extension_mgr

        self.setup_extension(MyTestExtension, enable=False)
        extension = MyTestExtension(extension_mgr)
        extension.registration.installed = True
        extension.registration.save()

        self.assertNotIn(extension_mgr.VERSION_SETTINGS_KEY,
                         extension.settings)
        extension.settings.set(extension_mgr.VERSION_SETTINGS_KEY, '0.5')
        extension.settings.save()

        self.spy_on(extension_mgr._sync_database, call_original=False)

        extension = extension_mgr.enable_extension(MyTestExtension.id)

        self.assertTrue(extension.registration.installed)
        self.assertSpyCalled(extension_mgr._sync_database)
        self.assertIn(extension_mgr.VERSION_SETTINGS_KEY, extension.settings)
        self.assertEqual(
            extension.settings[extension_mgr.VERSION_SETTINGS_KEY],
            extension.info.version)

    def test_sync_database_with_current_settings_version(self):
        """Testing ExtensionManager doesn't synchronize database when current
        version found in settings
        """
        extension_mgr = self.extension_mgr

        self.setup_extension(MyTestExtension, enable=False)
        extension = MyTestExtension(extension_mgr)
        extension.registration.installed = True
        extension.registration.save()

        self.assertNotIn(extension_mgr.VERSION_SETTINGS_KEY,
                         extension.settings)
        extension.settings.set(extension_mgr.VERSION_SETTINGS_KEY,
                               extension.info.version)
        extension.settings.save()

        self.spy_on(extension_mgr._sync_database, call_original=False)

        extension = extension_mgr.enable_extension(MyTestExtension.id)

        self.assertTrue(extension.registration.installed)
        self.assertSpyNotCalled(extension_mgr._sync_database)
        self.assertIn(extension_mgr.VERSION_SETTINGS_KEY, extension.settings)
        self.assertEqual(
            extension.settings[extension_mgr.VERSION_SETTINGS_KEY],
            extension.info.version)

    def test_sync_database_with_newer_settings_version(self):
        """Testing ExtensionManager doesn't synchronize database when newer
        version found in settings (downgrade)
        """
        extension_mgr = self.extension_mgr

        self.setup_extension(MyTestExtension, enable=False)
        extension = MyTestExtension(extension_mgr)
        extension.registration.installed = True
        extension.registration.save()

        self.assertNotIn(extension_mgr.VERSION_SETTINGS_KEY,
                         extension.settings)
        extension.settings.set(extension_mgr.VERSION_SETTINGS_KEY, '100.0')
        extension.settings.save()

        self.spy_on(extension_mgr._sync_database, call_original=False)
        self.spy_on(manager_logger.warning)

        extension = extension_mgr.enable_extension(MyTestExtension.id)

        self.assertTrue(extension.registration.installed)
        self.assertSpyNotCalled(extension_mgr._sync_database)
        self.assertIn(extension_mgr.VERSION_SETTINGS_KEY, extension.settings)
        self.assertEqual(
            extension.settings[extension_mgr.VERSION_SETTINGS_KEY],
            '100.0')
        self.assertIn('is older than the version recorded',
                      manager_logger.warning.spy.calls[-1].args[0])

    def test_install_extension_media_with_no_version_file(self):
        """Testing ExtensionManager installs media when no version file exists
        in the media directory (new install or upgrade from pre-version file)
        """
        extension_mgr = self.extension_mgr

        self.setup_extension(MyTestExtension, enable=False)
        extension = MyTestExtension(extension_mgr)
        extension.registration.installed = True
        extension.registration.enabled = True
        extension.registration.save()
        MyTestExtension.instance = extension

        self._rebuild_media_dirs(extension)

        extension_mgr.should_install_static_media = True

        self.spy_on(extension_mgr.install_extension_media)
        self.spy_on(extension_mgr._install_extension_media_internal,
                    call_original=False)

        # Fake the current version being installed.
        version_filename = os.path.join(extension.info.installed_static_path,
                                        '.version')
        self.assertFalse(os.path.exists(version_filename))

        # Enable the extension. We shouldn't install anything.
        extension = extension_mgr.enable_extension(MyTestExtension.id)
        self.assertTrue(extension.registration.installed)

        self.assertSpyCallCount(extension_mgr.install_extension_media, 1)
        self.assertSpyCallCount(
            extension_mgr._install_extension_media_internal, 1)

        with open(version_filename, 'r') as fp:
            self.assertEqual(fp.read().strip(), extension.info.version)

    def test_install_extension_media_with_outdated_version(self):
        """Testing ExtensionManager installs media when version file is
        older than the current version (upgrade)
        """
        extension_mgr = self.extension_mgr

        self.setup_extension(MyTestExtension, enable=False)
        extension = MyTestExtension(extension_mgr)
        extension.registration.installed = True
        extension.registration.enabled = True
        extension.registration.save()
        MyTestExtension.instance = extension

        self._rebuild_media_dirs(extension)

        extension_mgr.should_install_static_media = True

        self.spy_on(extension_mgr.install_extension_media)
        self.spy_on(extension_mgr._install_extension_media_internal,
                    call_original=False)

        # Fake the current version being installed.
        version_filename = os.path.join(extension.info.installed_static_path,
                                        '.version')

        with open(version_filename, 'w') as fp:
            fp.write('0.5\n')

        # Enable the extension. We shouldn't install anything.
        extension = extension_mgr.enable_extension(MyTestExtension.id)
        self.assertTrue(extension.registration.installed)

        self.assertSpyCallCount(extension_mgr.install_extension_media, 1)
        self.assertSpyCallCount(
            extension_mgr._install_extension_media_internal, 1)

        with open(version_filename, 'r') as fp:
            self.assertEqual(fp.read().strip(), extension.info.version)

    def test_install_extension_media_with_newer_version(self):
        """Testing ExtensionManager installs media when version file is
        newer than the current version (downgrade)
        """
        extension_mgr = self.extension_mgr

        self.setup_extension(MyTestExtension, enable=False)
        extension = MyTestExtension(extension_mgr)
        extension.registration.installed = True
        extension.registration.enabled = True
        extension.registration.save()
        MyTestExtension.instance = extension

        self._rebuild_media_dirs(extension)

        extension_mgr.should_install_static_media = True

        self.spy_on(extension_mgr.install_extension_media)
        self.spy_on(extension_mgr._install_extension_media_internal,
                    call_original=False)

        # Fake the current version being installed.
        version_filename = os.path.join(extension.info.installed_static_path,
                                        '.version')

        with open(version_filename, 'w') as fp:
            fp.write('100.0\n')

        # Enable the extension. We shouldn't install anything.
        extension = extension_mgr.enable_extension(MyTestExtension.id)
        self.assertTrue(extension.registration.installed)

        self.assertSpyCallCount(extension_mgr.install_extension_media, 1)
        self.assertSpyCallCount(
            extension_mgr._install_extension_media_internal, 1)

        with open(version_filename, 'r') as fp:
            self.assertEqual(fp.read().strip(), extension.info.version)

    def test_install_extension_media_with_permission_error(self):
        """Testing ExtensionManager media installation with permission error
        when copying media files
        """
        extension_mgr = self.extension_mgr

        self.setup_extension(HooksTestExtension, enable=False)
        extension = HooksTestExtension(extension_mgr)
        extension.shutdown()

        self.assertEqual(len(URLHook.hooks), 0)

        self._rebuild_media_dirs(extension)

        extension_mgr.should_install_static_media = True

        @self.spy_for(shutil.copytree)
        def _copytree(*args, **kwargs):
            raise shutil.Error()

        self.spy_on(extension_mgr.install_extension_media)
        self.spy_on(extension.info.has_resource,
                    op=kgb.SpyOpReturn(True))

        message = (
            'Unable to install static media files for this extension. '
            'The extension will not work correctly without them. Please '
            'make sure that "%s", its contents, and its parent directory '
            'are owned by the web server.'
        ) % os.path.join(
            settings.STATIC_ROOT, 'ext',
            'djblets.extensions.tests.test_extension_manager.'
            'HooksTestExtension'
        )

        with self.assertRaisesMessage(EnablingExtensionError, message):
            extension_mgr.enable_extension(HooksTestExtension.id)

        self.assertSpyCallCount(extension_mgr.install_extension_media, 1)
        self.assertFalse(os.path.exists(
            os.path.join(extension.info.installed_static_path, '.version')))
        self.assertEqual(extension_mgr.get_installed_extensions(),
                         [HooksTestExtension])
        self.assertEqual(extension_mgr.get_enabled_extensions(), [])
        self.assertIsNone(HooksTestExtension.instance)
        self.assertEqual(len(URLHook.hooks), 0)

    def test_install_extension_media_with_lock_error(self):
        """Testing ExtensionManager media installation with error when locking
        static directory
        """
        extension_mgr = self.extension_mgr

        self.setup_extension(HooksTestExtension, enable=False)
        extension = HooksTestExtension(extension_mgr)
        extension.shutdown()

        self._rebuild_media_dirs(extension)

        extension_mgr.should_install_static_media = True
        extension_mgr._MEDIA_LOCK_SLEEP_TIME_SECS = 0

        @self.spy_for(extension_mgr._open_lock_file)
        def _open_lock_file(*args, **kwargs):
            raise IOError(errno.EAGAIN, 'Try again')

        self.spy_on(extension_mgr.install_extension_media)
        self.spy_on(extension_mgr._install_extension_media_internal,
                    call_original=False)

        message = (
            'Unable to install static media files for this extension. There '
            'have been 10 attempts to install the media files. Please make '
            'sure that "%s", its contents, its parent directory, and "%s" are '
            'writable by the web server.'
        ) % (
            os.path.join(
                settings.STATIC_ROOT, 'ext',
                'djblets.extensions.tests.test_extension_manager'
                '.HooksTestExtension'
            ),
            tempfile.gettempdir()
        )

        with self.assertRaisesMessage(EnablingExtensionError, message):
            extension_mgr.enable_extension(HooksTestExtension.id)

        self.assertSpyCallCount(extension_mgr.install_extension_media, 1)
        self.assertSpyNotCalled(
            extension_mgr._install_extension_media_internal)

        self.assertFalse(os.path.exists(
            os.path.join(extension.info.installed_static_path, '.version')))

        self.assertEqual(extension_mgr.get_installed_extensions(),
                         [HooksTestExtension])
        self.assertEqual(extension_mgr.get_enabled_extensions(), [])
        self.assertIsNone(HooksTestExtension.instance)
        self.assertEqual(len(URLHook.hooks), 0)

    def test_install_media_concurrent_threads(self):
        """Testing ExtensionManager installs media safely with multiple
        threads
        """
        extension_mgr = self.extension_mgr

        # Manually mark the extension as installed and enabled without going
        # through the enable process, since we don't want to trigger any
        # static media saving yet.
        self.setup_extension(MyTestExtension, enable=False)
        extension = MyTestExtension(extension_mgr)
        extension.registration.installed = True
        extension.registration.enabled = True
        extension.registration.save()
        MyTestExtension.instance = extension

        self._rebuild_media_dirs(extension)

        extension_mgr.should_install_static_media = True

        self.assertEqual(len(extension_mgr.get_installed_extensions()), 1)

        self.spy_on(extension_mgr.install_extension_media)
        self.spy_on(extension_mgr._install_extension_media_internal,
                    call_original=False)

        # Simulate numerous simultaneous attempts at installing static media.
        self._run_thread_test(
            lambda: extension_mgr.install_extension_media(extension.__class__))

        self.assertEqual(
            len(extension_mgr.install_extension_media.calls), 2)
        self.assertEqual(
            len(extension_mgr._install_extension_media_internal.calls), 1)
        self.assertEqual(self.exceptions, [])

        version_filename = os.path.join(extension.info.installed_static_path,
                                        '.version')

        with open(version_filename, 'r') as fp:
            self.assertEqual(fp.read().strip(), extension.info.version)

    def test_install_extension_media_with_current_version(self):
        """Testing ExtensionManager doesn't install media when version file
        matches current version
        """
        extension_mgr = self.extension_mgr

        self.setup_extension(MyTestExtension, enable=False)
        extension = MyTestExtension(extension_mgr)
        MyTestExtension.registration.installed = True
        MyTestExtension.registration.enabled = True
        MyTestExtension.registration.save()
        MyTestExtension.instance = extension

        self._rebuild_media_dirs(extension)

        extension_mgr.should_install_static_media = True

        self.spy_on(extension_mgr.install_extension_media)
        self.spy_on(extension_mgr._install_extension_media_internal,
                    call_original=False)

        # Fake the current version being installed.
        version_filename = os.path.join(extension.info.installed_static_path,
                                        '.version')

        with open(version_filename, 'w') as fp:
            fp.write('%s\n' % extension.info.version)

        # Enable the extension. We shouldn't install anything.
        extension = extension_mgr.enable_extension(MyTestExtension.id)
        self.assertTrue(extension.registration.installed)

        self.assertEqual(len(extension_mgr.install_extension_media.calls), 1)
        self.assertEqual(
            len(extension_mgr._install_extension_media_internal.calls), 0)

        with open(version_filename, 'r') as fp:
            self.assertEqual(fp.read().strip(), extension.info.version)

    def test_enable_extension_registers_static_bundles(self):
        """Testing ExtensionManager.enable_extension registers static bundles
        """
        class MyTestExtensionWithBundles(Extension):
            css_bundles = {
                'default': {
                    'source_filenames': ['test.css'],
                }
            }

            js_bundles = {
                'default': {
                    'source_filenames': ['test.js'],
                }
            }

        pipeline_settings.STYLESHEETS = {}
        pipeline_settings.JAVASCRIPT = {}

        extension = self.setup_extension(MyTestExtensionWithBundles)

        self.assertEqual(len(pipeline_settings.STYLESHEETS), 1)
        self.assertEqual(len(pipeline_settings.JAVASCRIPT), 1)

        key = '%s-default' % extension.id
        self.assertIn(key, pipeline_settings.STYLESHEETS)
        self.assertIn(key, pipeline_settings.JAVASCRIPT)

        css_bundle = pipeline_settings.STYLESHEETS[key]
        js_bundle = pipeline_settings.JAVASCRIPT[key]

        self.assertIn('source_filenames', css_bundle)
        self.assertEqual(css_bundle['source_filenames'],
                         ['ext/%s/test.css' % extension.id])

        self.assertIn('output_filename', css_bundle)
        self.assertEqual(css_bundle['output_filename'],
                         'ext/%s/css/default.min.css' % extension.id)

        self.assertIn('source_filenames', js_bundle)
        self.assertEqual(js_bundle['source_filenames'],
                         ['ext/%s/test.js' % extension.id])

        self.assertIn('output_filename', js_bundle)
        self.assertEqual(js_bundle['output_filename'],
                         'ext/%s/js/default.min.js' % extension.id)

    def test_enable_extension_registers_context_processors(self):
        """Testing ExtensionManager.enable_extension registers template
        context processors
        """
        class MyTestExtensionWithContextProcessors(Extension):
            context_processors = ['my_custom_processor']

        # Back up the list, so we can replace it later.
        if hasattr(settings, 'TEMPLATES'):
            orig_context_processors_list = \
                list(settings.TEMPLATES[0]['OPTIONS']['context_processors'])
        else:
            orig_context_processors_list = \
                list(settings.TEMPLATE_CONTEXT_PROCESSORS)

        # Sanity-check that the context processor didn't wind up in here.
        self.assertNotIn('my_custom_processor', orig_context_processors_list)

        try:
            extension = self.setup_extension(
                MyTestExtensionWithContextProcessors)

            # We have to re-fetch these lists now, since they may have
            # been normalized to lists.
            if hasattr(settings, 'TEMPLATES'):
                context_processors_list = \
                    settings.TEMPLATES[0]['OPTIONS']['context_processors']
            else:
                context_processors_list = \
                    settings.TEMPLATE_CONTEXT_PROCESSORS

            # This should have been added, since the extension was enabled.
            self.assertIn('my_custom_processor', context_processors_list)

            # Shutting down the extension should remove the context
            # processor.
            self.extension_mgr.disable_extension(extension.id)
            self.assertNotIn('my_custom_processor',
                             context_processors_list)
        finally:
            if hasattr(settings, 'TEMPLATES'):
                settings.TEMPLATES[0]['OPTIONS']['context_processors'] = \
                    orig_context_processors_list
            else:
                settings.TEMPLATE_CONTEXT_PROCESSORS = \
                    orig_context_processors_list

    def test_enable_extension_registers_template_tags(self):
        """Testing ExtensionManager.enable_extension registers template tags"""
        class MyTestExtensionWithModule(Extension):
            __module__ = ('djblets.extensions.tests.apps'
                          '.templatetag_tests.__init__')

        templatetags_module = \
            'djblets.extensions.tests.apps.templatetag_tests.templatetags'

        def _check_state(enabled):
            if enabled:
                self.assertEqual(
                    Template(template_str).render(Context({})),
                    'Hello, world!')
            else:
                with self.assertRaisesRegex(TemplateSyntaxError,
                                            'is not a (valid|registered) tag '
                                            'library'):
                    Template(template_str).render(Context({}))

        template_str = (
            '{% load templatetag_tests %}'
            '{% my_extension_template_tag %}'
        )

        # Sanity-check that the template tag module isn't registered.
        _check_state(enabled=False)

        # Enabling the extension should register the template tags module and
        # clear the cache.
        extension = self.setup_extension(MyTestExtensionWithModule)

        _check_state(enabled=True)

        # Shutting down the extension should remove the template tags module
        # and clear the cache.
        self.extension_mgr.disable_extension(extension.id)

        _check_state(enabled=False)

        # Other libraries should still work.
        Template('{% load djblets_js djblets_extensions %}').render(
            Context({}))

    def test_enable_extension_evolve_with_models(self):
        """Testing ExtensionManager.enable_extension synchronizes database
        models
        """
        self.spy_on(Evolver.evolve,
                    owner=Evolver)

        class MyTestExtensionWithApps(Extension):
            apps = [
                'djblets.extensions.tests.apps.model_tests',
            ]

        extension = self.setup_extension(MyTestExtensionWithApps)

        self.assertTrue(Evolver.evolve.called)

        from djblets.extensions.tests.apps.model_tests.models import \
            MyTestExtensionModel

        # We should be able to create entries and query them.
        MyTestExtensionModel.objects.create(test_field='test')
        self.assertEqual(MyTestExtensionModel.objects.count(), 1)

        # Re-enabling shouldn't break anything.
        self.extension_mgr.disable_extension(extension.id)
        self.extension_mgr.enable_extension(extension.id)
        self.assertEqual(MyTestExtensionModel.objects.count(), 1)

    def test_enable_extension_rebuilds_related_model_caches(self) -> None:
        """Testing ExtensionManager.enable_extension rebuilds cached relation
        trees on models that the extension's models relate to
        """
        # Import the extension's model before its app is installed. The model
        # is registered in the app registry, but isn't reachable through any
        # AppConfig, so it won't appear in User's relation tree.
        from djblets.extensions.tests.apps.model_tests.models import \
            MyTestExtensionRelatedModel

        # Access the relation tree now, both to sanity-check that the
        # relation is absent and to warm the cache for the tree in that state.
        self.assertNotIn('test_extension_related_models',
                         {f.name for f in User._meta.get_fields()})

        class MyTestExtensionWithApps(Extension):
            apps = [
                'djblets.extensions.tests.apps.model_tests',
            ]

        extension = self.setup_extension(MyTestExtensionWithApps)

        # Enabling the extension must expire the stale cache. Django's
        # Apps.set_installed_apps() doesn't do this on its own.
        self.assertIn('test_extension_related_models',
                      {f.name for f in User._meta.get_fields()})

        user = User.objects.create(username='test-user')
        MyTestExtensionRelatedModel.objects.create(owner=user)
        self.assertEqual(user.test_extension_related_models.count(), 1)

        # Re-enabling shouldn't break anything.
        self.extension_mgr.disable_extension(extension.id)

        self.assertNotIn('test_extension_related_models',
                         {f.name for f in User._meta.get_fields()})

        self.extension_mgr.enable_extension(extension.id)

        self.assertIn('test_extension_related_models',
                      {f.name for f in User._meta.get_fields()})
        self.assertEqual(user.test_extension_related_models.count(), 1)

    def test_enable_extension_evolve_without_models(self):
        """Testing ExtensionManager.enable_extension does not synchronize
        database models if extension does not have any
        """
        self.spy_on(Evolver.evolve,
                    owner=Evolver)

        class MyTestExtensionWithApps(Extension):
            apps = [
                'djblets.extensions.tests.apps',
            ]

        self.setup_extension(MyTestExtensionWithApps)

        self.assertFalse(Evolver.evolve.called)

    def test_enable_extension_evolve_with_pending_evolutions(self):
        """Testing ExtensionManager.enable_extension evolves database models
        when pending evolutions found
        """
        from django_evolution.models import Version
        from django_evolution.signature import AppSignature, ModelSignature

        self.spy_on(Evolver.evolve,
                    owner=Evolver)

        class MyTestExtensionWithApps(Extension):
            apps = [
                'djblets.extensions.tests.apps.evolve_tests',
            ]

        # We need to set some initial state in the database for the model and
        # for the evolution history.
        connection.cursor().execute(
            'CREATE TABLE evolve_tests_testevolveextensionmodel ('
            '    id INTEGER PRIMARY KEY AUTOINCREMENT,'
            '    test_field VARCHAR(16) NOT NULL'
            ')')

        from djblets.extensions.tests.apps.evolve_tests.models import \
            TestEvolveExtensionModel

        latest_version = Version.objects.current_version()

        model_sig = ModelSignature.from_model(TestEvolveExtensionModel)
        model_sig.remove_field_sig('new_field')

        app_sig = AppSignature(app_id='evolve_tests')
        app_sig.add_model_sig(model_sig)

        latest_version.signature.add_app_sig(app_sig)
        latest_version.save()

        # We can now enable the extension, which will perform an evolution.
        extension = self.setup_extension(MyTestExtensionWithApps)

        self.assertTrue(Evolver.evolve.called)

        # We should be able to create entries and query them.
        TestEvolveExtensionModel.objects.create(test_field='test')
        self.assertEqual(TestEvolveExtensionModel.objects.count(), 1)

        # We're now going to shut down and re-enable, but with a different
        # version of the model. This should trigger an evolution sequence.
        self.extension_mgr.disable_extension(extension.id)

        self.extension_mgr.enable_extension(extension.id)

        TestEvolveExtensionModel.objects.create(test_field='test',
                                                new_field=100)
        self.assertEqual(TestEvolveExtensionModel.objects.count(), 2)

        obj = TestEvolveExtensionModel.objects.get(pk=2)
        self.assertEqual(obj.new_field, 100)

    def test_enable_extension_evolve_with_applied_evolutions(self):
        """Testing ExtensionManager.enable_extension evolves database models
        when all evolutions are already applied
        """
        from django_evolution.models import Evolution, Version
        from django_evolution.signature import AppSignature, ModelSignature

        self.spy_on(Evolver.evolve,
                    owner=Evolver)

        class MyTestExtensionWithApps(Extension):
            apps = [
                'djblets.extensions.tests.apps.evolve_tests',
            ]

        # We need to set some initial state in the database for the model and
        # for the evolution history.
        connection.cursor().execute(
            'CREATE TABLE evolve_tests_testevolveextensionmodel ('
            '    id INTEGER PRIMARY KEY AUTOINCREMENT,'
            '    test_field VARCHAR(16) NOT NULL'
            ')')

        from djblets.extensions.tests.apps.model_tests.models import \
            MyTestExtensionModel

        latest_version = Version.objects.current_version()
        signature = latest_version.signature.clone()

        model_sig = ModelSignature.from_model(MyTestExtensionModel)
        model_sig.model_name = 'TestEvolveExtensionModel'
        model_sig.table_name = 'evolve_tests_testevolveextensionmodel'

        app_sig = AppSignature(app_id='evolve_tests')
        app_sig.add_model_sig(model_sig)
        signature.add_app_sig(app_sig)

        version = Version.objects.create(signature=signature)
        Evolution.objects.create(version=version,
                                 app_label='evolve_tests',
                                 label='add_new_field')

        # We can now enable the extension, which will perform an evolution.
        self.setup_extension(MyTestExtensionWithApps)

        self.assertFalse(Evolver.evolve.called)

    def test_disable_extension_unregisters_static_bundles(self) -> None:
        """Testing ExtensionManager.disable_extension unregisters static
        bundles
        """
        class MyTestExtensionWithBundles(Extension):
            css_bundles = {
                'default': {
                    'source_filenames': ['test.css'],
                }
            }

            js_bundles = {
                'default': {
                    'source_filenames': ['test.js'],
                }
            }

        pipeline_settings.STYLESHEETS = {}
        pipeline_settings.JAVASCRIPT = {}

        extension = self.setup_extension(MyTestExtensionWithBundles)

        self.assertEqual(len(pipeline_settings.STYLESHEETS), 1)
        self.assertEqual(len(pipeline_settings.JAVASCRIPT), 1)

        self.extension_mgr.disable_extension(extension.id)

        self.assertEqual(len(pipeline_settings.STYLESHEETS), 0)
        self.assertEqual(len(pipeline_settings.JAVASCRIPT), 0)

    @override_settings(EXTENSIONS_ALWAYS_ENABLED=[
        'djblets.extensions.tests.test_extension_manager.MyTestExtension',
    ])
    def test_disable_extension_with_always_enabled(self) -> None:
        """Testing ExtensionManager.disable_extension with always-enabled
        extension
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension, enable=False)

        with self.scanned_extensions([MyTestExtension]):
            extension_mgr.load()

        self.assertEqual(extension_mgr.get_installed_extensions(),
                         [MyTestExtension])

        message = 'This extension cannot be disabled.'

        with self.assertRaisesMessage(DisablingExtensionError, message):
            extension_mgr.disable_extension(MyTestExtension.id)

    def test_disable_extension_with_dependent(self) -> None:
        """Testing ExtensionManager.disable_extension with dependent extension
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension,
                             enable=False)
        self.setup_extension(DependentExtension1,
                             enable=True)
        self.setup_extension(DependentExtension2,
                             enable=False)

        with self.scanned_extensions([MyTestExtension,
                                      DependentExtension1,
                                      DependentExtension2]):
            extension_mgr.load()

        self.assertEqual(
            extension_mgr.get_installed_extensions(),
            [
                MyTestExtension,
                DependentExtension1,
                DependentExtension2,
            ])

        extension_mgr.disable_extension(MyTestExtension.id)

        self.assertIsNone(extension_mgr.get_enabled_extension(
            MyTestExtension.id))
        self.assertIsNone(extension_mgr.get_enabled_extension(
            DependentExtension1.id))

    @override_settings(EXTENSIONS_ALWAYS_ENABLED=[
        'djblets.extensions.tests.test_extension_manager.MyTestExtension',
    ])
    def test_disable_extension_with_always_enabled_dependent(self) -> None:
        """Testing ExtensionManager.disable_extension with always-enabled
        dependent extension
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension,
                             enable=False)
        self.setup_extension(DependentExtension1,
                             enable=True)
        self.setup_extension(DependentExtension2,
                             enable=False)

        with self.scanned_extensions([MyTestExtension,
                                      DependentExtension1,
                                      DependentExtension2]):
            extension_mgr.load()

        self.assertEqual(
            extension_mgr.get_installed_extensions(),
            [
                MyTestExtension,
                DependentExtension1,
                DependentExtension2,
            ])

        message = 'This extension cannot be disabled.'

        with self.assertRaisesMessage(DisablingExtensionError, message):
            extension_mgr.disable_extension(MyTestExtension.id)

    def test_get_can_disable_extension_with_registration(self) -> None:
        """Testing ExtensionManager.get_can_disable_extension with
        RegisteredExtension
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension, enable=True)

        with self.scanned_extensions([MyTestExtension]):
            extension_mgr.load()

        self.assertIsNotNone(extension_mgr.get_enabled_extension(
            MyTestExtension.id))
        self.assertTrue(extension_mgr.get_can_disable_extension(
            MyTestExtension.registration))

    def test_get_can_disable_extension_with_registration_kwarg(self) -> None:
        """Testing ExtensionManager.get_can_disable_extension with deprecated
        registered_extension keyword argument
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension, enable=True)

        with self.scanned_extensions([MyTestExtension]):
            extension_mgr.load()

        self.assertIsNotNone(extension_mgr.get_enabled_extension(
            MyTestExtension.id))

        message = (
            'The registered_extension keyword argument passed to '
            'get_can_disable_extension() is deprecated. Please pass as a '
            'positional argument. This will be required in Djblets 8.'
        )

        with self.assertWarns(RemovedInDjblets80Warning, message):
            self.assertTrue(extension_mgr.get_can_disable_extension(
                registered_extension=MyTestExtension.registration))

    def test_get_can_disable_extension_with_instance(self) -> None:
        """Testing ExtensionManager.get_can_disable_extension with
        extension instance
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension, enable=True)

        with self.scanned_extensions([MyTestExtension]):
            extension_mgr.load()

        extension = extension_mgr.get_enabled_extension(MyTestExtension.id)
        assert extension is not None

        self.assertTrue(extension_mgr.get_can_disable_extension(extension))

    def test_get_can_disable_extension_with_str(self) -> None:
        """Testing ExtensionManager.get_can_disable_extension with
        extension ID string
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension, enable=True)

        with self.scanned_extensions([MyTestExtension]):
            extension_mgr.load()

        extension = extension_mgr.get_enabled_extension(MyTestExtension.id)
        assert extension is not None

        self.assertTrue(extension_mgr.get_can_disable_extension(
            MyTestExtension.id))

    def test_get_can_disable_extension_with_enabled(self) -> None:
        """Testing ExtensionManager.get_can_disable_extension with enabled
        extension
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension, enable=True)

        with self.scanned_extensions([MyTestExtension]):
            extension_mgr.load()

        self.assertIsNotNone(extension_mgr.get_enabled_extension(
            MyTestExtension.id))
        self.assertTrue(extension_mgr.get_can_disable_extension(
            MyTestExtension.registration))

    def test_get_can_disable_extension_with_load_error(self) -> None:
        """Testing ExtensionManager.get_can_disable_extension with load
        error
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension, enable=False)

        with self.scanned_extensions([MyTestExtension]):
            extension_mgr.load()

        extension_mgr._load_errors[MyTestExtension.id] = 'oh no'

        self.assertIsNone(extension_mgr.get_enabled_extension(
            MyTestExtension.id))
        self.assertTrue(extension_mgr.get_can_disable_extension(
            MyTestExtension.registration))

    def test_get_can_disable_extension_with_disabled(self) -> None:
        """Testing ExtensionManager.get_can_disable_extension with disabled
        extension
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension, enable=False)

        with self.scanned_extensions([MyTestExtension]):
            extension_mgr.load()

        self.assertIsNone(extension_mgr.get_enabled_extension(
            MyTestExtension.id))
        self.assertFalse(extension_mgr.get_can_disable_extension(
            MyTestExtension.registration))

    def test_get_can_disable_extension_with_dependents(self) -> None:
        """Testing ExtensionManager.get_can_disable_extension with enabled
        dependents
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension,
                             enable=True)
        self.setup_extension(DependentExtension1,
                             enable=True)
        self.setup_extension(DependentExtension2,
                             enable=False)

        with self.scanned_extensions([MyTestExtension,
                                      DependentExtension1,
                                      DependentExtension2]):
            extension_mgr.load()

        self.assertIsNotNone(extension_mgr.get_enabled_extension(
            MyTestExtension.id))
        self.assertTrue(extension_mgr.get_can_disable_extension(
            MyTestExtension.registration))

    @override_settings(EXTENSIONS_ALWAYS_ENABLED=[
        'djblets.extensions.tests.test_extension_manager.DependentExtension1',
    ])
    def test_get_can_disable_extension_with_always_enabled_dependents(
        self,
    ) -> None:
        """Testing ExtensionManager.get_can_disable_extension with enabled
        dependents
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension,
                             enable=True)
        self.setup_extension(DependentExtension1,
                             enable=True)
        self.setup_extension(DependentExtension2,
                             enable=False)

        with self.scanned_extensions([MyTestExtension,
                                      DependentExtension1,
                                      DependentExtension2]):
            extension_mgr.load()

        self.assertIsNotNone(extension_mgr.get_enabled_extension(
            MyTestExtension.id))
        self.assertFalse(extension_mgr.get_can_disable_extension(
            MyTestExtension.registration))

    def test_get_can_disable_extension_with_unregistered(self) -> None:
        """Testing ExtensionManager.get_can_disable_extension with
        unregistered extension
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.assertFalse(extension_mgr.get_can_disable_extension(
            RegisteredExtension(
                class_name='foo.bar',
                enabled=True,
                installed=True,
            )))

    @override_settings(EXTENSIONS_ALWAYS_ENABLED=[
        'djblets.extensions.tests.test_extension_manager.MyTestExtension',
    ])
    def test_get_can_disable_extension_with_always_enabled(self) -> None:
        """Testing ExtensionManager.get_can_disable_extension with
        always-enabled extension
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        self.setup_extension(MyTestExtension, enable=True)

        with self.scanned_extensions([MyTestExtension]):
            extension_mgr.load()

        self.assertIsNotNone(extension_mgr.get_enabled_extension(
            MyTestExtension.id))
        self.assertFalse(extension_mgr.get_can_disable_extension(
            MyTestExtension.registration))

    def test_extension_list_sync(self):
        """Testing ExtensionManager extension list synchronization
        cross-process
        """
        key = 'extension-list-sync'

        manager1 = ExtensionManager(key, delay_init=False)
        manager2 = ExtensionManager(key, delay_init=False)

        with self.scanned_extensions([MyTestExtension],
                                     extension_mgr=manager1):
            manager1.load()

        with self.scanned_extensions([MyTestExtension],
                                     extension_mgr=manager2):
            manager2.load()

        self.assertEqual(len(manager1.get_installed_extensions()), 1)
        self.assertEqual(len(manager2.get_installed_extensions()), 1)
        self.assertEqual(len(manager1.get_enabled_extensions()), 0)
        self.assertEqual(len(manager2.get_enabled_extensions()), 0)

        manager1.enable_extension(MyTestExtension.id)
        self.assertEqual(len(manager1.get_enabled_extensions()), 1)
        self.assertEqual(len(manager2.get_enabled_extensions()), 0)

        self.assertFalse(manager1.is_expired())
        self.assertTrue(manager2.is_expired())

        with self.scanned_extensions([MyTestExtension],
                                     extension_mgr=manager2):
            manager2.load(full_reload=True)

        self.assertEqual(len(manager1.get_enabled_extensions()), 1)
        self.assertEqual(len(manager2.get_enabled_extensions()), 1)
        self.assertFalse(manager1.is_expired())
        self.assertFalse(manager2.is_expired())

    def test_extension_settings_sync(self):
        """Testing ExtensionManager extension settings synchronization
        cross-process
        """
        key = 'extension-settings-sync'
        setting_key = 'foo'
        setting_val = 'abc123'

        manager1 = ExtensionManager(key, delay_init=False)
        manager2 = ExtensionManager(key, delay_init=False)

        with self.scanned_extensions([MyTestExtension],
                                     extension_mgr=manager1):
            manager1.load()

        extension1 = manager1.enable_extension(MyTestExtension.id)

        with self.scanned_extensions([MyTestExtension],
                                     extension_mgr=manager2):
            manager2.load()

        self.assertFalse(manager1.is_expired())
        self.assertFalse(manager2.is_expired())

        extension2 = manager2.get_enabled_extension(MyTestExtension.id)
        self.assertNotEqual(extension2, None)

        self.assertNotIn(setting_key, extension1.settings)
        self.assertNotIn(setting_key, extension2.settings)
        extension1.settings[setting_key] = setting_val
        extension1.settings.save()

        self.assertNotIn(setting_key, extension2.settings)

        self.assertFalse(manager1.is_expired())
        self.assertTrue(manager2.is_expired())

        with self.scanned_extensions([MyTestExtension],
                                     extension_mgr=manager2):
            manager2.load(full_reload=True)

        extension2 = manager2.get_enabled_extension(MyTestExtension.id)

        self.assertFalse(manager1.is_expired())
        self.assertFalse(manager2.is_expired())
        self.assertIn(setting_key, extension1.settings)
        self.assertIn(setting_key, extension2.settings)
        self.assertEqual(extension1.settings[setting_key], setting_val)
        self.assertEqual(extension2.settings[setting_key], setting_val)

    def test_load_blocks_sync_gen(self):
        """Testing ExtensionManager.load blocks bumping sync generation
        number
        """
        key = 'check-expired-test'
        manager1 = ExtensionManager(key, delay_init=False)
        manager2 = ExtensionManager(key, delay_init=False)

        with self.scanned_extensions([MyTestExtension],
                                     extension_mgr=manager1):
            manager1.load()

        manager1.enable_extension(MyTestExtension.id)

        with self.scanned_extensions([MyTestExtension],
                                     extension_mgr=manager2):
            manager2.load()

        self.assertEqual(manager1._gen_sync.sync_gen,
                         manager2._gen_sync.sync_gen)

        # Trigger a save whenever the extension initializes.
        MyTestExtension.initialize = lambda ext: ext.settings.save()

        # Bump the generation number.
        extension = manager2.get_enabled_extension(MyTestExtension.id)
        extension.settings.save()
        self.assertNotEqual(manager1._gen_sync.sync_gen,
                            manager2._gen_sync.sync_gen)

        # Loading now should retain the new sync generation number, instead
        # of bumping it.
        with self.scanned_extensions([MyTestExtension],
                                     extension_mgr=manager1):
            manager1.load(full_reload=True)

        self.assertEqual(manager1._gen_sync.sync_gen,
                         manager2._gen_sync.sync_gen)

    def test_load_with_error(self) -> None:
        """Testing ExtensionManager.load with an error loading extensions
        allows later sync generation bumps
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        gen_sync = extension_mgr._gen_sync

        self.spy_on(
            extension_mgr._load_extensions,
            op=kgb.SpyOpRaise(Exception('oh no')),
        )
        self.spy_on(gen_sync.mark_updated)

        # Fail the load.
        with self.assertRaisesMessage(Exception, 'oh no'):
            extension_mgr.load()

        self.assertAttrsEqual(
            extension_mgr._batch_state,
            {
                'active': False,
                'needs_app_registry_sync': False,
                'needs_sync_gen_bump': False,
            },
        )

        # Bumping should work again.
        extension_mgr._bump_sync_gen()

        self.assertSpyCalledOnce(gen_sync.mark_updated)

    def test_load_with_sync_gen_bump_from_other_thread(self) -> None:
        """Testing ExtensionManager.load with another thread bumping the sync
        generation
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        gen_sync = extension_mgr._gen_sync

        @self.spy_for(extension_mgr._load_extensions)
        def _load_extensions(
            manager: ExtensionManager,
            *args,
            **kwargs,
        ) -> None:
            # Bump from another thread. This isn't part of the load, so it
            # should go through.
            thread = threading.Thread(target=manager._bump_sync_gen)
            thread.start()
            thread.join()

            # Bump from this thread. This is part of the load, so it should
            # be ignored.
            manager._bump_sync_gen()

        self.spy_on(gen_sync.mark_updated)

        extension_mgr.load()

        self.assertSpyCalledOnce(gen_sync.mark_updated)

    def test_enable_extension_with_sync_gen(self) -> None:
        """Testing ExtensionManager.enable_extension bumps the sync generation
        once
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        gen_sync = extension_mgr._gen_sync

        self.setup_extension(MyTestExtension,
                             enable=False)
        self.spy_on(gen_sync.mark_updated)

        # Enabling for the first time saves the extension's settings, which
        # bumps the sync generation.
        extension_mgr.enable_extension(MyTestExtension.id)

        self.assertSpyCalledOnce(gen_sync.mark_updated)
        self.assertAttrsEqual(
            extension_mgr._batch_state,
            {
                'active': False,
                'needs_app_registry_sync': False,
                'needs_sync_gen_bump': False,
            },
        )

    def test_enable_extension_with_sync_gen_and_requirements(self) -> None:
        """Testing ExtensionManager.enable_extension bumps the sync generation
        once when enabling disabled requirements
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        gen_sync = extension_mgr._gen_sync

        self.setup_extension(MyTestExtension,
                             enable=False)
        self.setup_extension(DependentExtension1,
                             enable=False)

        with self.scanned_extensions([MyTestExtension, DependentExtension1]):
            extension_mgr.load()

        self.assertIsNone(extension_mgr.get_enabled_extension(
            MyTestExtension.id))
        self.assertIsNone(extension_mgr.get_enabled_extension(
            DependentExtension1.id))

        self.spy_on(gen_sync.mark_updated)

        # Enabling this will also enable MyTestExtension. Both would normally
        # bump the sync generation when saving settings, but shouldn't in
        # a batch.
        extension_mgr.enable_extension(DependentExtension1.id)

        self.assertIsNotNone(extension_mgr.get_enabled_extension(
            MyTestExtension.id))
        self.assertIsNotNone(extension_mgr.get_enabled_extension(
            DependentExtension1.id))

        self.assertSpyCalledOnce(gen_sync.mark_updated)
        self.assertAttrsEqual(
            extension_mgr._batch_state,
            {
                'active': False,
                'needs_sync_gen_bump': False,
            },
        )

    def test_disable_extension_with_sync_gen(self) -> None:
        """Testing ExtensionManager.disable_extension bumps the sync
        generation once
        """
        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        gen_sync = extension_mgr._gen_sync

        extension = self.setup_extension(MyTestExtension)
        assert extension is not None

        self.spy_on(gen_sync.mark_updated)

        # Disabling saves the extension's settings, which bumps the sync
        # generation.
        extension_mgr.disable_extension(extension.id)

        self.assertSpyCalledOnce(gen_sync.mark_updated)
        self.assertAttrsEqual(
            extension_mgr._batch_state,
            {
                'active': False,
                'needs_app_registry_sync': False,
                'needs_sync_gen_bump': False,
            },
        )

    def test_disable_extension_with_other_extensions(self) -> None:
        """Testing ExtensionManager.disable_extension with other extensions
        enabled updates the app registry
        """
        class MyTestExtension1(Extension):
            apps = [
                'djblets.extensions.tests.apps.model_tests',
            ]

        class MyTestExtension2(Extension):
            apps = [
                'djblets.extensions.tests.apps.templatetag_tests',
            ]

        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        stored_app_configs = apps.stored_app_configs
        stack_size = len(stored_app_configs)

        # Enable both extensions. We should have one entry in the stack.
        extension1 = self.setup_extension(MyTestExtension1)
        extension2 = self.setup_extension(MyTestExtension2)

        assert extension1 is not None
        assert extension2 is not None

        self.assertTrue(apps.is_installed(
            'djblets.extensions.tests.apps.model_tests',
        ))
        self.assertTrue(apps.is_installed(
            'djblets.extensions.tests.apps.templatetag_tests',
        ))
        self.assertEqual(len(stored_app_configs), stack_size + 1)

        # Disable the first extension. Only the second extension's apps
        # should remain.
        extension_mgr.disable_extension(extension1.id)

        self.assertFalse(apps.is_installed(
            'djblets.extensions.tests.apps.model_tests',
        ))
        self.assertTrue(apps.is_installed(
            'djblets.extensions.tests.apps.templatetag_tests',
        ))
        self.assertEqual(len(stored_app_configs), stack_size + 1)

        # Disable the second extension. Our entry should be gone.
        extension_mgr.disable_extension(extension2.id)

        self.assertFalse(apps.is_installed(
            'djblets.extensions.tests.apps.templatetag_tests',
        ))
        self.assertEqual(len(stored_app_configs), stack_size)
        self.assertIsNone(manager_mod._app_registry_configs)
        self.assertEqual(extension_mgr._app_extension_ids, set())

    def test_disable_extension_with_multiple_managers(self) -> None:
        """Testing ExtensionManager.disable_extension with extensions enabled
        in multiple extension managers updates the app registry
        """
        class MyTestExtension1(Extension):
            apps = [
                'djblets.extensions.tests.apps.model_tests',
            ]

        class MyTestExtension2(Extension):
            apps = [
                'djblets.extensions.tests.apps.templatetag_tests',
            ]

        extension_mgr1 = self.extension_mgr
        extension_mgr2 = ExtensionManager('unit-tests-2')

        assert extension_mgr1 is not None
        assert extension_mgr2 is not None

        stored_app_configs = apps.stored_app_configs
        stack_size = len(stored_app_configs)

        # Enable an extension in each manager. They should share one entry
        # in the stack.
        extension1 = self.setup_extension(
            MyTestExtension1,
            extension_mgr=extension_mgr1,
        )
        extension2 = self.setup_extension(
            MyTestExtension2,
            extension_mgr=extension_mgr2,
        )

        assert extension1 is not None
        assert extension2 is not None

        self.assertTrue(apps.is_installed(
            'djblets.extensions.tests.apps.model_tests',
        ))
        self.assertTrue(apps.is_installed(
            'djblets.extensions.tests.apps.templatetag_tests',
        ))
        self.assertEqual(len(stored_app_configs), stack_size + 1)

        # Disable the first manager's extension. Only the second manager's
        # extension's apps should remain.
        extension_mgr1.disable_extension(extension1.id)

        self.assertFalse(apps.is_installed(
            'djblets.extensions.tests.apps.model_tests',
        ))
        self.assertTrue(apps.is_installed(
            'djblets.extensions.tests.apps.templatetag_tests',
        ))
        self.assertEqual(len(stored_app_configs), stack_size + 1)

        # Disable the second manager's extension. The shared entry should be
        # gone.
        extension_mgr2.disable_extension(extension2.id)

        self.assertFalse(apps.is_installed(
            'djblets.extensions.tests.apps.templatetag_tests',
        ))
        self.assertEqual(len(stored_app_configs), stack_size)
        self.assertIsNone(manager_mod._app_registry_configs)
        self.assertEqual(extension_mgr1._app_extension_ids, set())
        self.assertEqual(extension_mgr2._app_extension_ids, set())

    def test_enable_extension_with_unregistered_manager(self) -> None:
        """Testing ExtensionManager.enable_extension with an extension
        manager no longer in the list of extension managers updates the app
        registry
        """
        class MyTestExtension1(Extension):
            apps = [
                'djblets.extensions.tests.apps.model_tests',
            ]

        # Simulate a manager that's still in use after being unregistered.
        extension_mgr = ExtensionManager('test-unregister')
        self.addCleanup(lambda: extension_mgr.shutdown())

        popped_extension_mgr = manager_mod._extension_managers.pop(
            id(extension_mgr),
        )
        self.assertIs(popped_extension_mgr, extension_mgr)
        self.assertNotIn(extension_mgr, get_extension_managers())

        stored_app_configs = apps.stored_app_configs
        stack_size = len(stored_app_configs)

        # Enable the extension. Its apps should be in the registry.
        extension = self.setup_extension(
            MyTestExtension1,
            extension_mgr=extension_mgr,
        )
        assert extension is not None

        self.assertTrue(apps.is_installed(
            'djblets.extensions.tests.apps.model_tests',
        ))
        self.assertEqual(len(stored_app_configs), stack_size + 1)
        self.assertIs(manager_mod._app_registry_configs, apps.app_configs)
        self.assertIn(extension_mgr, manager_mod._app_registry_managers)

        # Disable the extension. Our entry should be gone.
        extension_mgr.disable_extension(extension.id)

        self.assertFalse(apps.is_installed(
            'djblets.extensions.tests.apps.model_tests',
        ))
        self.assertEqual(len(stored_app_configs), stack_size)
        self.assertIsNone(manager_mod._app_registry_configs)
        self.assertNotIn(extension_mgr, manager_mod._app_registry_managers)

    def test_enable_extension_with_app_error(self) -> None:
        """Testing ExtensionManager.enable_extension with an error installing
        the extension's apps restores the app registry
        """
        class MyTestExtension1(Extension):
            apps = [
                'djblets.extensions.tests.apps.model_tests',
            ]

        class MyTestExtensionBadApp(Extension):
            apps = [
                'djblets.extensions.tests.apps.does_not_exist',
            ]

        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        stored_app_configs = apps.stored_app_configs
        stack_size = len(stored_app_configs)

        extension1 = self.setup_extension(MyTestExtension1)
        assert extension1 is not None

        self.setup_extension(
            MyTestExtensionBadApp,
            enable=False,
        )

        # Enabling the extension with a bad app should fail.
        with self.assertRaises(EnablingExtensionError):
            extension_mgr.enable_extension(MyTestExtensionBadApp.id)

        # The registry should be usable, with only the first extension's
        # apps installed.
        self.assertTrue(apps.ready)
        self.assertTrue(apps.is_installed(
            'djblets.extensions.tests.apps.model_tests',
        ))
        self.assertNotIn('djblets.extensions.tests.apps.does_not_exist',
                         settings.INSTALLED_APPS)
        self.assertEqual(len(stored_app_configs), stack_size + 1)
        self.assertIs(manager_mod._app_registry_configs, apps.app_configs)
        self.assertEqual(extension_mgr._app_extension_ids,
                         {extension1.id})

    def test_shutdown_with_multiple_extensions(self) -> None:
        """Testing ExtensionManager.shutdown with multiple extensions updates
        the app registry once
        """
        class MyTestExtension1(Extension):
            apps = [
                'djblets.extensions.tests.apps.model_tests',
            ]

        class MyTestExtension2(Extension):
            apps = [
                'djblets.extensions.tests.apps.templatetag_tests',
            ]

        extension_mgr = self.extension_mgr
        assert extension_mgr is not None

        stored_app_configs = apps.stored_app_configs
        stack_size = len(stored_app_configs)

        self.setup_extension(MyTestExtension1)
        self.setup_extension(MyTestExtension2)

        self.spy_on(apps.set_installed_apps)
        self.spy_on(apps.unset_installed_apps)

        # Shut down the extension manager. This should remove both extensions'
        # list of apps.
        extension_mgr.shutdown()

        self.assertSpyNotCalled(apps.set_installed_apps)
        self.assertSpyCalledOnce(apps.unset_installed_apps)

        self.assertFalse(apps.is_installed(
            'djblets.extensions.tests.apps.model_tests',
        ))
        self.assertFalse(apps.is_installed(
            'djblets.extensions.tests.apps.templatetag_tests',
        ))
        self.assertEqual(len(stored_app_configs), stack_size)
        self.assertIsNone(manager_mod._app_registry_configs)
        self.assertEqual(extension_mgr._app_extension_ids, set())

    def _rebuild_media_dirs(self, extension):
        """Rebuild the static media directories for an extension.

        This will erase the existing directories, if they exist, and then
        create a new directory for the tests.

        Args:
            extension (djblets.extensions.extension.Extension):
                The extension being tested.
        """
        path = extension.info.installed_static_path

        self.assertTrue(os.path.isabs(path))

        if os.path.exists(path):
            shutil.rmtree(path)

        os.makedirs(extension.info.installed_static_path, 0o755)

    def _run_thread_test(self, main_func):
        def _thread_main(main_connection, main_func, sleep_time):
            # Insert the connection from the main thread, so that we can
            # perform lookups. We never write.
            from django.db import connections

            connections['default'] = main_connection

            time.sleep(sleep_time)
            main_func()

        # Store the main connection. We're going to let the threads share it.
        # This trick courtesy of the Django unit tests
        # (django/tests/backends/tests.py).
        from django.db import connections

        main_connection = connections['default']

        try:
            main_connection.inc_thread_sharing()

            self.exceptions = []

            t1 = threading.Thread(target=_thread_main,
                                  args=[main_connection, main_func, 0.2])
            t2 = threading.Thread(target=_thread_main,
                                  args=[main_connection, main_func, 0.1])
            t1.start()
            t2.start()
            t1.join()
            t2.join()
        finally:
            main_connection.dec_thread_sharing()

    def _sleep_and_call(self, manager, orig_func, *args, **kwargs):
        # This works well enough to throw a monkey wrench into things.
        # One thread will be slightly ahead of the other.
        time.sleep(0.2)

        try:
            orig_func(*args, **kwargs)
        except Exception as e:
            logger.error('%s\n', e, exc_info=True)
            self.exceptions.append(e)

    def _spy_sleep_and_call(self, func):
        def _call(manager, *args, **kwargs):
            self._sleep_and_call(manager, orig_func, *args, **kwargs)

        orig_func = func

        self.spy_on(func, call_fake=_call)
