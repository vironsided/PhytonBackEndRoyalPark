from fastapi import APIRouter, Depends, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from sqlalchemy.orm import Session
from starlette import status
from ..models import Invoice, InvoiceLine
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import json
from ..models import ResidentService
from ..database import get_db
from ..deps import get_current_user, require_any_role
from ..models import (
    User, RoleEnum,
    Block, Resident, ResidentMeter, MeterType, CustomerType,
    Tariff, TariffStep,
    MeterReading, ReadingLog,
    Invoice, InvoiceLine,
)

from fastapi.templating import Jinja2Templates

router = APIRouter(prefix="/readings")
templates = Jinja2Templates(directory="app/templates")


# ====== расчёт по ступеням тарифа ======
def money(x: Decimal) -> Decimal:
    return x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

def compute_amount(consumption: Decimal, tariff: Tariff) -> tuple[Decimal, Decimal, Decimal, list[dict]]:
    """
    Возвращает (amount_net, amount_vat, amount_total, breakdown[])
    """
    left = Decimal(consumption)
    total_net = Decimal("0")
    breakdown = []

    steps = tariff.steps  # уже по возрастанию from_value
    for st in steps:
        if left <= 0:
            break
        st_from = Decimal(st.from_value)
        st_to = Decimal(st.to_value) if st.to_value is not None else None
        price = Decimal(st.price)

        # сколько попадает в текущую ступень
        if st_to is None:
            chunk = left
        else:
            # ширина ступени = st_to - st_from
            width = st_to - st_from
            chunk = left if left <= width else width

        if chunk > 0:
            part = chunk * price
            total_net += part
            breakdown.append({
                "from": float(st_from),
                "to": (None if st_to is None else float(st_to)),
                "qty": float(chunk),
                "price": float(price),
                "sum": float(money(part))
            })
            left -= chunk

    vat = money(total_net * Decimal(tariff.vat_percent) / Decimal(100))
    total = money(total_net + vat)
    return (money(total_net), vat, total, breakdown)


# ====== Страница и JSON-помощники ======
@router.get("/", response_class=HTMLResponse,
            dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN, RoleEnum.OPERATOR))])
def list_readings(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db),
                  block_id: str | None = None, resident_id: str | None = None,
                  meter_type: str | None = None, year: int | None = None, month: int | None = None, q: str | None = None):
    blocks = db.query(Block).order_by(Block.name.asc()).all()

    # Резиденты для селекта
    residents_q = db.query(Resident).order_by(Resident.unit_number.asc())
    if block_id and block_id.strip():
        try:
            residents_q = residents_q.filter(Resident.block_id == int(block_id))
        except ValueError:
            pass
    if q:
        like = f"%{q.strip()}%"
        residents_q = residents_q.filter(
            (Resident.unit_number.ilike(like)) |
            (Resident.owner_full_name.ilike(like)) |
            (Resident.owner_phone.ilike(like)) |
            (Resident.owner_email.ilike(like))
        )
    residents = residents_q.all()

    now = datetime.utcnow()
    year = year or now.year
    month = month or now.month

    from_dt = datetime(year, month, 1)
    to_dt = datetime(year + (1 if month == 12 else 0),
                     (1 if month == 12 else month + 1), 1)

    # Показания за период
    readings_q = db.query(MeterReading).join(ResidentMeter).join(Resident)
    if block_id and block_id.strip():
        try:
            readings_q = readings_q.filter(Resident.block_id == int(block_id))
        except ValueError:
            pass
    if resident_id and resident_id.strip():
        try:
            readings_q = readings_q.filter(Resident.id == int(resident_id))
        except ValueError:
            pass
    if meter_type in {"ELECTRIC", "GAS", "WATER"}:
        readings_q = readings_q.filter(ResidentMeter.meter_type == MeterType(meter_type))
    readings_q = readings_q.filter(
        MeterReading.reading_date >= from_dt,
        MeterReading.reading_date < to_dt
    )

    period_readings = readings_q.all()

    # Агрегат по счётчикам
    rows: dict[int, dict] = {}
    for rd in period_readings:
        meter = rd.resident_meter
        res_id = meter.resident_id
        unit = "кВт·ч" if meter.meter_type == MeterType.ELECTRIC else "м³"

        entry = rows.setdefault(res_id, {"resident": meter.resident, "meters": {}, "services": []})
        mrow = entry["meters"].setdefault(meter.id, {
            "meter": meter,
            "unit": unit,
            "consumption": Decimal("0"),
            "total": Decimal("0"),
        })
        mrow["consumption"] += Decimal(rd.consumption)
        mrow["total"]       += Decimal(rd.amount_total)

    # Услуги за текущий месяц из строк счёта, сгруппированные по названию
    SERVICE_TITLES = {"Технические услуги (за месяц)", "Аренда (за месяц)"}
    inv_lines_q = (
        db.query(InvoiceLine, Invoice)
          .join(Invoice, InvoiceLine.invoice_id == Invoice.id)
          .filter(Invoice.period_year == year, Invoice.period_month == month)
    )
    if block_id and block_id.strip():
        try:
            inv_lines_q = inv_lines_q.join(Resident, Invoice.resident_id == Resident.id).filter(Resident.block_id == int(block_id))
        except ValueError:
            pass
    if resident_id and resident_id.strip():
        try:
            inv_lines_q = inv_lines_q.filter(Invoice.resident_id == int(resident_id))
        except ValueError:
            pass

    # группировка: {resident_id: {title: Decimal(sum)}}
    services_map: dict[int, dict[str, Decimal]] = {}
    for line, inv in inv_lines_q.all():
        if line.description in SERVICE_TITLES:
            res_map = services_map.setdefault(inv.resident_id, {})
            res_map[line.description] = res_map.get(line.description, Decimal("0")) + Decimal(line.amount_total or 0)

    # перенесём в rows как массив (title/total), чтобы шаблон прост
    for rid, title_sum in services_map.items():
        entry = rows.setdefault(rid, {"resident": db.get(Resident, rid), "meters": {}, "services": []})
        entry["services"] = [{"title": title, "total": total} for title, total in title_sum.items()]

    return templates.TemplateResponse("readings.html", {
        "request": request,
        "user": user,
        "blocks": blocks,
        "residents": residents,
        "rows": rows,
        "period_readings": period_readings,
        "meter_type": meter_type or "",
        "block_id": block_id or "",
        "resident_id": resident_id or "",
        "year": year,
        "month": month,
        "q": q or "",
        "MeterType": MeterType,
    })




@router.get("/detail/{resident_id}", response_class=HTMLResponse,
            dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN, RoleEnum.OPERATOR))])
def readings_detail(resident_id: int, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    r = db.get(Resident, resident_id)
    if not r:
        return RedirectResponse(url="/readings?error=resident_notfound", status_code=302)

    # История по каждому счётчику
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

    # строки фикс-услуг по резиденту (все периоды, новые вверху)
    SERVICE_TITLES = {"Технические услуги (за месяц)", "Аренда (за месяц)"}
    service_q = (
        db.query(Invoice, InvoiceLine)
        .join(InvoiceLine, InvoiceLine.invoice_id == Invoice.id)
        .filter(Invoice.resident_id == r.id, InvoiceLine.description.in_(SERVICE_TITLES))
        .order_by(Invoice.period_year.desc(), Invoice.period_month.desc(), InvoiceLine.id.desc())
        .all()
    )

    return templates.TemplateResponse("readings_detail.html", {
        "request": request,
        "user": user,
        "resident": r,
        "meters": meters,
        "history": history,
        "service_lines": [{"invoice": inv, "line": ln} for inv, ln in service_q],
    })


@router.get("/resident/{resident_id}/meters")
def get_resident_meters(resident_id: int, db: Session = Depends(get_db)):
    r = db.get(Resident, resident_id)
    if not r:
        return JSONResponse({"error": "notfound"}, status_code=404)

    meters = []
    for m in r.meters:
        last = (
            db.query(MeterReading)
            .filter(MeterReading.resident_meter_id == m.id)
            .order_by(MeterReading.created_at.desc(), MeterReading.id.desc())
            .first()
        )
        prev_value = Decimal(m.initial_reading) if not last else Decimal(last.value)

        # если в note пометка [SEWER] — это канализация
        is_sewer = (m.note or "").startswith("[SEWER]")
        display_type = (
            "Канализация" if is_sewer else
            ("Электричество" if m.meter_type == MeterType.ELECTRIC else ("Газ" if m.meter_type == MeterType.GAS else "Вода"))
        )
        unit = "кВт·ч" if m.meter_type == MeterType.ELECTRIC else "м³"

        meters.append({
            "meter_id": m.id,
            "type": m.meter_type.value,          # ELECTRIC / GAS / WATER
            "display_type": display_type,        # текст для UI
            "is_sewer": is_sewer,
            "serial": m.serial_number,
            "tariff_id": m.tariff_id,
            "tariff_name": m.tariff.name,
            "vat_percent": m.tariff.vat_percent,
            "prev_value": float(prev_value),
            "unit": unit,
        })

    # ---- фикс-услуги ----
    services = []
    fixed = db.query(ResidentService).filter(
        ResidentService.resident_id == r.id,
        ResidentService.is_active == True
    ).all()
    for s in fixed:
        # определяем текст строки счета, чтобы найти "предыдущее" начисление по этой услуге
        desc = "Технические услуги (за месяц)" if s.service_type == "SERVICE" else "Аренда (за месяц)"
        prev_line = (
            db.query(InvoiceLine, Invoice)
            .join(Invoice, InvoiceLine.invoice_id == Invoice.id)
            .filter(Invoice.resident_id == r.id, InvoiceLine.description == desc)
            .order_by(Invoice.period_year.desc(), Invoice.period_month.desc(), InvoiceLine.id.desc())
            .first()
        )
        prev_total = float(prev_line[0].amount_total) if prev_line else 0.0

        services.append({
            "service_id": s.id,
            "service_type": s.service_type,  # 'SERVICE' | 'RENT'
            "display_type": ("Технические услуги" if s.service_type == "SERVICE" else "Аренда"),
            "amount": float(s.amount or 0),
            "vat_percent": int(s.vat_percent or 0),
            "prev_total": prev_total,  # <<< НОВОЕ: предыдущая сумма по услуге
        })

    return {"meters": meters, "services": services}


@router.post("/create",
             dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN, RoleEnum.OPERATOR))])
def create_readings(user: User = Depends(get_current_user), db: Session = Depends(get_db),
                    resident_id: int = Form(...), date_str: str = Form(""),
                    payload_json: str = Form(...), note: str = Form(""),
                    services_json: str = Form("[]")):
    """
    payload_json:
    [
      {"meter_id": 10, "new_value": 345.67},
      ...
    ]
    """
    r = db.get(Resident, resident_id)
    if not r:
        return RedirectResponse(url="/readings?error=resident_notfound", status_code=302)

    try:
        items = json.loads(payload_json)
        assert isinstance(items, list)
    except Exception:
        return RedirectResponse(url="/readings?error=bad_payload", status_code=302)

    # отмеченные услуги
    try:
        svc_items = json.loads(services_json or "[]")
        assert isinstance(svc_items, list)
    except Exception:
        svc_items = []
    selected_service_ids = set()
    for it in svc_items:
        try:
            sid = int(it.get("service_id"))
            take = bool(it.get("take", False))
            if take:
                selected_service_ids.add(sid)
        except Exception:
            continue

    # дата записи (по умолчанию сегодня)
    try:
        reading_date = datetime.strptime(date_str, "%Y-%m-%d") if date_str else datetime.utcnow()
    except Exception:
        reading_date = datetime.utcnow()

    # агрегаты для счёта
    period_year = reading_date.year
    period_month = reading_date.month

    created_readings: list[MeterReading] = []

    for it in items:
        meter_id = int(it.get("meter_id"))
        new_value = Decimal(str(it.get("new_value")))
        m = db.get(ResidentMeter, meter_id)
        if not m or m.resident_id != r.id:
            db.rollback()
            return RedirectResponse(url="/readings?error=meter_notfound", status_code=302)

        # предыдущее значение
        last = (
            db.query(MeterReading)
            .filter(MeterReading.resident_meter_id == m.id)
            .order_by(MeterReading.created_at.desc(), MeterReading.id.desc())
            .first()
        )
        prev_val = Decimal(m.initial_reading) if not last else Decimal(last.value)
        if new_value < prev_val:
            db.rollback()
            return RedirectResponse(url="/readings?error=value_less_prev", status_code=302)

        consumption = new_value - prev_val

        # рассчёт суммы
        t = db.get(Tariff, m.tariff_id)
        net, vat, total, _ = compute_amount(consumption, t)

        rd = MeterReading(
            resident_meter_id=m.id,
            reading_date=reading_date,
            value=new_value,
            consumption=consumption,
            tariff_id=t.id,
            amount_net=net,
            vat_percent=t.vat_percent,
            amount_vat=vat,
            amount_total=total,
            note=note or None,
            created_by_id=user.id,
        )
        db.add(rd)
        db.flush()   # получим id
        created_readings.append(rd)

        # лог
        db.add(ReadingLog(
            action="CREATE",
            reading_id=rd.id,
            resident_meter_id=m.id,
            user_id=user.id,
            details=f"new={float(new_value)}, prev={float(prev_val)}, cons={float(consumption)}, tariff={t.id}",
        ))

    # найдём/создадим инвойс за период
    inv = db.query(Invoice).filter(
        Invoice.resident_id == r.id,
        Invoice.period_year == period_year,
        Invoice.period_month == period_month
    ).first()
    if not inv:
        inv = Invoice(
            resident_id=r.id,
            period_year=period_year,
            period_month=period_month,
            created_by_id=user.id
        )
        db.add(inv)
        db.flush()

    # добавим строки по созданным показаниям
    for rd in created_readings:
        unit = "кВт·ч" if rd.resident_meter.meter_type == MeterType.ELECTRIC else "м³"
        # если это канализация (пометка в note), меняем подпись
        is_sewer = (rd.resident_meter.note or "").startswith("[SEWER]")
        title = "Канализация" if is_sewer else rd.resident_meter.meter_type.value
        desc = f"{title} {float(rd.consumption)} {unit}"
        db.add(InvoiceLine(
            invoice_id=inv.id,
            meter_reading_id=rd.id,
            description=desc,
            amount_net=rd.amount_net,
            amount_vat=rd.amount_vat,
            amount_total=rd.amount_total,
        ))

    # ---- фикс-услуги, отмеченные в модалке ----
    if selected_service_ids:
        fixed_services = db.query(ResidentService).filter(
            ResidentService.resident_id == r.id,
            ResidentService.is_active == True,
            ResidentService.id.in_(selected_service_ids)
        ).all()
        for svc in fixed_services:
            net = Decimal(svc.amount or 0)
            vatp = int(svc.vat_percent or 0)
            vat = money(net * Decimal(vatp) / Decimal(100))
            total = money(net + vat)
            desc = "Технические услуги (за месяц)" if svc.service_type == "SERVICE" else "Аренда (за месяц)"
            db.add(InvoiceLine(
                invoice_id=inv.id,
                meter_reading_id=None,
                description=desc,
                amount_net=net,
                amount_vat=vat,
                amount_total=total,
            ))

    # пересчёт итогов счета
    inv.amount_net = Decimal("0")
    inv.amount_vat = Decimal("0")
    inv.amount_total = Decimal("0")
    for ln in inv.lines:
        inv.amount_net += Decimal(ln.amount_net)
        inv.amount_vat += Decimal(ln.amount_vat)
        inv.amount_total += Decimal(ln.amount_total)

    db.commit()
    return RedirectResponse(url="/readings?ok=created", status_code=302)


@router.post("/delete-last",
             dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN, RoleEnum.OPERATOR))])
def delete_last_reading(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db),
                        meter_id: int = Form(...)):
    ajax = request.headers.get("x-requested-with") == "fetch"

    m = db.get(ResidentMeter, meter_id)
    if not m:
        if ajax:
            return JSONResponse({"ok": False, "error": "meter_notfound"}, status_code=400)
        return RedirectResponse(url="/readings?error=meter_notfound", status_code=302)

    last = (
        db.query(MeterReading)
        .filter(MeterReading.resident_meter_id == m.id)
        .order_by(MeterReading.created_at.desc(), MeterReading.id.desc())
        .first()
    )
    if not last:
        if ajax:
            return JSONResponse({"ok": False, "error": "nothing_to_delete"}, status_code=200)
        return RedirectResponse(url="/readings?error=nothing_to_delete", status_code=302)

    # удалить строку счета
    db.query(InvoiceLine).filter(InvoiceLine.meter_reading_id == last.id).delete()

    # логирование
    db.add(ReadingLog(
        action="DELETE",
        reading_id=last.id,
        resident_meter_id=m.id,
        user_id=user.id,
        details="deleted last reading",
    ))
    db.delete(last)

    # пересчитать/удалить инвойс периода
    inv = db.query(Invoice).filter(
        Invoice.resident_id == m.resident_id,
        Invoice.period_year == last.reading_date.year,
        Invoice.period_month == last.reading_date.month
    ).first()
    if inv:
        inv.amount_net = 0
        inv.amount_vat = 0
        inv.amount_total = 0
        for ln in inv.lines:
            inv.amount_net += ln.amount_net
            inv.amount_vat += ln.amount_vat
            inv.amount_total += ln.amount_total
        if len(inv.lines) == 0:
            db.delete(inv)

    db.commit()
    if ajax:
        return JSONResponse({"ok": True})
    return RedirectResponse(url="/readings?ok=deleted", status_code=302)


@router.get("/quote")
def quote(tariff_id: int, qty: float, db: Session = Depends(get_db)):
    """
    Вернёт расчёт по ступеням для заданного тарифа и расхода qty.
    Используется модалкой "Запись показателя" для онлайнового пересчёта.
    """
    t = db.get(Tariff, tariff_id)
    if not t:
        return JSONResponse({"error": "tariff_notfound"}, status_code=404)
    net, vat, total, breakdown = compute_amount(Decimal(str(qty)), t)
    return {
        "amount_net": float(net),
        "amount_vat": float(vat),
        "amount_total": float(total),
        "vat_percent": t.vat_percent,
        "breakdown": breakdown,
    }

@router.post("/delete-service-last",
             dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN, RoleEnum.OPERATOR))])
def delete_service_last(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db),
                        resident_id: int = Form(...), service_id: int = Form(...)):
    ajax = request.headers.get("x-requested-with") == "fetch"

    svc = db.get(ResidentService, service_id)
    if not svc or svc.resident_id != resident_id:
        if ajax:
            return JSONResponse({"ok": False, "error": "service_notfound"}, status_code=400)
        return RedirectResponse(url="/readings?error=service_notfound", status_code=302)

    # Выберем все строки счетов резидента за все периоды по типу услуги
    # Ищем по началу названия (LIKE 'Технические услуги (%' / 'Аренда (%')
    like_prefix = "Технические услуги (%" if svc.service_type == "SERVICE" else "Аренда (%"

    line_q = (
        db.query(InvoiceLine, Invoice)
          .join(Invoice, InvoiceLine.invoice_id == Invoice.id)
          .filter(Invoice.resident_id == resident_id)
          .filter(InvoiceLine.description.ilike(like_prefix))
          .order_by(Invoice.period_year.desc(), Invoice.period_month.desc(), InvoiceLine.id.desc())
    )
    row = line_q.first()
    if not row:
        if ajax:
            return JSONResponse({"ok": False, "error": "nothing_to_delete"}, status_code=200)
        return RedirectResponse(url="/readings?error=nothing_to_delete", status_code=302)

    line, inv = row
    db.delete(line)

    # Пересчёт/удаление инвойса
    inv.amount_net = 0; inv.amount_vat = 0; inv.amount_total = 0
    for ln in inv.lines:
        inv.amount_net += ln.amount_net
        inv.amount_vat += ln.amount_vat
        inv.amount_total += ln.amount_total
    if len(inv.lines) == 0:
        db.delete(inv)

    db.commit()
    if ajax:
        return JSONResponse({"ok": True})
    return RedirectResponse(url="/readings?ok=deleted", status_code=302)
