import re
import uuid
from typing import Any

from sqlalchemy.orm import Session

from apps.backend.agent.state import AgentPermission
from apps.backend.agent.tools.base import BaseTool
from atlas_db.models.core import MembershipStatus, OrganizationMember, Project


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug[:80] or f"project-{uuid.uuid4().hex[:8]}"


def _resolve_membership(
    db: Session, *, user_id: uuid.UUID | None, organization_id: uuid.UUID | None
) -> OrganizationMember | None:
    if user_id is None:
        return None
    q = db.query(OrganizationMember).filter(
        OrganizationMember.user_id == user_id,
        OrganizationMember.status == MembershipStatus.ACTIVE,
    )
    if organization_id is not None:
        q = q.filter(OrganizationMember.organization_id == organization_id)
    return q.order_by(OrganizationMember.created_at.asc()).first()


class ListProjectsTool(BaseTool):
    name = "list_projects"
    description = (
        "List projects available to the current user/organization. "
        "Use this to find a project_id before creating benchmarks/datasets."
    )
    required_permission = AgentPermission.READ
    parameters_schema = {
        "type": "object",
        "properties": {
            "organization_id": {
                "type": "string",
                "description": "Optional organization UUID. Defaults to the task organization.",
            }
        },
    }

    def execute(self, db: Session, **kwargs: Any) -> Any:
        user_id_raw = kwargs.get("user_id")
        org_id_raw = kwargs.get("organization_id")
        user_id = uuid.UUID(str(user_id_raw)) if user_id_raw else None
        org_id = uuid.UUID(str(org_id_raw)) if org_id_raw else None

        q = db.query(Project)
        if org_id is not None:
            member = _resolve_membership(db, user_id=user_id, organization_id=org_id)
            if user_id is not None and member is None:
                return {
                    "projects": [],
                    "message": "User is not an active member of the specified organization.",
                }
            q = q.filter(Project.org_id == org_id)
        elif user_id is not None:
            member = _resolve_membership(db, user_id=user_id, organization_id=None)
            if member is None:
                return {
                    "projects": [],
                    "message": "No organization membership found for this user. Create/join an organization first.",
                }
            q = q.filter(Project.org_id == member.organization_id)
        else:
            return {"projects": [], "message": "No user/org context available to list projects."}

        projects = q.order_by(Project.created_at.asc()).limit(50).all()
        return {
            "projects": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "slug": p.slug,
                    "organization_id": str(p.org_id) if p.org_id else None,
                }
                for p in projects
            ],
            "count": len(projects),
        }


class CreateProjectTool(BaseTool):
    name = "create_project"
    description = (
        "Create a project in the current organization. "
        "Use this when no project exists or the user asks to create/name a project. "
        "Returns the new project_id."
    )
    required_permission = AgentPermission.WRITE
    parameters_schema = {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "Project name. If omitted, a default name is used.",
            },
            "description": {
                "type": "string",
                "description": "Optional project description.",
            },
        },
    }

    def execute(self, db: Session, **kwargs: Any) -> Any:
        user_id_raw = kwargs.get("user_id")
        org_id_raw = kwargs.get("organization_id")
        user_id = uuid.UUID(str(user_id_raw)) if user_id_raw else None
        org_id = uuid.UUID(str(org_id_raw)) if org_id_raw else None

        member = _resolve_membership(db, user_id=user_id, organization_id=org_id)
        if member is None:
            raise ValueError(
                "No organization membership found for this user. "
                "An organization membership is required before creating a project."
            )

        org_id = member.organization_id
        name = (kwargs.get("name") or "").strip() or "Default Project"
        description = (kwargs.get("description") or "").strip() or None

        existing = (
            db.query(Project)
            .filter(Project.org_id == org_id, Project.name == name)
            .first()
        )
        if existing is not None:
            return {
                "id": str(existing.id),
                "name": existing.name,
                "slug": existing.slug,
                "organization_id": str(existing.org_id) if existing.org_id else None,
                "created": False,
                "message": "Project already existed; returning existing project.",
            }

        slug = _slugify(name)
        base_slug = slug
        i = 2
        while db.query(Project).filter(Project.org_id == org_id, Project.slug == slug).first():
            slug = f"{base_slug}-{i}"
            i += 1

        project = Project(
            name=name,
            slug=slug,
            description=description,
            org_id=org_id,
            created_by_member_id=member.id,
            updated_by_member_id=member.id,
        )
        db.add(project)
        db.commit()
        db.refresh(project)
        return {
            "id": str(project.id),
            "name": project.name,
            "slug": project.slug,
            "organization_id": str(project.org_id) if project.org_id else None,
            "created": True,
        }
