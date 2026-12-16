from types import SimpleNamespace
from unittest.mock import patch

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase

from order.cluster_views import (
    MSSQLClusterIdentifierValidationView,
    MSSQLClusterOrderView,
    can_access_mssql_clusters,
)
from order.views import Services


class ClusterAccessTests(SimpleTestCase):
    def setUp(self):
        self.user = SimpleNamespace(is_authenticated=True, username='adarobin')
        self.factory = RequestFactory()

    @patch('order.cluster_views.MCommunity')
    def test_members_of_either_group_are_allowed(self, community_class):
        community = community_class.return_value
        for allowed_group in ('its mssqldba', 'MiServer Staff'):
            with self.subTest(group=allowed_group):
                def get_group(name):
                    community.members = {'adarobin'} if name == allowed_group else set()

                community.get_group.side_effect = get_group
                self.assertTrue(can_access_mssql_clusters(self.user))

    @patch('order.cluster_views.MCommunity')
    def test_nonmembers_and_directory_failures_are_denied(self, community_class):
        community_class.return_value.get_group.return_value = None
        self.assertFalse(can_access_mssql_clusters(self.user))
        community_class.side_effect = RuntimeError('Directory unavailable')
        self.assertFalse(can_access_mssql_clusters(self.user))

    @patch('order.cluster_views.MCommunity')
    def test_anonymous_user_is_denied_without_directory_lookup(self, community_class):
        self.user.is_authenticated = False
        self.assertFalse(can_access_mssql_clusters(self.user))
        community_class.assert_not_called()

    @patch('order.cluster_views.MCommunity')
    def test_order_get_and_post_authorization(self, community_class):
        community = community_class.return_value
        for allowed_group in ('its mssqldba', 'MiServer Staff', None):
            for method in ('get', 'post'):
                with self.subTest(group=allowed_group, method=method):
                    def get_group(name):
                        community.members = {'adarobin'} if name == allowed_group else set()

                    community.get_group.side_effect = get_group
                    request = getattr(self.factory, method)('/')
                    request.user = self.user
                    with patch.object(MSSQLClusterOrderView, method, return_value=HttpResponse()) as handler:
                        response = MSSQLClusterOrderView.as_view()(request)
                    self.assertEqual(response.status_code, 200 if allowed_group else 403)
                    self.assertEqual(handler.called, allowed_group is not None)

    @patch('order.cluster_views.render', return_value=HttpResponse())
    @patch('order.cluster_views.format_cluster_patch_window', return_value='')
    @patch('order.cluster_views.get_available_backup_times', return_value=[])
    @patch('order.cluster_views.MCommunity')
    def test_identifier_validation_uses_same_access(self, community_class, backup_times, patch_window, render):
        community = community_class.return_value
        for allowed_group in ('its mssqldba', 'MiServer Staff', None):
            with self.subTest(group=allowed_group):
                def get_group(name):
                    community.members = {'adarobin'} if name == allowed_group else set()

                community.get_group.side_effect = get_group
                request = self.factory.get('/', {'cluster_identifier': 'td01'})
                request.user = self.user
                response = MSSQLClusterIdentifierValidationView.as_view()(request)
                self.assertEqual(response.status_code, 200 if allowed_group else 403)

    @patch('order.views.loader.get_template')
    @patch('order.views.Page.objects.get')
    @patch('order.views.MenuItem.objects.get_menu_tree')
    @patch('order.cluster_views.MCommunity')
    def test_service_menu_shows_cluster_only_to_authorized_groups(
        self, community_class, get_menu_tree, get_page, get_template
    ):
        community = community_class.return_value
        get_template.return_value.render.return_value = ''
        for allowed_group in ('its mssqldba', 'MiServer Staff', None):
            with self.subTest(group=allowed_group):
                def get_group(name):
                    community.members = {'adarobin'} if name == allowed_group else set()

                community.get_group.side_effect = get_group
                menu = SimpleNamespace(nodes=[])
                get_menu_tree.return_value = menu
                request = self.factory.get('/')
                request.user = self.user
                self.assertEqual(Services().get(request, 2).status_code, 200)
                self.assertEqual(bool(menu.nodes), allowed_group is not None)
                if allowed_group:
                    self.assertEqual(menu.nodes[0].code, 'mssql-cluster')