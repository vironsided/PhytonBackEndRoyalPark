from fastapi import APIRouter, Depends, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from sqlalchemy.orm import Session
from decimal import Decimal
from starlette import status as http_status
import json

from ..database import get_db
from ..deps import get_current_user, require_any_role
from ..models import (
    User, RoleEnum,
    Block,
    Tariff, MeterType, CustomerType,
    Resident, ResidentStatus, ResidentType,
    ResidentMeter,
    ResidentService,  # фикс-услуги (SERVICE/RENT)
)
from fastapi.templating import Jinja2Templates

router = APIRouter(prefix="/residents")
templates = Jinja2Templates(directory="app/templates")


def _parse_meters_json(raw: str):
    """
    Принимаем список элементов двух типов:
    - kind='METER': {
        kind:'METER',
        meter_type:'ELECTRIC'|'GAS'|'WATER',  # для 'SEWER' мы передаём meter_type='WATER' и sewer=True
        sewer?: bool,  # True => канализация
        serial, used(bool), initial(number), tariff_id(int)
      }
    - kind='SERVICE': {
        kind:'SERVICE',
        service_type:'SERVICE'|'RENT', amount:number, vat_percent:int
      }

    Возвращаем кортеж списков: (meters_list, services_list)
    """
    try:
        items = json.loads(raw or "[]")
        assert isinstance(items, list)
    except Exception:
        raise ValueError("invalid_json")

    meters, services = [], []
    for i, it in enumerate(items):
        kind = (it.get("kind") or "").upper()
        if kind == "SERVICE":
            stype = (it.get("service_type") or "").upper()
            if stype not in ("SERVICE", "RENT"):
                raise ValueError(f"bad_service_type_{i}")
            try:
                amt = Decimal(str(it.get("amount", 0)))
                if amt < 0:
                    amt = Decimal("0")
            except Exception:
                raise ValueError(f"bad_service_amount_{i}")
            try:
                vat = int(it.get("vat_percent", 0))
                if vat < 0:
                    vat = 0
                if vat > 100:
                    vat = 100
            except Exception:
                raise ValueError(f"bad_service_vat_{i}")

            services.append({"service_type": stype, "amount": amt, "vat_percent": vat})
        else:
            # Счётчик (включая «Канализацию», тогда meter_type='WATER' и sewer=True)
            mtype = (it.get("meter_type") or "").upper()
            if mtype not in ("ELECTRIC", "GAS", "WATER"):
                raise ValueError(f"bad_meter_type_{i}")
            serial = (it.get("serial") or "").strip()
            used = bool(it.get("used") or False)
            try:
                init = Decimal(str(it.get("initial", 0)))
                if init < 0:
                    init = Decimal("0")
            except Exception:
                raise ValueError(f"bad_initial_{i}")
            try:
                tariff_id = int(it.get("tariff_id"))
            except Exception:
                raise ValueError(f"bad_tariff_{i}")

            sewer = bool(it.get("sewer") or False)
            meters.append({
                "meter_type": mtype,
                "serial": serial,
                "used": used,
                "initial": init,
                "tariff_id": tariff_id,
                "sewer": sewer,
            })

    return meters, services


@router.get("/", response_class=HTMLResponse,
            dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN, RoleEnum.OPERATOR))])
def list_residents(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    block_id: str | None = None,  # строка вместо int — безопасно для пустого значения
    status: str | None = None,
    rtype: str | None = None,
    q: str | None = None,
):
    blocks = db.query(Block).order_by(Block.name.asc()).all()

    query = db.query(Resident)

    # аккуратно сконвертируем block_id, если он не пустой
    bid = None
    if block_id is not None and str(block_id).strip() != "":
        try:
            bid = int(block_id)
        except ValueError:
            bid = None

    if bid is not None:
        query = query.filter(Resident.block_id == bid)

    if status in {s.value for s in ResidentStatus}:
        query = query.filter(Resident.status == ResidentStatus(status))

    if rtype in {t.value for t in ResidentType}:
        query = query.filter(Resident.resident_type == ResidentType(rtype))

    if q:
        like = f"%{q.strip()}%"
        query = query.filter(
            (Resident.unit_number.ilike(like)) |
            (Resident.owner_full_name.ilike(like)) |
            (Resident.owner_phone.ilike(like)) |
            (Resident.owner_email.ilike(like))
        )

    residents = query.order_by(Resident.id.asc()).all()

    # Тарифы (все) — фильтрация по типу делается на фронте
    tariffs = db.query(Tariff).order_by(Tariff.name.asc()).all()

    return templates.TemplateResponse("residents.html", {
        "request": request,
        "user": user,
        "blocks": blocks,
        "tariffs": tariffs,
        "residents": residents,
        "block_id": block_id or "",
        "status": status or "",
        "rtype": rtype or "",
        "q": q or "",
        "ResidentStatus": ResidentStatus,
        "ResidentType": ResidentType,
        "MeterType": MeterType,
        "CustomerType": CustomerType,
    })


@router.post("/create", dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN, RoleEnum.OPERATOR))])
def create_resident(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    block_id: int = Form(...),
    unit_number: str = Form(...),
    comment: str = Form(""),
    resident_type: str = Form(...),
    customer_type: str = Form(...),
    status: str = Form(...),
    owner_full_name: str = Form(""),
    owner_phone: str = Form(""),
    owner_email: str = Form(""),
    meters_json: str = Form("[]"),
):
    unit_number = unit_number.strip()
    if not unit_number:
        return RedirectResponse(url="/residents?error=empty_unit", status_code=http_status.HTTP_302_FOUND)

    if resident_type not in {t.value for t in ResidentType}:
        return RedirectResponse(url="/residents?error=bad_rtype", status_code=http_status.HTTP_302_FOUND)
    if customer_type not in {c.value for c in CustomerType}:
        return RedirectResponse(url="/residents?error=bad_ctype", status_code=http_status.HTTP_302_FOUND)
    if status not in {s.value for s in ResidentStatus}:
        return RedirectResponse(url="/residents?error=bad_status", status_code=http_status.HTTP_302_FOUND)

    # парсим услуги и счётчики
    try:
        meters, services = _parse_meters_json(meters_json)
    except ValueError as e:
        return RedirectResponse(url=f"/residents?error=meters_{e}", status_code=http_status.HTTP_302_FOUND)

    # валидация блока
    blk = db.get(Block, int(block_id))
    if not blk:
        return RedirectResponse(url="/residents?error=bad_block", status_code=http_status.HTTP_302_FOUND)

    # уникальность номера внутри блока
    exists = db.query(Resident).filter(
        Resident.block_id == blk.id,
        Resident.unit_number == unit_number
    ).first()
    if exists:
        return RedirectResponse(url="/residents?error=exists", status_code=http_status.HTTP_302_FOUND)

    r = Resident(
        block_id=blk.id,
        unit_number=unit_number,
        comment=comment or None,
        resident_type=ResidentType(resident_type),
        customer_type=CustomerType(customer_type),
        status=ResidentStatus(status),
        owner_full_name=(owner_full_name or None),
        owner_phone=(owner_phone or None),
        owner_email=(owner_email or None),
        created_by_id=user.id
    )
    db.add(r)
    db.flush()  # получим r.id

    # ====== meters ======
    for m in meters:
        tariff = db.get(Tariff, m["tariff_id"])
        if not tariff:
            db.rollback()
            return RedirectResponse(url="/residents?error=bad_tariff", status_code=http_status.HTTP_302_FOUND)

        note = "[SEWER]" if m["sewer"] else None
        db.add(ResidentMeter(
            resident_id=r.id,
            meter_type=MeterType(m["meter_type"]),
            serial_number=m["serial"],
            initial_reading=m["initial"],
            tariff_id=tariff.id,
            note=note
        ))

    # ====== services (фикс-услуги) ======
    for s in services:
        db.add(ResidentService(
            resident_id=r.id,
            service_type=s["service_type"],   # 'SERVICE' | 'RENT'
            amount=s["amount"],
            vat_percent=s["vat_percent"],
            created_by_id=user.id
        ))

    db.commit()
    return RedirectResponse(url="/residents?ok=created", status_code=http_status.HTTP_302_FOUND)


@router.get("/{resident_id}/json",
            dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN, RoleEnum.OPERATOR))])
def get_resident_json(resident_id: int, db: Session = Depends(get_db)):
    r = db.get(Resident, resident_id)
    if not r:
        return JSONResponse({"error": "notfound"}, status_code=404)

    # services для редактирования
    services = db.query(ResidentService).filter(
        ResidentService.resident_id == r.id,
        ResidentService.is_active == True
    ).all()

    return {
        "id": r.id,
        "block_id": r.block_id,
        "unit_number": r.unit_number,
        "comment": r.comment,
        "resident_type": r.resident_type.value,
        "customer_type": r.customer_type.value,
        "status": r.status.value,
        "owner_full_name": r.owner_full_name or "",
        "owner_phone": r.owner_phone or "",
        "owner_email": r.owner_email or "",
        "meters": [
            # Счётчики
            {
                "kind": "METER",
                "meter_type": m.meter_type.value,
                "serial": m.serial_number,
                "used": (m.initial_reading or 0) > 0,
                "initial": float(m.initial_reading or 0),
                "tariff_id": m.tariff_id,
                "sewer": (m.note or "").startswith("[SEWER]"),
            } for m in r.meters
        ] + [
            # Фикс-услуги
            {
                "kind": "SERVICE",
                "service_type": s.service_type,        # 'SERVICE' | 'RENT'
                "amount": float(s.amount or 0),
                "vat_percent": s.vat_percent,
            } for s in services
        ]
    }


@router.post("/{resident_id}/update",
             dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN, RoleEnum.OPERATOR))])
def update_resident(
    resident_id: int,
    db: Session = Depends(get_db),
    block_id: int = Form(...),
    unit_number: str = Form(...),
    comment: str = Form(""),
    resident_type: str = Form(...),
    customer_type: str = Form(...),
    status: str = Form(...),
    owner_full_name: str = Form(""),
    owner_phone: str = Form(""),
    owner_email: str = Form(""),
    meters_json: str = Form("[]"),
):
    r = db.get(Resident, resident_id)
    if not r:
        return RedirectResponse(url="/residents?error=notfound", status_code=http_status.HTTP_302_FOUND)

    unit_number = unit_number.strip()
    if not unit_number:
        return RedirectResponse(url="/residents?error=empty_unit", status_code=http_status.HTTP_302_FOUND)

    # парсим услуги и счётчики
    try:
        meters, services = _parse_meters_json(meters_json)
    except ValueError as e:
        return RedirectResponse(url=f"/residents?error=meters_{e}", status_code=http_status.HTTP_302_FOUND)

    if resident_type not in {t.value for t in ResidentType}:
        return RedirectResponse(url="/residents?error=bad_rtype", status_code=http_status.HTTP_302_FOUND)
    if customer_type not in {c.value for c in CustomerType}:
        return RedirectResponse(url="/residents?error=bad_ctype", status_code=http_status.HTTP_302_FOUND)
    if status not in {s.value for s in ResidentStatus}:
        return RedirectResponse(url="/residents?error=bad_status", status_code=http_status.HTTP_302_FOUND)

    blk = db.get(Block, int(block_id))
    if not blk:
        return RedirectResponse(url="/residents?error=bad_block", status_code=http_status.HTTP_302_FOUND)

    # уникальность номера внутри блока
    exists = db.query(Resident).filter(
        Resident.id != r.id,
        Resident.block_id == blk.id,
        Resident.unit_number == unit_number
    ).first()
    if exists:
        return RedirectResponse(url="/residents?error=exists", status_code=http_status.HTTP_302_FOUND)

    # обновим резидента
    r.block_id = blk.id
    r.unit_number = unit_number
    r.comment = comment or None
    r.resident_type = ResidentType(resident_type)
    r.customer_type = CustomerType(customer_type)
    r.status = ResidentStatus(status)
    r.owner_full_name = owner_full_name or None
    r.owner_phone = owner_phone or None
    r.owner_email = owner_email or None

    # Полная замена: сначала удаляем, затем добавляем
    db.query(ResidentMeter).filter(ResidentMeter.resident_id == r.id).delete()
    db.query(ResidentService).filter(ResidentService.resident_id == r.id).delete()

    for m in meters:
        tariff = db.get(Tariff, m["tariff_id"])
        if not tariff:
            db.rollback()
            return RedirectResponse(url="/residents?error=bad_tariff", status_code=http_status.HTTP_302_FOUND)

        note = "[SEWER]" if m["sewer"] else None
        db.add(ResidentMeter(
            resident_id=r.id,
            meter_type=MeterType(m["meter_type"]),
            serial_number=m["serial"],
            initial_reading=m["initial"],
            tariff_id=tariff.id,
            note=note
        ))

    for s in services:
        db.add(ResidentService(
            resident_id=r.id,
            service_type=s["service_type"],
            amount=s["amount"],
            vat_percent=s["vat_percent"],
            created_by_id=None
        ))

    db.commit()
    return RedirectResponse(url="/residents?ok=updated", status_code=http_status.HTTP_302_FOUND)


@router.post("/{resident_id}/delete",
             dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN, RoleEnum.OPERATOR))])
def delete_resident(resident_id: int, db: Session = Depends(get_db)):
    r = db.get(Resident, resident_id)
    if not r:
        return RedirectResponse(url="/residents?error=notfound", status_code=http_status.HTTP_302_FOUND)
    db.delete(r)
    db.commit()
    return RedirectResponse(url="/residents?ok=deleted", status_code=http_status.HTTP_302_FOUND)
