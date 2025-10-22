from fastapi import APIRouter, Depends, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from sqlalchemy.orm import Session
from starlette import status

from ..database import get_db
from ..deps import get_current_user, require_any_role
from ..models import User, RoleEnum, Block, Resident
from ..security import hash_password
from ..utils import generate_temp_password
from fastapi.templating import Jinja2Templates

router = APIRouter(prefix="/tenants", tags=["tenants"])
templates = Jinja2Templates(directory="app/templates")


@router.get("/", response_class=HTMLResponse,
            dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN, RoleEnum.OPERATOR))])
def tenants_list(request: Request, user: User = Depends(get_current_user),
                 db: Session = Depends(get_db),
                 block_id: str | None = None, q: str | None = None):
    # Пользователи только роли RESIDENT
    query = db.query(User).filter(User.role == RoleEnum.RESIDENT)

    if q:
        like = f"%{q.strip()}%"
        query = query.filter(
            (User.username.ilike(like)) |
            (User.full_name.ilike(like)) |
            (User.phone.ilike(like)) |
            (User.email.ilike(like))
        )

    tenants = query.order_by(User.id.asc()).all()

    # Данные для модалки: блоки и резиденты (для фильтра/чекбоксов)
    blocks = db.query(Block).order_by(Block.name.asc()).all()
    residents = db.query(Resident).order_by(Resident.block_id.asc(), Resident.unit_number.asc()).all()

    return templates.TemplateResponse("tenants.html", {
        "request": request,
        "user": user,
        "tenants": tenants,
        "blocks": blocks,
        "residents": residents,
        "block_id": block_id or "",
        "q": q or "",
    })


@router.post("/create",
             dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN, RoleEnum.OPERATOR))])
def tenant_create(request: Request, user: User = Depends(get_current_user),
                  db: Session = Depends(get_db),
                  username: str = Form(...),
                  full_name: str = Form(""),
                  phone: str = Form(""),
                  email: str = Form(""),
                  comment: str = Form(""),
                  resident_ids: list[int] = Form(default=[])):
    username = username.strip()
    if not username:
        return RedirectResponse(url="/tenants?error=empty_username", status_code=302)

    exists = db.query(User).filter(User.username == username).first()
    if exists:
        return RedirectResponse(url="/tenants?error=user_exists", status_code=302)

    temp = generate_temp_password(10)
    u = User(
        username=username,
        password_hash=hash_password(temp),
        role=RoleEnum.RESIDENT,
        require_password_change=True,
        temp_password_plain=temp,
        full_name=(full_name or None),
        phone=(phone or None),
        email=(email or None),
        comment=(comment or None),
    )
    db.add(u)
    db.flush()  # получим id

    # Привязка домов
    if resident_ids:
        objs = db.query(Resident).filter(Resident.id.in_(resident_ids)).all()
        u.resident_links = objs

    db.commit()
    return RedirectResponse(url="/tenants?ok=created", status_code=302)


@router.get("/{tenant_id}/json",
            dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN, RoleEnum.OPERATOR))])
def tenant_json(tenant_id: int, db: Session = Depends(get_db)):
    u = db.get(User, tenant_id)
    if not u or u.role != RoleEnum.RESIDENT:
        return JSONResponse({"error": "notfound"}, status_code=404)
    return {
        "id": u.id,
        "username": u.username,
        "full_name": u.full_name or "",
        "phone": u.phone or "",
        "email": u.email or "",
        "comment": u.comment or "",
        "resident_ids": [r.id for r in (u.resident_links or [])]
    }


@router.post("/{tenant_id}/update",
             dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN, RoleEnum.OPERATOR))])
def tenant_update(tenant_id: int, db: Session = Depends(get_db),
                  username: str = Form(...),
                  full_name: str = Form(""),
                  phone: str = Form(""),
                  email: str = Form(""),
                  comment: str = Form(""),
                  resident_ids: list[int] = Form(default=[])):
    u = db.get(User, tenant_id)
    if not u or u.role != RoleEnum.RESIDENT:
        return RedirectResponse(url="/tenants?error=notfound", status_code=302)

    username = username.strip()
    if not username:
        return RedirectResponse(url="/tenants?error=empty_username", status_code=302)

    # Проверка уникальности логина
    exists = db.query(User).filter(User.id != u.id, User.username == username).first()
    if exists:
        return RedirectResponse(url="/tenants?error=user_exists", status_code=302)

    u.username = username
    u.full_name = full_name or None
    u.phone = phone or None
    u.email = email or None
    u.comment = comment or None

    # Полная замена привязок
    objs = db.query(Resident).filter(Resident.id.in_(resident_ids or [])).all()
    u.resident_links = objs

    db.commit()
    return RedirectResponse(url="/tenants?ok=updated", status_code=302)


@router.post("/{tenant_id}/reset",
             dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN, RoleEnum.OPERATOR))])
def tenant_reset(tenant_id: int, db: Session = Depends(get_db)):
    u = db.get(User, tenant_id)
    if not u or u.role != RoleEnum.RESIDENT:
        return RedirectResponse(url="/tenants?error=notfound", status_code=302)
    temp = generate_temp_password(10)
    u.password_hash = hash_password(temp)
    u.require_password_change = True
    u.temp_password_plain = temp
    db.commit()
    return RedirectResponse(url="/tenants?ok=reset", status_code=302)


@router.post("/{tenant_id}/delete",
             dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN, RoleEnum.OPERATOR))])
def tenant_delete(tenant_id: int, db: Session = Depends(get_db)):
    u = db.get(User, tenant_id)
    if not u or u.role != RoleEnum.RESIDENT:
        return RedirectResponse(url="/tenants?error=notfound", status_code=302)
    db.delete(u)
    db.commit()
    return RedirectResponse(url="/tenants?ok=deleted", status_code=302)
