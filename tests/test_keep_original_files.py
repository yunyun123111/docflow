"""原文件保护测试：整理外部目录默认复制不移动、改名/回收/撤销均不改动原位置文件。"""
from __future__ import annotations

import time
from pathlib import Path


def _wait_job(client, job_id, timeout=20):
    for _ in range(timeout * 10):
        j = client.get(f"/api/processing/jobs/{job_id}").json()
        if j["status"] != "running":
            return j
        time.sleep(0.1)
    raise AssertionError("任务超时")


def _write_contract(path: Path, code: str = "XS-2026-0991") -> str:
    text = (
        f"销售合同\n合同编号：{code}\n甲方：某某科技有限公司\n乙方：北方钢铁贸易有限公司\n"
        "签订日期：2026-03-05\n合同金额：¥350,000.00\n双方约定按季度结算，货到30天内付款。"
    )
    path.write_text(text, encoding="utf-8")
    return text


def test_external_dir_auto_archive_and_undo_keep_original(client, db, tmp_path):
    from backend.config import settings
    from backend.models import Document

    ext_dir = tmp_path / "ext_docs"
    ext_dir.mkdir()
    orig = ext_dir / "重要合同原件.txt"
    content = _write_contract(orig)

    r = client.post("/api/processing/jobs", json={"source_dir": str(ext_dir), "recursive": True})
    assert r.status_code == 200, r.text
    job = _wait_job(client, r.json()["id"])
    assert job["archived"] == 1, job

    # 原位置文件完好无损
    assert orig.is_file()
    assert orig.read_text(encoding="utf-8") == content
    assert [p.name for p in ext_dir.iterdir()] == ["重要合同原件.txt"]

    doc = db.query(Document).filter(Document.original_filename == "重要合同原件.txt").first()
    assert doc is not None
    assert doc.status == "archived"
    archived = Path(doc.current_path)
    assert archived.is_file()
    assert str(archived.resolve()).startswith(str(settings.document_root.resolve()))
    assert archived.resolve() != orig.resolve()

    # 再次扫描同一外部目录：应跳过已处理文件，不重复入库
    r2 = client.post("/api/processing/jobs", json={"source_dir": str(ext_dir), "recursive": True})
    assert r2.status_code == 200
    job2 = _wait_job(client, r2.json()["id"])
    assert job2["total"] == 0

    # 撤销归档：移入待整理区，绝不往原目录写回重复副本
    ru = client.post("/api/documents/batch-undo", json={"ids": [doc.id]})
    assert ru.status_code == 200 and [x["id"] for x in ru.json()["done"]] == [doc.id], ru.text
    db.expire_all()
    assert not archived.exists()
    undone_path = Path(doc.current_path)
    assert undone_path.is_file()
    assert str(undone_path.resolve()).startswith(str(settings.inbox_root.resolve()))
    assert [p.name for p in ext_dir.iterdir()] == ["重要合同原件.txt"]


def test_external_review_rename_recycle_restore_purge_keep_original(client, db, tmp_path):
    from backend.config import settings
    from backend.models import Document

    ext_dir = tmp_path / "ext_review"
    ext_dir.mkdir()
    p1 = ext_dir / "待审原件1.txt"
    p1.write_text("无明显特征词的外部文档内容 ALPHA-111", encoding="utf-8")
    p2 = ext_dir / "待审原件2.txt"
    p2.write_text("无明显特征词的外部文档内容 BETA-222", encoding="utf-8")

    r = client.post("/api/processing/jobs", json={"source_dir": str(ext_dir), "recursive": True})
    assert r.status_code == 200
    job = _wait_job(client, r.json()["id"])
    assert job["need_review"] == 2

    doc1 = db.query(Document).filter(Document.original_filename == "待审原件1.txt").first()
    doc2 = db.query(Document).filter(Document.original_filename == "待审原件2.txt").first()
    assert doc1 and doc2

    # 1. 未归档前手工重命名：不修改原目录文件名，而是在待整理区生成重命名副本
    rr = client.post(f"/api/documents/{doc1.id}/rename", json={"filename": "手工改名文档"})
    assert rr.status_code == 200, rr.text
    db.expire_all()
    assert p1.is_file()
    assert [p.name for p in sorted(ext_dir.iterdir())] == ["待审原件1.txt", "待审原件2.txt"]
    renamed_path = Path(doc1.current_path)
    assert renamed_path.is_file()
    assert renamed_path.name == "手工改名文档.txt"
    assert str(renamed_path.resolve()).startswith(str(settings.inbox_root.resolve()))

    # 2. 未归档前删除进回收站 → 恢复 → 再次删除并彻底删除：原位置文件始终完好
    rd = client.delete(f"/api/documents/{doc2.id}")
    assert rd.status_code == 200
    rid = rd.json()["recycle_id"]
    assert p2.is_file()

    r_restore = client.post(f"/api/recycle/{rid}/restore")
    assert r_restore.status_code == 200, r_restore.text
    db.expire_all()
    restored_path = Path(doc2.current_path)
    assert restored_path.is_file()
    assert str(restored_path.resolve()).startswith(str(settings.inbox_root.resolve()))
    assert [p.name for p in sorted(ext_dir.iterdir())] == ["待审原件1.txt", "待审原件2.txt"]

    rd2 = client.delete(f"/api/documents/{doc2.id}")
    assert rd2.status_code == 200
    rid2 = rd2.json()["recycle_id"]
    rp = client.post(f"/api/recycle/{rid2}/purge", params={"confirm": "true"})
    assert rp.status_code == 200
    assert p2.is_file()


def test_keep_original_files_setting_can_switch_to_move(client, db, tmp_path):
    from backend.config import settings
    from backend.models import Document

    assert client.get("/api/settings").json()["keep_original_files"] is True
    assert client.get("/api/system/components").json()["keep_original_files"] is True

    ext_dir = tmp_path / "ext_move"
    ext_dir.mkdir()
    orig = ext_dir / "可移走合同.txt"
    _write_contract(orig, code="XS-2026-0992")

    try:
        resp = client.put("/api/settings", json={"keep_original_files": False})
        assert resp.status_code == 200
        assert resp.json()["keep_original_files"] is False

        r = client.post("/api/processing/jobs", json={"source_dir": str(ext_dir), "recursive": True})
        assert r.status_code == 200
        job = _wait_job(client, r.json()["id"])
        assert job["archived"] == 1

        assert not orig.exists()
        doc = db.query(Document).filter(Document.original_filename == "可移走合同.txt").first()
        assert doc and Path(doc.current_path).is_file()
    finally:
        client.put("/api/settings", json={"keep_original_files": True})
        assert settings.KEEP_ORIGINAL_FILES is True
