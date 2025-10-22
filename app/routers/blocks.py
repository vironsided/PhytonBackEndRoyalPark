from fastapi import APIRouter, Depends, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette import status

from ..database import get_db
from ..deps import get_current_user, require_any_role
from ..models import User, RoleEnum, Block

from fastapi.templating import Jinja2Templates

router = APIRouter(prefix="/blocks")
templates = Jinja2Templates(directory="app/templates")


@router.get("/", response_class=HTMLResponse, dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN))])
def list_blocks(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    blocks = db.query(Block).order_by(Block.id.asc()).all()
    return templates.TemplateResponse("blocks.html", {
        "request": request,
        "user": user,
        "blocks": blocks
    })


@router.post("/create", dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN))])
def create_block(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db),
                 name: str = Form(...)):
    name = name.strip()
    if not name:
        return RedirectResponse(url="/blocks?error=empty", status_code=status.HTTP_302_FOUND)

    exists = db.query(Block).filter(Block.name == name).first()
    if exists:
        return RedirectResponse(url="/blocks?error=exists", status_code=status.HTTP_302_FOUND)

    b = Block(name=name, created_by_id=user.id)
    db.add(b)
    db.commit()
    return RedirectResponse(url="/blocks?ok=created", status_code=status.HTTP_302_FOUND)


@router.post("/{block_id}/rename", dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN))])
def rename_block(block_id: int, new_name: str = Form(...), db: Session = Depends(get_db)):
    new_name = new_name.strip()
    if not new_name:
        return RedirectResponse(url="/blocks?error=empty", status_code=302)

    blk = db.get(Block, block_id)
    if not blk:
        return RedirectResponse(url="/blocks?error=notfound", status_code=302)

    # проверим уникальность
    exists = db.query(Block).filter(Block.name == new_name, Block.id != block_id).first()
    if exists:
        return RedirectResponse(url="/blocks?error=exists", status_code=302)

    blk.name = new_name
    db.commit()
    return RedirectResponse(url="/blocks?ok=renamed", status_code=302)


@router.post("/{block_id}/delete", dependencies=[Depends(require_any_role(RoleEnum.ROOT, RoleEnum.ADMIN))])
def delete_block(block_id: int, db: Session = Depends(get_db)):
    blk = db.get(Block, block_id)
    if not blk:
        return RedirectResponse(url="/blocks?error=notfound", status_code=302)
    db.delete(blk)
    db.commit()
    return RedirectResponse(url="/blocks?ok=deleted", status_code=302)
