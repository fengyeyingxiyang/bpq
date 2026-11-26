"""Admin: editable knowledge (retrofit plans, troubleshooting experience, symptom flows) and its text format."""
from __future__ import annotations

import json
import os

from fastapi import HTTPException, Request
from pydantic import BaseModel

from .flows import FlowError
from . import expert_text, plans_text
from .plans import validate as plans_validate
from .expert import validate as expert_validate

from .deps import expert, flows, plans
from .core import TextIn, _note, admin


def _knowledge_endpoints(name: str, label: str, obj, validate):
    """GET/PUT/DELETE for one editable knowledge file (plan templates, troubleshooting families)."""

    def get() -> dict:
        path = obj.source_path()
        return {"text": path.read_text(encoding="utf-8"), "custom": bool(obj.override and obj.override.is_file())}

    def put(body: TextIn, request: Request) -> dict:
        try:
            doc = json.loads(body.text)
        except ValueError as exc:
            raise HTTPException(400, f"不是有效的 JSON：{exc}")
        errs = validate(doc)
        if errs:
            raise HTTPException(400, "；".join(errs[:6]))
        obj.override.parent.mkdir(parents=True, exist_ok=True)
        tmp = obj.override.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, obj.override)
        obj.reload()
        _note(request, f"修改{label}")
        return {"ok": True}

    def delete(request: Request) -> dict:
        if obj.override and obj.override.is_file():
            obj.override.unlink()
        obj.reload()
        _note(request, f"{label}恢复为程序自带版本")
        return {"ok": True}

    admin.get(f"/{name}")(get)
    admin.put(f"/{name}")(put)
    admin.delete(f"/{name}")(delete)


_knowledge_endpoints("plans", "改造方案模板", plans, plans_validate)


def _plans_doc() -> dict:
    return json.loads(plans.source_path().read_text(encoding="utf-8"))


@admin.get("/plans/text")
def admin_plans_text() -> dict:
    """The plan templates as plain editable text (the JSON endpoints above stay for tools that want JSON)."""
    return {"text": plans_text.render(_plans_doc()), "custom": bool(plans.override and plans.override.is_file()), "skeleton": plans_text.SKELETON}


@admin.post("/plans/check")
def admin_plans_check(body: TextIn) -> dict:
    doc, errors, warnings = plans_text.parse(body.text)
    if doc is None:
        return {"ok": False, "errors": errors, "warnings": warnings, "plans": []}
    allp = doc["plans"] + ([doc["generic"]] if "generic" in doc else [])
    return {"ok": True, "errors": [], "warnings": warnings,
            "plans": [{"title": p["title"], "sections": len(p["sections"]), "items": sum(len(x["items"]) for x in p["sections"]), "keywords": len(p["keywords"])} for p in allp]}


@admin.put("/plans/text")
def admin_plans_save_text(body: TextIn, request: Request) -> dict:
    doc, errors, warnings = plans_text.parse(body.text)
    if doc is None:
        raise HTTPException(400, "；".join(errors))
    plans.override.parent.mkdir(parents=True, exist_ok=True)
    tmp = plans.override.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, plans.override)
    plans.reload()
    _note(request, f"修改改造方案模板（共 {len(plans.plans)} 个方案）")
    return {"ok": True, "plans": len(plans.plans), "warnings": warnings}


_knowledge_endpoints("expert", "排查经验库", expert, expert_validate)


def _expert_doc() -> dict:
    doc = json.loads(expert.source_path().read_text(encoding="utf-8"))
    doc.pop("_note", None)
    return doc


@admin.get("/expert/text")
def admin_expert_text() -> dict:
    """The troubleshooting knowledge as plain editable text (the JSON endpoint above stays for tools)."""
    return {"text": expert_text.render(_expert_doc()), "custom": bool(expert.override and expert.override.is_file()), "skeleton": expert_text.SKELETON}


@admin.post("/expert/check")
def admin_expert_check(body: TextIn) -> dict:
    doc, errors, warnings = expert_text.parse(body.text)
    if doc is None:
        return {"ok": False, "errors": errors, "warnings": warnings, "families": []}
    return {"ok": True, "errors": [], "warnings": warnings, "symptoms": len(doc["symptoms"]),
            "families": [{"title": f["title"], "causes": len(f["causes"]), "steps": len(f["steps"]), "field": len(f["field"])} for f in doc["families"]]}


@admin.put("/expert/text")
def admin_expert_save_text(body: TextIn, request: Request) -> dict:
    doc, errors, warnings = expert_text.parse(body.text)
    if doc is None:
        raise HTTPException(400, "；".join(errors))
    expert.override.parent.mkdir(parents=True, exist_ok=True)
    tmp = expert.override.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, expert.override)
    expert.reload()
    _note(request, f"修改排查经验库（共 {len(expert.families)} 个故障类别）")
    return {"ok": True, "families": len(expert.families), "warnings": warnings}


class FlowIn(BaseModel):
    source: str
    replace_id: str = ""


@admin.get("/flows")
def admin_flows() -> list[dict]:
    return flows.list(full=True)


@admin.post("/flows/check")
def admin_flows_check(body: FlowIn) -> dict:
    """Dry run: what would be saved, or what is wrong with the text."""
    try:
        from . import flows as flows_mod

        fs = flows_mod.parse(body.source)
    except FlowError as exc:
        return {"ok": False, "errors": exc.errors}
    return {"ok": True, "errors": [], "flows": [{"id": f["id"], "title": f["title"], "questions": sum(1 for n in f["nodes"].values() if n["type"] == "q"), "conclusions": sum(1 for n in f["nodes"].values() if n["type"] == "a")} for f in fs]}


@admin.put("/flows")
def admin_flows_save(body: FlowIn, request: Request) -> dict:
    try:
        f = flows.save(body.source, body.replace_id.strip())
    except FlowError as exc:
        raise HTTPException(400, "；".join(exc.errors[:6]))
    _note(request, f"保存排查流程《{f['title']}》")
    return f


@admin.delete("/flows/{flow_id}")
def admin_flows_delete(flow_id: str, request: Request) -> dict:
    try:
        res = flows.delete(flow_id)
    except KeyError:
        raise HTTPException(404, "没有这个流程")
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    _note(request, f"{'恢复内置' if res == 'restored' else '删除'}排查流程 {flow_id}")
    return {"result": res}
