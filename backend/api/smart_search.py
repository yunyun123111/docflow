"""智能查账 API：自然语言查账/查条款、快捷标签、往来单位别名管理。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from backend.database import get_db
from backend.models import Company, normalize_company_name
from backend.schemas import CompanyIn, CompanyPatchRequest, SmartSearchQueryRequest
from backend.services import entity_matcher, smart_search

router = APIRouter(prefix="/api/smart-search", tags=["smart_search"])


def _company_dict(c: Company) -> dict:
    return {
        "id": c.id,
        "standard_name": c.standard_name,
        "aliases": entity_matcher.parse_aliases(c.aliases),
        "aliases_text": c.aliases or "",
        "role": c.role,
        "source": c.source,
    }


@router.post("/query")
def query_smart_search(req: SmartSearchQueryRequest, db: Session = Depends(get_db)):
    return smart_search.run_smart_search(
        db,
        req.query,
        selected_company=req.selected_company,
        include_all_companies=req.include_all_companies,
    )


@router.get("/quick-tags")
def list_quick_tags():
    return {"items": smart_search.QUICK_TAGS}


@router.get("/companies")
def list_companies(db: Session = Depends(get_db)):
    entity_matcher.sync_companies_from_data(db)
    rows = db.query(Company).order_by(Company.standard_name).all()
    return {"items": [_company_dict(c) for c in rows]}


@router.post("/companies/sync")
def sync_companies(db: Session = Depends(get_db)):
    added = entity_matcher.sync_companies_from_data(db)
    rows = db.query(Company).order_by(Company.standard_name).all()
    return {"added": added, "total": len(rows), "items": [_company_dict(c) for c in rows]}


@router.post("/companies")
def create_company(req: CompanyIn, db: Session = Depends(get_db)):
    name = req.standard_name.strip()
    if db.query(Company).filter(Company.standard_name == name).first():
        raise HTTPException(409, f"往来单位「{name}」已存在")
    comp = Company(
        standard_name=name,
        normalized_name=normalize_company_name(name),
        aliases=entity_matcher.format_aliases(req.aliases),
        role=req.role or "双边",
        source="manual",
    )
    db.add(comp)
    db.commit()
    db.refresh(comp)
    return _company_dict(comp)


@router.put("/companies/{company_id}")
def update_company(company_id: int, req: CompanyPatchRequest, db: Session = Depends(get_db)):
    comp = db.get(Company, company_id)
    if not comp:
        raise HTTPException(404, "往来单位不存在")
    if req.standard_name is not None:
        name = req.standard_name.strip()
        if not name:
            raise HTTPException(400, "公司标准名称不能为空")
        dup = db.query(Company).filter(Company.standard_name == name, Company.id != company_id).first()
        if dup:
            raise HTTPException(409, f"往来单位「{name}」已存在")
        comp.standard_name = name
        comp.normalized_name = normalize_company_name(name)
    if req.aliases is not None:
        comp.aliases = entity_matcher.format_aliases(req.aliases)
    if req.role is not None:
        comp.role = req.role
    db.commit()
    db.refresh(comp)
    return _company_dict(comp)


@router.delete("/companies/{company_id}")
def delete_company(company_id: int, db: Session = Depends(get_db)):
    comp = db.get(Company, company_id)
    if not comp:
        raise HTTPException(404, "往来单位不存在")
    db.delete(comp)
    db.commit()
    return {"ok": True}
