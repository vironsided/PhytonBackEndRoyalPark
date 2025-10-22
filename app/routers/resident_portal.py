from fastapi import APIRouter, Depends, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from sqlalchemy import func
from datetime import datetime
from decimal import Decimal

from ..database import get_db
from ..models import User, RoleEnum, Invoice, Resident
from ..security import verify_password, set_session, clear_session
from fastapi.templating import Jinja2Templates
from ..models import User, RoleEnum, Invoice, Resident, MeterReading, MeterType
from sqlalchemy import func
from ..models import User, RoleEnum, Resident, MeterReading, ResidentMeter
from fastapi import APIRouter, Depends, Request, Form, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from sqlalchemy import func
from datetime import datetime
from decimal import Decimal
import os
import pathlib

from ..database import get_db
from ..models import User, RoleEnum, Resident, ResidentMeter, MeterReading
from ..security import verify_password, set_session, clear_session, hash_password
from fastapi.templating import Jinja2Templates


router = APIRouter(prefix="/resident", tags=["resident"])
templates = Jinja2Templates(directory="app/templates")


@router.get("/login", response_class=HTMLResponse)
def resident_login_form(request: Request):
    return templates.TemplateResponse("resident_login.html", {"request": request, "error": None})


@router.post("/login")
def resident_login(request: Request, db: Session = Depends(get_db),
                   username: str = Form(...), password: str = Form(...)):
    user = db.query(User).filter(User.username == username, User.role == RoleEnum.RESIDENT).first()
    if not user or not verify_password(password, user.password_hash) or not user.is_active:
        return templates.TemplateResponse("resident_login.html", {"request": request, "error": "Неверные учетные данные"}, status_code=400)

    user.last_login_at = datetime.utcnow()
    db.commit()

    resp = RedirectResponse(url="/resident", status_code=302)
    set_session(resp, user.id)
    if user.require_password_change:
        resp = RedirectResponse(url="/force-change-password", status_code=302)
        set_session(resp, user.id)
    return resp


@router.get("/", response_class=HTMLResponse)
def resident_home(request: Request, db: Session = Depends(get_db)):
    from ..security import get_user_id_from_session
    uid = get_user_id_from_session(request)
    if not uid:
        return RedirectResponse(url="/resident/login", status_code=302)
    user = db.get(User, uid)
    if not user or user.role != RoleEnum.RESIDENT or not user.is_active:
        return RedirectResponse(url="/resident/login", status_code=302)

    residents = user.resident_links or []
    now = datetime.utcnow()

    debts_month: dict[int, Decimal] = {}
    debts_total: dict[int, Decimal] = {}

    for r in residents:
        month_sum = (
            db.query(func.coalesce(func.sum(MeterReading.amount_total), 0))
              .join(ResidentMeter, ResidentMeter.id == MeterReading.resident_meter_id)
              .filter(
                  ResidentMeter.resident_id == r.id,
                  MeterReading.reading_date >= datetime(now.year, now.month, 1),
                  MeterReading.reading_date < (
                      datetime(now.year + (1 if now.month == 12 else 0),
                               1 if now.month == 12 else now.month + 1, 1)
                  )
              ).scalar()
            or 0
        )
        all_sum = (
            db.query(func.coalesce(func.sum(MeterReading.amount_total), 0))
              .join(ResidentMeter, ResidentMeter.id == MeterReading.resident_meter_id)
              .filter(ResidentMeter.resident_id == r.id)
              .scalar()
            or 0
        )
        debts_month[r.id] = Decimal(month_sum)
        debts_total[r.id] = Decimal(all_sum)

    total_month = sum(debts_month.values(), Decimal("0"))
    total_all   = sum(debts_total.values(), Decimal("0"))

    return templates.TemplateResponse("resident_dashboard.html", {
        "request": request,
        "user": user,
        "residents": residents,
        "debts_month": debts_month,
        "debts_total": debts_total,
        "total_month": total_month,
        "total_all": total_all,
    })

def _save_avatar(file: UploadFile, user_id: int) -> str | None:
    if not file:
        return None
    if file.content_type not in ("image/jpeg","image/png","image/webp"):
        return None
    ext = ".jpg" if file.content_type=="image/jpeg" else (".png" if file.content_type=="image/png" else ".webp")
    base_dir = pathlib.Path("uploads/avatars") / str(user_id)
    base_dir.mkdir(parents=True, exist_ok=True)
    path = base_dir / f"avatar{ext}"
    with open(path, "wb") as f:
        f.write(file.file.read())
    # вернём путь, который будет доступен по /uploads/...
    rel_path = f"/uploads/avatars/{user_id}/avatar{ext}"
    return rel_path

@router.post("/profile/update")
def resident_profile_update(
    request: Request,
    db: Session = Depends(get_db),
    full_name: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    avatar: UploadFile = File(None)
):
    from ..security import get_user_id_from_session
    uid = get_user_id_from_session(request)
    if not uid:
        return RedirectResponse(url="/resident/login", status_code=302)
    user = db.get(User, uid)
    if not user or user.role != RoleEnum.RESIDENT or not user.is_active:
        return RedirectResponse(url="/resident/login", status_code=302)

    user.full_name = full_name or None
    user.phone = phone or None
    user.email = email or None

    if avatar and avatar.filename:
        rel = _save_avatar(avatar, user.id)
        if rel:
            user.avatar_path = rel

    db.commit()
    # тост: ?ok=profile_saved
    return RedirectResponse(url="/resident?ok=profile_saved", status_code=302)


@router.post("/profile/change-password")
def resident_change_password(
    request: Request,
    db: Session = Depends(get_db),
    current_password: str = Form(...),
    new_password: str = Form(...),
    new_password2: str = Form(...)
):
    from ..security import get_user_id_from_session
    uid = get_user_id_from_session(request)
    if not uid:
        return RedirectResponse(url="/resident/login", status_code=302)
    user = db.get(User, uid)
    if not user or user.role != RoleEnum.RESIDENT or not user.is_active:
        return RedirectResponse(url="/resident/login", status_code=302)

    if new_password != new_password2:
        return RedirectResponse(url="/resident?error=pw_mismatch", status_code=302)
    if not verify_password(current_password, user.password_hash):
        return RedirectResponse(url="/resident?error=pw_wrong", status_code=302)
    if len(new_password) < 6:
        return RedirectResponse(url="/resident?error=pw_short", status_code=302)

    user.password_hash = hash_password(new_password)
    user.require_password_change = False
    user.temp_password_plain = None
    user.last_password_change_at = datetime.utcnow()
    db.commit()
    # тост: ?ok=password_changed
    return RedirectResponse(url="/resident?ok=password_changed", status_code=302)




@router.get("/logout")
def resident_logout():
    resp = RedirectResponse(url="/resident/login", status_code=302)
    clear_session(resp)
    return resp

@router.get("/detail/{resident_id}", response_class=HTMLResponse)
def resident_detail(resident_id: int, request: Request, db: Session = Depends(get_db)):
    from ..security import get_user_id_from_session
    uid = get_user_id_from_session(request)
    if not uid:
        return RedirectResponse(url="/resident/login", status_code=302)
    user = db.get(User, uid)
    if not user or user.role != RoleEnum.RESIDENT or not user.is_active:
        return RedirectResponse(url="/resident/login", status_code=302)

    r = db.get(Resident, resident_id)
    # доступ только к своим домам
    if not r or (r not in (user.resident_links or [])):
        return RedirectResponse(url="/resident?error=forbidden", status_code=302)

    meters = r.meters
    history = {}
    for m in meters:
        recs = (
            db.query(MeterReading)
            .filter(MeterReading.resident_meter_id == m.id)
            .order_by(MeterReading.reading_date.desc(), MeterReading.id.desc())
            .all()
        )
        history[m.id] = recs

    return templates.TemplateResponse("resident_detail.html", {
        "request": request,
        "user": user,
        "resident": r,
        "meters": meters,
        "history": history,
        "MeterType": MeterType,  # для отображения единиц
    })

