from queue import Empty
from typing import Optional, Tuple, List
from flask import request, g
from pylon.core.tools import log

import cachetools
from pydantic.v1 import ValidationError

from tools import auth, VaultClient, db, api_tools, db_tools, rpc_tools, this, register_openapi

from sqlalchemy.exc import NoResultFound
from ...models.pd.project import ProjectCreatePD
from ...models.project import Project

from ...utils import get_project_user
from ...utils.project_steps import create_project, get_steps, ProjectCreateError
from ...utils import project_steps


def _audit_users(module, user_ids):
    """ {user_id: id / name / email} in one call; empty when it fails (events keep the ids) """
    if not user_ids:
        return {}
    try:
        users = module.context.rpc_manager.timeout(10).auth_list_users(user_ids=list(user_ids))
    except Exception:  # pylint: disable=W0703
        log.exception("Lifecycle audit: member names not read")
        return {}
    return {user["id"]: {"id": user["id"], "name": user.get("name"), "email": user.get("email")}
            for user in users}


def delete_project(project_id: int, module, audit_ctx=None) -> List[dict]:
    with db.with_project_schema_session(None) as session:
        project = session.query(Project).where(Project.id == project_id).first()
        if not project:
            return None, 404
        # Read before the steps run: membership is in auth_core and survives the project (#7504)
        audit_ctx = project_steps.audit_ctx_or_current(audit_ctx)
        try:
            members = module.context.rpc_manager.call.admin_get_users_roles_in_project(project_id) or {}
        except Exception:  # pylint: disable=W0703
            log.exception("Lifecycle audit: members of project %s not read", project_id)
            members = {}
        try:
            system_user_id = get_project_user(project.id)['id']
        except (RuntimeError, KeyError, NoResultFound):
            system_user_id = None
        # The system user's removal is recorded by its own delete_user (SystemUser step)
        members = {int(k): v for k, v in members.items() if int(k) != system_user_id}
        audit_events = project_steps.delete_events(
            project, members, _audit_users(module, members), audit_ctx,
        )

        context = {
            'project': project,
            'vault_client': VaultClient.from_project(project),
            'system_user_id': system_user_id,
            'session': session,
            'audit_events': audit_events,
        }

        statuses: List[dict] = []
        for step in get_steps(module, reverse=True):
            try:
                step.delete(**context)
                session.commit()
            except Exception as e:
                log.warning('step exc %s %s', repr(step), e)
            statuses.append(step.status['deleted'])

        # Memberships live in auth_core and outlive the project; their removal is already audited above.
        # Only once the project row is gone: a failed delete keeps its members (and records no events)
        session.expire_all()
        if session.query(Project.id).where(Project.id == project_id).first() is not None:
            log.error("Project %s was not deleted; its memberships are kept", project_id)
        else:
            try:
                module.context.rpc_manager.timeout(30).auth_purge_project_memberships(project_id)
            except Exception:  # pylint: disable=W0703
                log.exception("Memberships of deleted project %s not purged", project_id)

        module.context.event_manager.fire_event('project_deleted', context['project'].to_json())
        return statuses


@cachetools.cached(cache=this.module.check_public_role_cache)
def filter_for_check_public_role(user_id):
    check_public_project_allowed = None
    rpc_timeout = rpc_tools.RpcMixin().rpc.timeout

    try:
        from tools import elitea_config  # pylint: disable=C0415,E0401
        public_project_id = int(elitea_config.get("ai_project_id", 1))

        support_project_id = None
        try:
            from tools import context as pylon_context  # pylint: disable=C0415
            if "support_assistant" in pylon_context.module_manager.modules:
                support_config = rpc_timeout(2).support_assistant_get_config()
                support_project_id = support_config.get('project_id')
        except Exception:
            pass

        def check_public_project_allowed(project) -> bool:
            project_id = project['id']
            hidden_projects = [public_project_id, support_project_id]

            if project_id in hidden_projects:
                roles = {role['name'] for role in rpc_timeout(
                    2
                ).admin_get_user_roles(project_id, user_id)}
                return 'admin' in roles

            return True
    except Empty as e:
        log.error(e)

    return check_public_project_allowed


def do_project_list(user_id, offset_, limit_, search_, check_public_role, module):
    projects = module.list_user_projects(
        user_id, offset_=offset_, limit_=limit_, search_=search_
    )

    if check_public_role:
        check_public_project_allowed = filter_for_check_public_role(user_id)
        if check_public_project_allowed:
            projects = list(filter(check_public_project_allowed, projects))

    return projects


class ProjectAPI(api_tools.APIModeHandler):
    @register_openapi(
        name="List Projects",
        description="List the projects the current user can access, with optional pagination and name search.",
        mcp_tool=True,
        mcp_description="Use this tool to list the projects the current user can access, with optional pagination (offset, limit) and name search. It returns each project's id, name, and metadata — the ids other Elitea tools need. Do not use it to create, modify, or delete projects. Read-only.",
        available_to_users=True,
        # The framework supplies the handler's mode. Listing needs no project ID.
        path_suffix_override="<string:mode>",
        parameters=[
            {"name": "offset", "in": "query", "schema": {"type": "integer"},
             "description": "Pagination offset."},
            {"name": "limit", "in": "query", "schema": {"type": "integer"},
             "description": "Number of projects to return."},
            {"name": "search", "in": "query", "schema": {"type": "string"},
             "description": "Filter projects by name."},
        ],
    )
    # list_user_projects scopes this listing to the caller's memberships.
    @api_tools.endpoint_metrics
    def get(self, **kwargs) -> tuple[dict, int] | tuple[list, int]:
        user_id = auth.current_user().get("id")
        if not user_id:
            return list(), 200
        #
        offset_ = request.args.get("offset")
        limit_ = request.args.get("limit")
        search_ = request.args.get("search")
        #
        check_public_role = request.args.get("check_public_role")

        projects = do_project_list(user_id, offset_, limit_, search_, check_public_role, self.module)
        return projects, 200


class AdminAPI(api_tools.APIModeHandler):
    @register_openapi(
        name="List Projects (Admin)",
        description="List projects for the current user. Admin mode.",
        parameters=[
            {"name": "offset", "in": "query", "schema": {"type": "integer"},
             "description": "Pagination offset."},
            {"name": "limit", "in": "query", "schema": {"type": "integer"},
             "description": "Number of projects to return."},
            {"name": "search", "in": "query", "schema": {"type": "string"},
             "description": "Search query string."},
        ],
    )
    @auth.decorators.check_api({
        "permissions": ["projects.projects.project.view"],
        "recommended_roles": {
            "administration": {"admin": True, "viewer": True, "editor": True},
        }})
    @api_tools.endpoint_metrics
    def get(self, **kwargs) -> tuple[dict, int] | tuple[list, int]:
        user_id = auth.current_user().get("id")
        if not user_id:
            return list(), 200
        #
        offset_ = request.args.get("offset")
        limit_ = request.args.get("limit")
        search_ = request.args.get("search")
        #
        return self.module.list_user_projects(
            user_id, offset_=offset_, limit_=limit_, search_=search_, include_suspended=True
        ), 200

    @register_openapi(
        name="Create Project",
        description="Create a new project.",
        request_body=ProjectCreatePD,
    )
    @auth.decorators.check_api({
        "permissions": ["projects.projects.project.create"],
        "recommended_roles": {
            "administration": {"admin": True, "viewer": False, "editor": False},
            "default": {"admin": False, "viewer": False, "editor": False},
        }})
    @api_tools.endpoint_metrics
    def post(self, **kwargs) -> tuple[dict, int]:
        # Validate incoming data
        status_code = 201
        try:
            project_model = ProjectCreatePD.parse_obj(request.json)
        except ValidationError as e:
            return e.errors(), 400

        # steps = list(get_steps(self.module))
        context = {
            'project_model': project_model,
            'owner_id': g.auth.id,
            'roles': ['admin', ],
            'audit_ctx': project_steps.audit_ctx_or_current(None),
        }

        progress = []
        rollback_progress = []
        try:
            progress = create_project(self.module, context)
        except ProjectCreateError as e:
            log.exception('project create')
            status_code = 400
            progress = e.progress
            rollback_progress = e.rollback_progress
        except Exception as e:
            log.exception('project create')
            status_code = 400
        statuses: List[dict] = [step.status['created'] for step in progress]
        rollback_steps: List[dict] = [step.status['deleted'] for step in rollback_progress]
        result = {'steps': statuses, 'rollback_steps': rollback_steps}
        if status_code == 201 and context.get('project'):
            result['id'] = context['project'].id
        return result, status_code

    @register_openapi(
        name="Update Project",
        description="Update an existing project's name, owner, or plugins.",
        parameters=[
            {"name": "project_id", "in": "path", "schema": {"type": "integer"},
             "description": "Project identifier."},
        ],
    )
    @auth.decorators.check_api({
        "permissions": ["projects.projects.project.edit"],
        "recommended_roles": {
            "administration": {"admin": True, "viewer": False, "editor": False},
            "default": {"admin": False, "viewer": False, "editor": False},
        }})
    @api_tools.endpoint_metrics
    def put(self, project_id: Optional[int] = None) -> Tuple[dict, int]:
        # data = self._parser_post.parse_args()
        data = request.json
        if not project_id:
            return {"message": "Specify project id"}, 400
        with db.with_project_schema_session(None) as session:
            project = session.query(Project).where(Project.id == project_id).first()
            if project is None:
                return {"message": "Project not found"}, 404
            audit_events = project_steps.rename_events(
                project, data.get("name"), project_steps.audit_ctx_or_current(None),
            )
            if data["name"]:
                project.name = data["name"]
            if data["owner"]:
                project.owner = data["owner"]
            if data["plugins"]:
                project.plugins = data["plugins"]
            project_steps.audit_module().lifecycle_audit_record(session, audit_events)
            session.commit()
            return project.to_json(exclude_fields=Project.API_EXCLUDE_FIELDS), 200

    @register_openapi(
        name="Delete Project",
        description="Delete a project and all its associated resources.",
        parameters=[
            {"name": "project_id", "in": "path", "schema": {"type": "integer"},
             "description": "Project identifier."},
        ],
    )
    @auth.decorators.check_api({
        "permissions": ["projects.projects.project.delete"],
        "recommended_roles": {
            "administration": {"admin": True, "viewer": False, "editor": False},
            "default": {"admin": False, "viewer": False, "editor": False},
        }})
    @api_tools.endpoint_metrics
    def delete(self, project_id: int):
        user_ids = self.module.context.rpc_manager.call.admin_get_users_ids_in_project(project_id)
        self.module.context.event_manager.fire_event(
            "delete_project", {'project_id': project_id, 'user_ids': user_ids},
        )
        statuses = delete_project(project_id=project_id, module=self.module)
        return {'steps': statuses}, 200


class API(api_tools.APIBase):  # pylint: disable=R0903
    url_params = [
        "",
        "<string:mode>",
        "<string:mode>/<int:project_id>",
    ]

    mode_handlers = {
        'administration': AdminAPI,
        'default': ProjectAPI,
    }
