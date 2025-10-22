from fastapi import APIRouter, Depends, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from sqlalchemy.orm import Session
from starlette import status
import json
from decimal import Decimal

from ..database import get_db
from ..deps import get_current_user, require_any_role
from ..models import User, RoleEnum, Tariff, TariffStep, MeterType, CustomerType
from fastapi.templating import Jinja2Templates

router = APIRouter(prefix="/tariffs")
templates = Jinja2Templates(directory="app/templates")


def _parse_steps_json(raw: str):
    try:
        data = json.loads(raw or "[]")
        assert isinstance(data, list)
    except Exception:
        raise ValueError("invalid_json")

    steps = []
    for i, item in enumerate(data):
        try:
            f = Decimal(str(item.get("from")))
            t = item.get("to")
            t = None if (t is None or str(t).strip() == "") else Decimal(str(t))
            p = Decimal(str(item.get("price")))
        except Exception:
            raise ValueError(f"invalid_step_{i}")

        if f < 0 or p < 0:
            raise ValueError(f"negative_values_{i}")
        if t is not None and t <= f:
            raise ValueError(f"range_order_{i}")
        steps.append((f, t, p))

    if not steps:
        raise ValueError("empty_steps")

    # Проверим, что интервалы не пересекаются и идут подряд (без дыр)
    for i in range(len(steps) - 1):
        f1, t1, _ = steps[i]
        f2, t2, _ = steps[i + 1]
        if t1 is None:
            raise ValueError("infinite_not_last")
        if f2 != t1:
            raise ValueError("not_continuous")

    # Только последняя может быть бесконечной
    if len(steps) >= 1:
        *_, last = steps
        if last[1] is None:
            pass  # ок
    return steps


@router.get("/", response_class=HTMLResponse, dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN))])
def list_tariffs(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db),
                 meter: str | None = None, ctype: str | None = None, q: str | None = None):
    query = db.query(Tariff)
    if meter in {m.value for m in MeterType}:
        query = query.filter(Tariff.meter_type == MeterType(meter))
    if ctype in {c.value for c in CustomerType}:
        query = query.filter(Tariff.customer_type == CustomerType(ctype))
    if q:
        query = query.filter(Tariff.name.ilike(f"%{q.strip()}%"))

    tariffs = query.order_by(Tariff.id.asc()).all()

    return templates.TemplateResponse("tariffs.html", {
        "request": request,
        "user": user,
        "tariffs": tariffs,
        "meter": meter or "",
        "ctype": ctype or "",
        "q": q or "",
        "MeterType": MeterType,
        "CustomerType": CustomerType,
    })


@router.post("/create", dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN))])
def create_tariff(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db),
                  name: str = Form(...), meter_type: str = Form(...), customer_type: str = Form(...),
                  vat_percent: int = Form(...), steps_json: str = Form(...)):
    name = name.strip()
    if not name:
        return RedirectResponse(url="/tariffs?error=empty_name", status_code=302)
    if meter_type not in {m.value for m in MeterType}:
        return RedirectResponse(url="/tariffs?error=bad_meter", status_code=302)
    if customer_type not in {c.value for c in CustomerType}:
        return RedirectResponse(url="/tariffs?error=bad_customer", status_code=302)
    if not (0 <= vat_percent <= 100):
        return RedirectResponse(url="/tariffs?error=bad_vat", status_code=302)

    try:
        steps = _parse_steps_json(steps_json)
    except ValueError as e:
        return RedirectResponse(url=f"/tariffs?error=steps_{e}", status_code=302)

    # уникальность внутри пары (meter_type, customer_type)
    exists = db.query(Tariff).filter(
        Tariff.name == name,
        Tariff.meter_type == MeterType(meter_type),
        Tariff.customer_type == CustomerType(customer_type),
    ).first()
    if exists:
        return RedirectResponse(url="/tariffs?error=exists", status_code=302)

    t = Tariff(
        name=name,
        meter_type=MeterType(meter_type),
        customer_type=CustomerType(customer_type),
        vat_percent=int(vat_percent),
        created_by_id=user.id
    )
    db.add(t)
    db.flush()  # получим id

    for f, to, p in steps:
        db.add(TariffStep(tariff_id=t.id, from_value=f, to_value=to, price=p))

    db.commit()
    return RedirectResponse(url="/tariffs?ok=created", status_code=302)


@router.get("/{tariff_id}/json", dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN))])
def get_tariff_json(tariff_id: int, db: Session = Depends(get_db)):
    t = db.get(Tariff, tariff_id)
    if not t:
        return JSONResponse({"error": "notfound"}, status_code=404)
    return {
        "id": t.id,
        "name": t.name,
        "meter_type": t.meter_type.value,
        "customer_type": t.customer_type.value,
        "vat_percent": t.vat_percent,
        "steps": [
            {"from": float(s.from_value), "to": (None if s.to_value is None else float(s.to_value)), "price": float(s.price)}
            for s in t.steps
        ]
    }


@router.post("/{tariff_id}/update", dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN))])
def update_tariff(tariff_id: int, db: Session = Depends(get_db),
                  name: str = Form(...), meter_type: str = Form(...), customer_type: str = Form(...),
                  vat_percent: int = Form(...), steps_json: str = Form(...)):
    t = db.get(Tariff, tariff_id)
    if not t:
        return RedirectResponse(url="/tariffs?error=notfound", status_code=302)

    name = name.strip()
    if not name:
        return RedirectResponse(url="/tariffs?error=empty_name", status_code=302)
    if meter_type not in {m.value for m in MeterType}:
        return RedirectResponse(url="/tariffs?error=bad_meter", status_code=302)
    if customer_type not in {c.value for c in CustomerType}:
        return RedirectResponse(url="/tariffs?error=bad_customer", status_code=302)
    if not (0 <= vat_percent <= 100):
        return RedirectResponse(url="/tariffs?error=bad_vat", status_code=302)

    try:
        steps = _parse_steps_json(steps_json)
    except ValueError as e:
        return RedirectResponse(url=f"/tariffs?error=steps_{e}", status_code=302)

    # проверка уникальности имени в рамках новой пары типов
    exists = db.query(Tariff).filter(
        Tariff.id != t.id,
        Tariff.name == name,
        Tariff.meter_type == MeterType(meter_type),
        Tariff.customer_type == CustomerType(customer_type),
    ).first()
    if exists:
        return RedirectResponse(url="/tariffs?error=exists", status_code=302)

    # обновим тариф
    t.name = name
    t.meter_type = MeterType(meter_type)
    t.customer_type = CustomerType(customer_type)
    t.vat_percent = int(vat_percent)

    # полная замена ступеней
    db.query(TariffStep).filter(TariffStep.tariff_id == t.id).delete()
    for f, to, p in steps:
        db.add(TariffStep(tariff_id=t.id, from_value=f, to_value=to, price=p))

    db.commit()
    return RedirectResponse(url="/tariffs?ok=updated", status_code=302)


@router.post("/{tariff_id}/delete", dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN))])
def delete_tariff(tariff_id: int, db: Session = Depends(get_db)):
    t = db.get(Tariff, tariff_id)
    if not t:
        return RedirectResponse(url="/tariffs?error=notfound", status_code=302)
    db.delete(t)
    db.commit()
    return RedirectResponse(url="/tariffs?ok=deleted", status_code=302)
