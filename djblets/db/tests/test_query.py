"""Unit tests for djblets.db.query."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import kgb
from django_assert_queries import assert_queries
from django.contrib.auth.models import Group, User
from django.contrib.sites.models import Site
from django.db import connections
from django.db.models import (
    Count,
    ForeignKey,
    ManyToManyField,
    ManyToManyRel,
    ManyToOneRel,
    OneToOneField,
    OneToOneRel,
    Q,
    QuerySet,
)

from djblets.privacy.models import StoredConsentData
from djblets.db.query import (
    get_estimated_count,
    get_object_cached_field,
    prefix_q,
)
from djblets.siteconfig.models import SiteConfiguration
from djblets.testing.testcases import TestCase

if TYPE_CHECKING:
    from django_assert_queries import ExpectedQueries
    from django.db.backends.base.base import BaseDatabaseWrapper


class GetEstimatedCountTests(kgb.SpyAgency, TestCase):
    """Unit tests for get_estimated_count.

    Version Added:
        7.0
    """

    def test_with_sqlite(self) -> None:
        """Testing get_estimated_count with SQLite"""
        Group.objects.bulk_create(
            Group(name='Group %02d' % i)
            for i in range(10)
        )

        queryset = Group.objects.all()
        self._patch_db_vendor(connections[queryset.db], 'sqlite')

        equeries: ExpectedQueries = [
            {
                'annotations': {
                    '__count': Count('*'),
                },
                'model': Group,
            },
        ]

        with self.assertNoLogs(), \
             assert_queries(equeries):
            self.assertEqual(get_estimated_count(queryset), 10)

    def test_with_unsupported_database(self) -> None:
        """Testing get_estimated_count with unsupported database backend
        falls back to an exact count
        """
        Group.objects.bulk_create(
            Group(name='Group %02d' % i)
            for i in range(10)
        )

        queryset = Group.objects.all()
        self._patch_db_vendor(connections[queryset.db], 'xxx')

        equeries: ExpectedQueries = [
            {
                'annotations': {
                    '__count': Count('*'),
                },
                'model': Group,
            },
        ]

        with self.assertNoLogs(), \
             assert_queries(equeries):
            self.assertEqual(get_estimated_count(queryset), 10)

    def test_with_postgresql(self) -> None:
        """Testing get_estimated_count with PostgreSQL"""
        explain_result = json.dumps([
            {
                'Plan': {
                    'Node Type': 'Seq Scan',
                    'Plan Rows': 16532,
                },
            },
        ])

        queryset = Group.objects.all()
        connection = connections[queryset.db]

        self._patch_db_vendor(connection, 'postgresql')
        self._patch_db_cursor_result(connection, explain_result)

        with self.assertNoLogs():
            self.assertEqual(get_estimated_count(queryset), 16532)

        self.assertSpyNotCalled(QuerySet.count)

    def test_with_mysql(self) -> None:
        """Testing get_estimated_count with MySQL"""
        queryset = Group.objects.all()
        connection = connections[queryset.db]

        explain_result = json.dumps({
            'query_block': {
                'table': {
                    'rows_produced_per_join': 5047,
                    'rows_examined_per_scan': 50470,
                },
            },
        })

        self._patch_db_vendor(connection, 'mysql',
                              mysql_is_mariadb=False)
        self._patch_db_cursor_result(connection, explain_result)

        with self.assertNoLogs():
            self.assertEqual(get_estimated_count(queryset), 5047)

        self.assertSpyNotCalled(QuerySet.count)

    def test_with_mysql_without_rows_produced_per_join(self) -> None:
        """Testing get_estimated_count with MySQL and no
        rows_produced_per_join
        """
        queryset = Group.objects.all()
        connection = connections[queryset.db]

        explain_result = json.dumps({
            'query_block': {
                'table': {
                    'rows_examined_per_scan': 50470,
                },
            },
        })

        self._patch_db_vendor(connection, 'mysql',
                              mysql_is_mariadb=False)
        self._patch_db_cursor_result(connection, explain_result)

        with self.assertNoLogs():
            self.assertEqual(get_estimated_count(queryset), 50470)

        self.assertSpyNotCalled(QuerySet.count)

    def test_with_mysql_with_nested_loop(self) -> None:
        """Testing get_estimated_count with MySQL and nested_loop in the
        result
        """
        queryset = Group.objects.all()
        connection = connections[queryset.db]

        explain_result = json.dumps({
            'query_block': {
                'nested_loop': [
                    {
                        'table': {
                            'rows_produced_per_join': 11,
                        },
                    },
                    {
                        'table': {
                            'rows_produced_per_join': 564,
                        },
                    },
                ],
            },
        })

        self._patch_db_vendor(connection, 'mysql',
                              mysql_is_mariadb=False)
        self._patch_db_cursor_result(connection, explain_result)

        with self.assertNoLogs():
            self.assertEqual(get_estimated_count(queryset), 564)

        self.assertSpyNotCalled(QuerySet.count)

    def test_with_mysql_with_ordering_operation(self) -> None:
        """Testing get_estimated_count with MySQL and ordering_operation in
        the result
        """
        queryset = Group.objects.all()
        connection = connections[queryset.db]

        explain_result = json.dumps({
            'query_block': {
                'ordering_operation': {
                    'table': {
                        'rows_produced_per_join': 42,
                    },
                },
            },
        })

        self._patch_db_vendor(connection, 'mysql',
                              mysql_is_mariadb=False)
        self._patch_db_cursor_result(connection, explain_result)

        with self.assertNoLogs():
            self.assertEqual(get_estimated_count(queryset), 42)

        self.assertSpyNotCalled(QuerySet.count)

    def test_with_mysql_with_grouping_operation(self) -> None:
        """Testing get_estimated_count with MySQL and grouping_operation in
        the result
        """
        queryset = Group.objects.all()
        connection = connections[queryset.db]

        explain_result = json.dumps({
            'query_block': {
                'grouping_operation': {
                    'using_filesort': False,
                    'table': {
                        'rows_examined_per_scan': 1000,
                        'rows_produced_per_join': 250,
                    },
                },
            },
        })

        self._patch_db_vendor(connection, 'mysql',
                              mysql_is_mariadb=False)
        self._patch_db_cursor_result(connection, explain_result)

        with self.assertNoLogs():
            self.assertEqual(get_estimated_count(queryset), 250)

        self.assertSpyNotCalled(QuerySet.count)

    def test_with_mysql_with_grouping_operation_nested_loop(self) -> None:
        """Testing get_estimated_count with MySQL and nested_loop inside
        grouping_operation in the result
        """
        queryset = Group.objects.all()
        connection = connections[queryset.db]

        explain_result = json.dumps({
            'query_block': {
                'grouping_operation': {
                    'using_temporary_table': True,
                    'using_filesort': True,
                    'nested_loop': [
                        {
                            'table': {
                                'rows_examined_per_scan': 100,
                                'rows_produced_per_join': 100,
                            },
                        },
                        {
                            'table': {
                                'rows_examined_per_scan': 3,
                                'rows_produced_per_join': 300,
                            },
                        },
                    ],
                },
            },
        })

        self._patch_db_vendor(connection, 'mysql',
                              mysql_is_mariadb=False)
        self._patch_db_cursor_result(connection, explain_result)

        with self.assertNoLogs():
            self.assertEqual(get_estimated_count(queryset), 300)

        self.assertSpyNotCalled(QuerySet.count)

    def test_with_mariadb(self) -> None:
        """Testing get_estimated_count with MariaDB"""
        queryset = Group.objects.all()
        connection = connections[queryset.db]

        explain_result = json.dumps({
            'query_block': {
                'select_id': 1,
                'table': {
                    'table_name': 'auth_group',
                    'access_type': 'ALL',
                    'rows': 50470,
                    'filtered': 10,
                },
            },
        })

        self._patch_db_vendor(connection, 'mysql',
                              mysql_is_mariadb=True)
        self._patch_db_cursor_result(connection, explain_result)

        with self.assertNoLogs():
            self.assertEqual(get_estimated_count(queryset), 5047)

        self.assertSpyNotCalled(QuerySet.count)

    def test_with_mariadb_without_filtered(self) -> None:
        """Testing get_estimated_count with MariaDB and no filtered value"""
        queryset = Group.objects.all()
        connection = connections[queryset.db]

        explain_result = json.dumps({
            'query_block': {
                'select_id': 1,
                'table': {
                    'table_name': 'auth_group',
                    'access_type': 'ALL',
                    'rows': 50470,
                },
            },
        })

        self._patch_db_vendor(connection, 'mysql',
                              mysql_is_mariadb=True)
        self._patch_db_cursor_result(connection, explain_result)

        with self.assertNoLogs():
            self.assertEqual(get_estimated_count(queryset), 50470)

        self.assertSpyNotCalled(QuerySet.count)

    def test_with_mariadb_with_nested_loop(self) -> None:
        """Testing get_estimated_count with MariaDB and nested_loop in the
        result
        """
        queryset = Group.objects.all()
        connection = connections[queryset.db]

        explain_result = json.dumps({
            'query_block': {
                'select_id': 1,
                'nested_loop': [
                    {
                        'table': {
                            'table_name': 't1',
                            'access_type': 'ALL',
                            'rows': 1000,
                            'filtered': 50,
                        },
                    },
                    {
                        'table': {
                            'table_name': 't2',
                            'access_type': 'ref',
                            'rows': 3,
                            'filtered': 100,
                        },
                    },
                ],
            },
        })

        self._patch_db_vendor(connection, 'mysql',
                              mysql_is_mariadb=True)
        self._patch_db_cursor_result(connection, explain_result)

        with self.assertNoLogs():
            self.assertEqual(get_estimated_count(queryset), 1500)

        self.assertSpyNotCalled(QuerySet.count)

    def test_with_mariadb_with_filesort(self) -> None:
        """Testing get_estimated_count with MariaDB and filesort in the
        result
        """
        queryset = Group.objects.all()
        connection = connections[queryset.db]

        explain_result = json.dumps({
            'query_block': {
                'select_id': 1,
                'filesort': {
                    'sort_key': 'auth_group.name',
                    'temporary_table': {
                        'table': {
                            'table_name': 'auth_group',
                            'access_type': 'ALL',
                            'rows': 42,
                            'filtered': 100,
                        },
                    },
                },
            },
        })

        self._patch_db_vendor(connection, 'mysql',
                              mysql_is_mariadb=True)
        self._patch_db_cursor_result(connection, explain_result)

        with self.assertNoLogs():
            self.assertEqual(get_estimated_count(queryset), 42)

        self.assertSpyNotCalled(QuerySet.count)

    def test_with_empty_queryset(self) -> None:
        """Testing get_estimated_count with a queryset that can't match
        any rows
        """
        Group.objects.bulk_create(
            Group(name='Group %02d' % i)
            for i in range(3)
        )

        connection = connections['default']
        self._patch_db_vendor(connection, 'postgresql')

        with self.assertNoLogs(), \
             self.assertNumQueries(0):
            self.assertEqual(get_estimated_count(Group.objects.none()), 0)
            self.assertEqual(
                get_estimated_count(Group.objects.filter(pk__in=[])),
                0)

    def test_with_malformed_explain_result(self) -> None:
        """Testing get_estimated_count falls back to an exact count when
        the EXPLAIN result can't be parsed
        """
        Group.objects.bulk_create(
            Group(name='Group %02d' % i)
            for i in range(7)
        )

        queryset = Group.objects.all()
        connection = connections[queryset.db]

        self._patch_db_vendor(connection, 'postgresql')

        @self.spy_for(connection.cursor)
        def _cursor(_self, *args, **kwargs):
            cursor = (
                self.get_spy(connection.cursor)
                .call_original(*args, **kwargs)
            )

            @self.spy_for(cursor.execute)
            def _execute(_self, sql, params=None):
                if sql.strip().upper().startswith('EXPLAIN'):
                    raise RuntimeError('kaboom')

                return self.get_spy(cursor.execute).call_original(sql, params)

            return cursor

        with self.assertLogs() as logs:
            self.assertEqual(get_estimated_count(queryset), 7)

        self.assertEqual(len(logs.output), 1)
        self.assertTrue(logs.output[0].startswith(
            'ERROR:djblets.db.query:Unable to determine an estimated row '
            'count for query SELECT'
        ))

    def _patch_db_vendor(
        self,
        connection: BaseDatabaseWrapper,
        vendor: str,
        *,
        mysql_is_mariadb: (bool | None) = None,
    ) -> None:
        """Patch the database vendor name for the connection.

        This will be restored once the test completes.

        Args:
            connection (django.db.backends.base.base.BaseDatabaseWrapper):
                The connection to patch.

            vendor (str):
                The vendor name to set.

            mysql_is_mariadb (bool, optional):
                Whether a MySQL connection should report itself as MariaDB.
        """
        connection.vendor = vendor
        self.addCleanup(lambda: delattr(connection, 'vendor'))

        if mysql_is_mariadb is not None:
            setattr(connection, 'mysql_is_mariadb', mysql_is_mariadb)
            self.addCleanup(lambda: delattr(connection, 'mysql_is_mariadb'))

    def _patch_db_cursor_result(
        self,
        connection: BaseDatabaseWrapper,
        result: str,
    ) -> None:
        """Patch the result from the cursor result fetch.

        This will also spy on :py:meth:`QuerySet.count()
        <django.db.models.query.QuerySet.count>`, so tests can check that
        we didn't fall back to an exact count.

        Args:
            connection (django.db.backends.base.base.BaseDatabaseWrapper):
                The connection owning the cursors.

            result (str):
                The result to return.
        """
        @self.spy_for(connection.cursor)
        def _cursor(_self, *args, **kwargs):
            cursor = (
                self.get_spy(connection.cursor)
                .call_original(*args, **kwargs)
            )

            # Due to how CursorWrapper works, we can't actually spy on
            # fetchone(). It forwards via a __getattr__(). We need to instead
            # assign an instance directly.
            #
            # This isn't an issue for execute(), since that's an actual
            # function on CursorWrapper.
            cursor.fetchone = lambda: (result,)

            self.spy_on(cursor.execute, call_original=False)

            return cursor

        self.spy_on(QuerySet.count,
                    owner=QuerySet)


class GetObjectCachedFieldTests(TestCase):
    """Unit tests for get_object_cached_field().

    Version Added:
        6.0
    """

    def test_with_select_related(self) -> None:
        """Testing get_object_cached_field with select_related() value found"""
        user1 = User.objects.create(username='test-user')
        consent_data = StoredConsentData.objects.create(user=user1)

        user2 = (
            User.objects
            .filter(username='test-user')
            .select_related('storedconsentdata')
        ).first()

        assert user2 is not None

        with self.assertNumQueries(0):
            self.assertEqual(
                get_object_cached_field(user2, 'storedconsentdata'),
                consent_data)

    def test_with_select_related_and_none(self) -> None:
        """Testing get_object_cached_field with select_related() value as None
        """
        User.objects.create(username='test-user')

        user = (
            User.objects
            .filter(username='test-user')
            .select_related('storedconsentdata')
        ).first()

        assert user is not None

        with self.assertNumQueries(0):
            self.assertIsNone(get_object_cached_field(user,
                                                      'storedconsentdata'))

    def test_with_prefetch_related_fkey(self) -> None:
        """Testing get_object_cached_field with prefetch_related() on
        direct ForeignKey relation with value found
        """
        self.assertIsInstance(
            SiteConfiguration._meta.get_field('site').remote_field,
            ManyToOneRel)

        site = Site.objects.get_current()
        SiteConfiguration.objects.create(site=site)

        siteconfigs = list(
            SiteConfiguration.objects
            .prefetch_related('site')
        )

        self.assertEqual(len(siteconfigs), 1)
        siteconfig = siteconfigs[0]

        with self.assertNumQueries(0):
            self.assertEqual(
                get_object_cached_field(siteconfig, 'site'),
                site)

    def test_with_prefetch_related_fkey_reverse(self) -> None:
        """Testing get_object_cached_field with prefetch_related() on
        reverse ForeignKey relation with value found
        """
        self.assertIsInstance(Site._meta.get_field('config').remote_field,
                              ForeignKey)

        siteconfig = SiteConfiguration.objects.create(
            site=Site.objects.get_current())

        sites = list(
            Site.objects
            .prefetch_related('config')
        )

        self.assertEqual(len(sites), 1)
        site = sites[0]

        with self.assertNumQueries(0):
            self.assertEqual(
                get_object_cached_field(site, 'config'),
                [siteconfig])

    def test_with_prefetch_related_m2m(self) -> None:
        """Testing get_object_cached_field with prefetch_related() on
        direct ManyToManyField relation with value found
        """
        self.assertIsInstance(User._meta.get_field('groups').remote_field,
                              ManyToManyRel)

        group = Group.objects.create(name='group1')

        user1 = User.objects.create(username='test-user')
        user1.groups.add(group)

        users = list(
            User.objects
            .filter(username='test-user')
            .prefetch_related('groups')
        )

        self.assertEqual(len(users), 1)
        user2 = users[0]

        with self.assertNumQueries(0):
            self.assertEqual(get_object_cached_field(user2, 'groups'),
                             [group])

    def test_with_prefetch_related_m2m_reverse(self) -> None:
        """Testing get_object_cached_field with prefetch_related() on
        reverse ManyToManyField relation with value found
        """
        self.assertIsInstance(Group._meta.get_field('user').remote_field,
                              ManyToManyField)

        group = Group.objects.create(name='group1')

        user1 = User.objects.create(username='test-user')
        user1.groups.add(group)

        groups = list(
            Group.objects
            .prefetch_related('user_set')
        )

        self.assertEqual(len(groups), 1)
        group2 = groups[0]

        with self.assertNumQueries(0):
            self.assertEqual(get_object_cached_field(group2, 'user'),
                             [user1])

    def test_with_prefetch_related_oto(self) -> None:
        """Testing get_object_cached_field with prefetch_related() on
        direct OneToOneField relation with value found
        """
        self.assertIsInstance(
            StoredConsentData._meta.get_field('user').remote_field,
            OneToOneRel)

        user1 = User.objects.create(username='test-user')
        StoredConsentData.objects.create(user=user1)

        consent_datas = list(
            StoredConsentData.objects
            .prefetch_related('user')
        )

        self.assertEqual(len(consent_datas), 1)
        consent_data2 = consent_datas[0]

        with self.assertNumQueries(0):
            self.assertEqual(
                get_object_cached_field(consent_data2, 'user'),
                user1)

    def test_with_prefetch_related_oto_reverse(self) -> None:
        """Testing get_object_cached_field with prefetch_related() on
        reverse OneToOneField relation with value found
        """
        self.assertIsInstance(
            User._meta.get_field('storedconsentdata').remote_field,
            OneToOneField)

        user1 = User.objects.create(username='test-user')
        consent_data = StoredConsentData.objects.create(user=user1)

        users = list(
            User.objects
            .filter(username='test-user')
            .prefetch_related('storedconsentdata')
        )

        self.assertEqual(len(users), 1)
        user2 = users[0]

        with self.assertNumQueries(0):
            self.assertEqual(
                get_object_cached_field(user2, 'storedconsentdata'),
                consent_data)


class PrefixTests(TestCase):
    """Tests for djblets.db.query.prefix_q."""

    def test_simple(self):
        """Testing prefix_q prefixes simple expressions"""
        self.assertEqual(
            str(prefix_q('fk', Q(hello='goodbye'))),
            str(Q(fk__hello='goodbye')))

    def test_nested(self):
        """Testing prefix_q prefixes nested expressions"""
        self.assertEqual(
            str(prefix_q('fk',
                         Q(foo='foo') |
                         (Q(bar='bar') &
                          Q(baz='baz')))),
            str(Q(fk__foo='foo') |
                (Q(fk__bar='bar') &
                 Q(fk__baz='baz'))))

    def test_bytestring_result(self):
        """Testing that prefix_q generates byte strings for key names"""
        q = prefix_q('fk', Q(foo='bar'))
        self.assertEqual(len(q.children), 1)
        self.assertIs(type(q.children[0]), tuple)
        self.assertIsInstance(q.children[0][0], str)
