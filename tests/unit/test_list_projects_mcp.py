"""List Projects API contract. The membership query is tested in test_7436."""

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


API_DIR = Path(__file__).resolve().parents[2] / "api" / "v2"


def _load_definitions(filename, names, namespace):
    """Load handlers and their decorators without importing the Pylon runtime."""
    path = API_DIR / filename
    tree = ast.parse(path.read_text(), filename=str(path))
    tree.body = [node for node in tree.body if getattr(node, "name", None) in names]
    exec(compile(tree, str(path), "exec"), namespace)  # pylint: disable=W0122
    return namespace


@pytest.fixture
def project_api():
    def register_openapi(**metadata):
        def decorate(handler):
            handler.openapi = metadata
            return handler
        return decorate

    def check_api(_permissions):
        # The caller has no project-scoped view permission for these requests.
        return lambda _handler: lambda *_args, **_kwargs: ({"error": "access_denied"}, 403)

    request = SimpleNamespace(args={})
    auth = SimpleNamespace(
        current_user=lambda: {"id": 7},
        decorators=SimpleNamespace(check_api=check_api),
    )
    api_tools = SimpleNamespace(
        APIModeHandler=object, APIBase=object, endpoint_metrics=lambda handler: handler,
    )
    namespace = _load_definitions(
        "project.py", {"ProjectAPI", "API", "do_project_list"},
        dict(request=request, auth=auth, api_tools=api_tools, AdminAPI=type("AdminAPI", (), {}),
             register_openapi=register_openapi),
    )
    return SimpleNamespace(routes=namespace["API"], handler=namespace["ProjectAPI"], request=request)


def test_mcp_listing_uses_default_mode_route_with_optional_query_arguments(project_api):
    metadata = project_api.handler.get.openapi
    assert metadata["mcp_tool"] is True
    assert metadata["available_to_users"] is True
    assert metadata["path_suffix_override"] == "<string:mode>"
    assert metadata["path_suffix_override"] in project_api.routes.url_params
    # The registry derives the mode default from the class in this mapping.
    assert project_api.routes.mode_handlers["default"] is project_api.handler
    assert {(param["name"], param["in"], param["schema"]["type"])
            for param in metadata["parameters"]} == {
        ("offset", "query", "integer"),
        ("limit", "query", "integer"),
        ("search", "query", "string"),
    }
    assert all(not param.get("required", False) for param in metadata["parameters"])


@pytest.mark.parametrize("path_args", [{}, {"project_id": 99}], ids=["no-project", "foreign-project"])
def test_listing_uses_caller_memberships_without_project_permission(project_api, path_args):
    projects = [{"id": 12, "name": "My project"}]
    memberships = Mock(return_value=projects)
    handler = project_api.handler()
    handler.module = SimpleNamespace(list_user_projects=memberships)
    project_api.request.args = {"offset": "1", "limit": "2", "search": "My"}

    assert handler.get(**path_args) == (projects, 200)
    memberships.assert_called_once_with(7, offset_="1", limit_="2", search_="My")


def test_quota_get_registers_default_view_permission_for_project_members():
    def check_api(permissions):
        def decorate(handler):
            handler.permissions = permissions
            return handler
        return decorate

    namespace = _load_definitions(
        "quota.py", {"API"}, dict(Resource=object, auth=SimpleNamespace(
            decorators=SimpleNamespace(check_api=check_api),
        )),
    )
    permissions = namespace["API"].get.permissions
    assert permissions["permissions"] == ["projects.projects.project.view"]
    assert permissions["recommended_roles"]["default"] == {
        "admin": True, "editor": True, "viewer": True,
    }
