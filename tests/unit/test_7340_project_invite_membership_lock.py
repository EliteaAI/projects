"""#7340: concurrent manual invitations recheck membership while holding the project row lock."""
import ast
import contextlib
import pathlib
import types

import pytest


PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]
POC = PLUGIN_ROOT / "rpc" / "poc.py"
AUDIT_CTX = {"actor_type": "user", "actor_id": 42}


def _function():
    tree = ast.parse(POC.read_text())
    rpc_class = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "RPC")
    function = next(
        node for node in rpc_class.body
        if isinstance(node, ast.FunctionDef) and node.name == "add_user_to_project_or_create"
    )
    function.decorator_list = []
    return function


@pytest.fixture
def invite_rpc():
    call_order = []
    project_members = set()

    class Query:
        def filter(self, *_args):
            return self

        def with_for_update(self):
            call_order.append("lock")
            return self

        def first(self):
            return (10,)

    class Session:
        def query(self, *_args):
            return Query()

    @contextlib.contextmanager
    def with_project_schema_session(_project_id):
        yield Session()
        call_order.append("unlock")

    users = [{"id": 7, "email": "Alice@example.com"}]

    def list_users():
        call_order.append("lookup")
        return users

    def add_user(_email, *, audit_ctx):  # pylint: disable=W0613
        assert not users, "Existing identity should not be recreated"
        return 8

    auth = types.SimpleNamespace(
        list_users=list_users,
        add_user=add_user,
        add_user_provider=lambda *_a: None,
        add_user_group=lambda *_a: None,
    )

    def get_members(project_id):
        call_order.append("check")
        return list(project_members)

    grantable_roles = {"viewer", "admin"}

    def add_member(project_id, user_id, roles, *, audit_ctx):
        assert audit_ctx == AUDIT_CTX
        call_order.append(("add", project_id, user_id, roles))
        if grantable_roles.intersection(roles):
            project_members.add(user_id)

    rpc = types.SimpleNamespace(
        admin_get_users_ids_in_project=get_members,
        admin_add_user_to_project=add_member,
    )
    subject = types.SimpleNamespace(context=types.SimpleNamespace(
        rpc_manager=types.SimpleNamespace(call=rpc),
    ))
    namespace = {
        "Project": types.SimpleNamespace(id=object()),
        "auth": auth,
        "audit_ctx_or_current": lambda ctx: ctx,
        "db": types.SimpleNamespace(with_project_schema_session=with_project_schema_session),
        "log": types.SimpleNamespace(info=lambda *_a, **_k: None, warning=lambda *_a, **_k: None),
        "create_keycloak_user": lambda *_a, **_k: None,
    }
    exec(compile(ast.Module(body=[_function()], type_ignores=[]), str(POC), "exec"), namespace)  # pylint: disable=W0122
    return types.SimpleNamespace(
        run=lambda email, roles: namespace["add_user_to_project_or_create"](
            subject, email, 10, roles, audit_ctx=AUDIT_CTX,
        ),
        call_order=call_order,
        project_members=project_members,
        users=users,
        grantable_roles=grantable_roles,
    )


@pytest.mark.parametrize("second_roles", [["viewer"], ["admin"]])
def test_competing_invites_recheck_membership_under_the_project_lock(invite_rpc, second_roles):
    first = invite_rpc.run("ALICE@EXAMPLE.COM", ["viewer"])
    second = invite_rpc.run("alice@example.com", second_roles)

    assert first["status"] == "ok"
    assert second["status"] == "error"
    assert invite_rpc.call_order == [
        "lookup",
        "lock",
        "check",
        ("add", 10, 7, ["viewer"]),
        "check",
        "unlock",
        "lookup",
        "lock",
        "check",
        "unlock",
    ]


@pytest.mark.parametrize("collision, already_member", [(False, False), (True, False), (True, True)])
def test_identity_provisioning_precedes_lock_and_membership_is_checked(collision, already_member):
    call_order = []
    project_members = {23} if already_member else set()

    def create_user(email, *, audit_ctx):
        assert audit_ctx == AUDIT_CTX
        call_order.append(("create", email))
        if collision:
            raise RuntimeError("unique email collision")
        return 23

    def get_user(email):
        call_order.append(("resolve", email))
        return {"id": 23, "email": email}

    def get_members(project_id):
        call_order.append(("check", project_id))
        return list(project_members)

    def add_member(project_id, user_id, roles, *, audit_ctx):
        assert audit_ctx == AUDIT_CTX
        call_order.append(("add", project_id, user_id, roles))
        project_members.add(user_id)

    class Query:
        def filter(self, *_args):
            return self

        def with_for_update(self):
            call_order.append("lock")
            return self

        def first(self):
            return (10,)

    class Session:
        def query(self, *_args):
            return Query()

    @contextlib.contextmanager
    def with_project_schema_session(_project_id):
        yield Session()

    auth = types.SimpleNamespace(
        list_users=lambda: [],
        add_user=create_user,
        get_user=get_user,
        add_user_provider=lambda user_id, email: call_order.append(("provider", user_id, email)),
        add_user_group=lambda user_id, group_id: call_order.append(("group", user_id, group_id)),
    )
    rpc = types.SimpleNamespace(
        admin_get_users_ids_in_project=get_members,
        admin_add_user_to_project=add_member,
    )
    subject = types.SimpleNamespace(context=types.SimpleNamespace(
        rpc_manager=types.SimpleNamespace(call=rpc),
    ))
    namespace = {
        "Project": types.SimpleNamespace(id=object()),
        "auth": auth,
        "audit_ctx_or_current": lambda ctx: ctx,
        "db": types.SimpleNamespace(with_project_schema_session=with_project_schema_session),
        "log": types.SimpleNamespace(info=lambda *_a, **_k: None, warning=lambda *_a, **_k: None,
                                     exception=lambda *_a, **_k: None),
        "create_keycloak_user": lambda email, **_k: call_order.append(("keycloak", email)),
    }
    exec(compile(ast.Module(body=[_function()], type_ignores=[]), str(POC), "exec"), namespace)  # pylint: disable=W0122

    result = namespace["add_user_to_project_or_create"](
        subject, "NEW@example.com", 10, ["viewer"], audit_ctx=AUDIT_CTX,
    )

    expected = [("keycloak", "new@example.com"), ("create", "new@example.com")]
    if collision:
        expected.append(("resolve", "new@example.com"))
    else:
        expected.extend([("provider", 23, "new@example.com"), ("group", 23, 1)])
    expected.extend(["lock", ("check", 10)])
    if already_member:
        assert result["status"] == "error"
    else:
        assert result["status"] == "ok"
        assert result["id"] == 23
        expected.extend([("add", 10, 23, ["viewer"]), ("check", 10)])
    assert call_order == expected


@pytest.mark.parametrize("roles, named", [(["admin"], "admin"), (["no-such-role"], "no-such-role"), ([], "no roles")])
def test_invite_that_grants_no_role_is_an_error(invite_rpc, roles, named):
    invite_rpc.grantable_roles.discard("admin")

    result = invite_rpc.run("alice@example.com", roles)

    assert result["status"] == "error"
    assert named in result["msg"]
    assert "id" not in result


@pytest.mark.parametrize("new_user, outcome", [(False, "was not added"), (True, "was created but not added")])
def test_refused_invite_says_whether_the_account_was_created(invite_rpc, new_user, outcome):
    if new_user:
        invite_rpc.users.clear()

    assert outcome in invite_rpc.run("alice@example.com", ["no-such-role"])["msg"]


def test_invite_with_one_grantable_role_succeeds(invite_rpc):
    invite_rpc.grantable_roles.discard("admin")

    assert invite_rpc.run("alice@example.com", ["admin", "viewer"])["status"] == "ok"
