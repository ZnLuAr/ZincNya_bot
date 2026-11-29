"""
tests/scripts/test_edit_data.py

测试离线数据编辑脚本 scripts/edit_data.py 的纯逻辑单元。

覆盖范围（跳过交互/编辑器/main 等 I/O 重的入口）：
    - 纯函数：calculate_sha256 / is_valid_table_name / format_size / classify_file / should_exclude
    - Validator：validate_json_format / validate_required_fields / validate_tags_json / validate_schema
    - BackupManager：create_backup / list_backups / restore_backup
    - DBEditor：export_to_json / import_from_json（含 dry_run、表名注入防护）
    - EncryptedDBEditor：load_key / 加密往返（export ↔ import）

scripts/ 不是 Python 包，通过 importlib 按文件路径加载。
"""

import importlib.util
import json
import sqlite3
from datetime import datetime as _real_datetime
from pathlib import Path

import pytest


# ===========================================================================
# 模块加载（scripts/ 非包，按路径加载）
# ===========================================================================

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_EDIT_DATA_PATH = _PROJECT_ROOT / "scripts" / "edit_data.py"


def _load_edit_data():
    spec = importlib.util.spec_from_file_location("edit_data_under_test", _EDIT_DATA_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


edit_data = _load_edit_data()


# ===========================================================================
# 纯函数
# ===========================================================================

def test_calculate_sha256_known_content(tmp_path):
    """已知内容的 SHA256 应与 hashlib 标准结果一致"""
    import hashlib

    f = tmp_path / "x.txt"
    content = b"hello zincnya"
    f.write_bytes(content)

    expected = hashlib.sha256(content).hexdigest()
    assert edit_data.calculate_sha256(f) == expected


def test_calculate_sha256_empty_file(tmp_path):
    """空文件的 SHA256 是固定值"""
    f = tmp_path / "empty.txt"
    f.write_bytes(b"")
    assert edit_data.calculate_sha256(f) == (
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    )


@pytest.mark.parametrize("name,valid", [
    ("memory_entries", True),
    ("todos", True),
    ("_private", True),
    ("Table1", True),
    ("messages; DROP TABLE x", False),
    ("table-name", False),
    ("1table", False),
    ("", False),
    ("a b", False),
])
def test_is_valid_table_name(name, valid):
    """表名校验：仅允许字母数字下划线，且不能数字开头（防 SQL 注入）"""
    assert edit_data.is_valid_table_name(name) is valid


@pytest.mark.parametrize("size,expected", [
    (0, "0.0 B"),
    (512, "512.0 B"),
    (1023, "1023.0 B"),
    (1024, "1.0 KB"),
    (1024 * 1024, "1.0 MB"),
    (1024 ** 3, "1.0 GB"),
    (1024 ** 4, "1.0 TB"),
])
def test_format_size(size, expected):
    """文件大小格式化的单位边界"""
    assert edit_data.format_size(size) == expected


@pytest.mark.parametrize("filename,expected", [
    ("llmConfig.json", "json"),
    ("doc.md", "markdown"),
    ("todos.db", "sqlite_db"),
    ("llmMemory.db", "sqlite_db"),
    ("chatHistory.db", "encrypted_db"),
    ("mystery.bin", "unknown"),
])
def test_classify_file(filename, expected):
    """文件分类：扩展名 + chatHistory 特判加密"""
    assert edit_data.classify_file(Path(filename)) == expected


@pytest.mark.parametrize("filename,excluded", [
    ("prompts.example.json", True),
    ("data.bak", True),
    ("notes~", True),
    ("llmConfig.json", False),
    ("memory.db", False),
])
def test_should_exclude(filename, excluded):
    """排除模式：*.example.json / *.bak / *~"""
    assert edit_data.should_exclude(Path(filename)) is excluded


# ===========================================================================
# Validator
# ===========================================================================

def test_validate_json_format_valid():
    ok, parsed, err = edit_data.Validator.validate_json_format('{"a": 1}')
    assert ok is True
    assert parsed == {"a": 1}
    assert err is None


def test_validate_json_format_invalid():
    ok, parsed, err = edit_data.Validator.validate_json_format('{not json}')
    assert ok is False
    assert parsed is None
    assert err is not None


def test_validate_required_fields_missing_table():
    ok, err = edit_data.Validator.validate_required_fields({"records": []})
    assert ok is False
    assert "table" in err


def test_validate_required_fields_records_not_list():
    ok, err = edit_data.Validator.validate_required_fields({"table": "todos", "records": {}})
    assert ok is False
    assert "records" in err


def test_validate_required_fields_memory_entries_ok():
    data = {
        "table": "memory_entries",
        "records": [
            {"content": "x", "scope_type": "global", "scope_id": "global"},
        ],
    }
    ok, err = edit_data.Validator.validate_required_fields(data)
    assert ok is True
    assert err is None


def test_validate_required_fields_memory_entries_missing_field():
    data = {
        "table": "memory_entries",
        "records": [
            {"content": "x", "scope_type": "global"},  # 缺 scope_id
        ],
    }
    ok, err = edit_data.Validator.validate_required_fields(data)
    assert ok is False
    assert "scope_id" in err


def test_validate_tags_json_valid():
    data = {"records": [{"tags_json": ["a", "b"]}]}
    ok, err = edit_data.Validator.validate_tags_json(data)
    assert ok is True
    assert err is None


def test_validate_tags_json_not_list():
    data = {"records": [{"tags_json": "notalist"}]}
    ok, err = edit_data.Validator.validate_tags_json(data)
    assert ok is False
    assert "数组" in err


def test_validate_tags_json_non_string_element():
    data = {"records": [{"tags_json": ["ok", 123]}]}
    ok, err = edit_data.Validator.validate_tags_json(data)
    assert ok is False
    assert "字符串" in err


def test_validate_schema_memory_entries_ok():
    """合法 memory_entries 通过 schema 校验（依赖 jsonschema）"""
    if not edit_data.HAS_JSONSCHEMA:
        pytest.skip("jsonschema 未安装")

    data = {
        "table": "memory_entries",
        "records": [
            {"scope_type": "global", "scope_id": "global", "content": "hi"},
        ],
    }
    ok, err = edit_data.Validator.validate_schema(data, "memory_entries")
    assert ok is True
    assert err is None


def test_validate_schema_memory_entries_bad_scope():
    """非法 scope_type 应被 schema 拒绝"""
    if not edit_data.HAS_JSONSCHEMA:
        pytest.skip("jsonschema 未安装")

    data = {
        "table": "memory_entries",
        "records": [
            {"scope_type": "invalid", "scope_id": "global", "content": "hi"},
        ],
    }
    ok, err = edit_data.Validator.validate_schema(data, "memory_entries")
    assert ok is False
    assert err is not None


def test_validate_schema_memory_supports_new_fields_and_priority_zero():
    if not edit_data.HAS_JSONSCHEMA:
        pytest.skip("jsonschema 未安装")

    data = {
        "table": "memory_entries",
        "records": [{
            "scope_type": "session",
            "scope_id": "s1",
            "content": "hi",
            "priority": 0,
            "mode": "pinned",
            "retrieval_hint": {"encrypted": "token"},
        }],
    }
    ok, err = edit_data.Validator.validate_schema(data, "memory_entries")

    assert ok is True
    assert err is None


def test_validate_schema_unknown_table_passes():
    """未定义 schema 的表名直接放行"""
    ok, err = edit_data.Validator.validate_schema({"table": "x"}, "no_such_table")
    assert ok is True


# ===========================================================================
# BackupManager
# ===========================================================================

@pytest.fixture
def backupEnv(tmp_path, monkeypatch):
    """构造一个隔离的项目根 + 备份目录，并 monkeypatch 模块级 PROJECT_ROOT。"""
    monkeypatch.setattr(edit_data, "PROJECT_ROOT", tmp_path)
    backup_dir = tmp_path / "backup"
    mgr = edit_data.BackupManager(backup_dir)
    return tmp_path, backup_dir, mgr


def test_backup_create_and_manifest(backupEnv):
    """create_backup 复制文件、写 manifest、记录 SHA256"""
    root, backup_dir, mgr = backupEnv
    original = root / "data.json"
    original.write_text('{"v": 1}', encoding="utf-8")

    backup_path = mgr.create_backup(original)

    assert backup_path.exists()
    assert backup_path.read_text(encoding="utf-8") == '{"v": 1}'
    # manifest 持久化
    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest["backups"]) == 1
    entry = manifest["backups"][0]
    assert entry["original_path"] == "data.json"
    assert entry["sha256"] == edit_data.calculate_sha256(backup_path)


def test_backup_create_missing_file_raises(backupEnv):
    root, _, mgr = backupEnv
    with pytest.raises(FileNotFoundError):
        mgr.create_backup(root / "nope.json")


def test_backup_list_sorted_and_limited(backupEnv):
    """list_backups 按时间倒序并受 limit 截断"""
    _, _, mgr = backupEnv
    mgr.manifest["backups"] = [
        {"backup_file": "a", "timestamp": "2026-01-01T00:00:00"},
        {"backup_file": "b", "timestamp": "2026-03-01T00:00:00"},
        {"backup_file": "c", "timestamp": "2026-02-01T00:00:00"},
    ]
    result = mgr.list_backups(limit=2)
    assert [b["backup_file"] for b in result] == ["b", "c"]


def test_backup_restore_roundtrip(backupEnv):
    """restore_backup 能把原文件恢复为备份时的内容（BUG-1 已修复：文件名冲突时加序号去重）"""
    root, _, mgr = backupEnv
    original = root / "data.json"
    original.write_text("v1", encoding="utf-8")
    backup_path = mgr.create_backup(original)

    # 改动原文件后恢复
    original.write_text("v2-modified", encoding="utf-8")
    ok = mgr.restore_backup(backup_path.name)

    assert ok is True
    assert original.read_text(encoding="utf-8") == "v1"


class _FixedDatetime:
    """datetime 替身：now() 始终返回同一时刻，用于确定性复现时间戳冲突。"""

    _fixed = _real_datetime(2026, 6, 7, 0, 32, 25, 123456)

    @classmethod
    def now(cls):
        return cls._fixed


def test_backup_same_timestamp_no_overwrite(backupEnv, monkeypatch):
    """
    BUG-1 边界：同一时间戳下连续两次 create_backup。

    即便时间戳完全相同（精度无法区分），两次备份也必须落到不同文件、
    互不覆盖，且 manifest 各记录一条。验证文件名冲突时的序号去重逻辑。
    """
    root, backup_dir, mgr = backupEnv
    monkeypatch.setattr(edit_data, "datetime", _FixedDatetime)

    original = root / "data.json"

    original.write_text("first", encoding="utf-8")
    backup1 = mgr.create_backup(original)

    original.write_text("second", encoding="utf-8")
    backup2 = mgr.create_backup(original)

    # 两次备份是不同的物理文件
    assert backup1 != backup2
    assert backup1.exists() and backup2.exists()
    # 各自内容独立保留，未被覆盖
    assert backup1.read_text(encoding="utf-8") == "first"
    assert backup2.read_text(encoding="utf-8") == "second"
    # manifest 记录两条
    assert len(mgr.manifest["backups"]) == 2


def test_backup_restore_under_timestamp_collision(backupEnv, monkeypatch):
    """
    BUG-1 根因场景：时间戳冲突下的恢复。

    原缺陷是 restore 前的二次备份与首次备份同名互相覆盖，导致恢复出修改后内容。
    强制 now() 恒定后，恢复仍须还原到备份时刻的内容。
    """
    root, _, mgr = backupEnv
    monkeypatch.setattr(edit_data, "datetime", _FixedDatetime)

    original = root / "data.json"
    original.write_text("v1", encoding="utf-8")
    backup_path = mgr.create_backup(original)

    original.write_text("v2-modified", encoding="utf-8")
    ok = mgr.restore_backup(backup_path.name)

    assert ok is True
    assert original.read_text(encoding="utf-8") == "v1"


def test_backup_restore_unknown_entry(backupEnv):
    _, _, mgr = backupEnv
    assert mgr.restore_backup("does_not_exist.json") is False


def test_restore_rejects_traversal_in_manifest(backupEnv):
    """manifest 被篡改成 .. 穿越路径时，restore 必须拒绝写出到项目外。

    original_path 来自 data/ 下无保护的 manifest.json，攻击者可改成
    '../../evil.txt' 让 restore 把备份内容写到项目目录之外。
    """
    root, backup_dir, mgr = backupEnv
    # 准备一个真实备份文件（内容随便写）
    payload = backup_dir / "payload.bak"
    backup_dir.mkdir(parents=True, exist_ok=True)
    payload.write_text("attacker-controlled", encoding="utf-8")

    mgr.manifest["backups"] = [{
        "backup_file": "payload.bak",
        "original_path": "../../evil.txt",
        "sha256": edit_data.calculate_sha256(payload),
        "timestamp": "2026-06-07T00:00:00",
    }]

    outside = root.parent.parent / "evil.txt"
    existed_before = outside.exists()

    ok = mgr.restore_backup("payload.bak")

    assert ok is False
    # 没有在项目外创建文件
    if not existed_before:
        assert not outside.exists()


def test_restore_rejects_absolute_path_in_manifest(backupEnv, tmp_path):
    """manifest original_path 为绝对路径（指向项目外）时，restore 必须拒绝。"""
    root, backup_dir, mgr = backupEnv
    backup_dir.mkdir(parents=True, exist_ok=True)
    payload = backup_dir / "payload.bak"
    payload.write_text("attacker-controlled", encoding="utf-8")

    target = tmp_path.parent / "abs_evil.txt"  # 在项目根之外
    existed_before = target.exists()

    mgr.manifest["backups"] = [{
        "backup_file": "payload.bak",
        "original_path": str(target),
        "sha256": edit_data.calculate_sha256(payload),
        "timestamp": "2026-06-07T00:00:00",
    }]

    ok = mgr.restore_backup("payload.bak")

    assert ok is False
    if not existed_before:
        assert not target.exists()


# ===========================================================================
# DBEditor（单表数据库：memory_entries / todos 的 content 列加密）
# ===========================================================================

@pytest.fixture
def dbeditorKey(tmp_path, monkeypatch):
    """
    为 DBEditor 测试隔离一把加密密钥。

    DBEditor 对 memory_entries / todos 的 content 列加解密时，通过模块级
    KEY_PATH 读取 data/.chatKey。测试里 monkeypatch 到临时密钥，避免依赖
    （或污染）真实的项目密钥。返回对应的 Fernet 实例供断言解密。
    """
    from cryptography.fernet import Fernet

    key = Fernet.generate_key()
    key_path = tmp_path / ".chatKey"
    key_path.write_bytes(key)
    monkeypatch.setattr(edit_data, "KEY_PATH", key_path)
    return Fernet(key)


def _make_single_table_db(path):
    """构造一张明文 content 的 memory_entries 表（模拟历史明文行）。"""
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE memory_entries ("
        "id INTEGER PRIMARY KEY, content TEXT, tags_json TEXT)"
    )
    conn.execute(
        "INSERT INTO memory_entries (id, content, tags_json) VALUES (1, 'first', ?)",
        (json.dumps(["t1", "t2"]),),
    )
    conn.commit()
    conn.close()


def _make_memory_hint_db(path, fernet):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE memory_entries ("
        "id INTEGER PRIMARY KEY, scope_type TEXT, scope_id TEXT, content BLOB, "
        "tags_json TEXT, enabled INTEGER, priority INTEGER, source TEXT, "
        "mode TEXT, retrieval_hint BLOB)"
    )
    contentToken = fernet.encrypt("first".encode("utf-8"))
    hintToken = fernet.encrypt("原检索说明".encode("utf-8"))
    conn.execute(
        "INSERT INTO memory_entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            1, "global", "global", contentToken, json.dumps(["t1"]),
            1, 0, "manual", "contextual", hintToken,
        ),
    )
    conn.commit()
    conn.close()
    return hintToken


def test_dbeditor_export_parses_tags(tmp_path, dbeditorKey):
    """export_to_json 返回单表结构并把 tags_json 解析为 list

    content 为历史明文行：export 解密失败时回退为原文（不影响 tags 解析）。
    使用隔离密钥，避免读取真实项目密钥。
    """
    db = tmp_path / "mem.db"
    _make_single_table_db(db)

    result = edit_data.DBEditor.export_to_json(db)

    assert result["table"] == "memory_entries"
    assert len(result["records"]) == 1
    assert result["records"][0]["tags_json"] == ["t1", "t2"]
    # 明文行解密失败 → 兜底返回原文
    assert result["records"][0]["content"] == "first"


def test_dbeditor_export_keeps_hint_encrypted(tmp_path, dbeditorKey):
    db = tmp_path / "mem.db"
    hintToken = _make_memory_hint_db(db, dbeditorKey)

    result = edit_data.DBEditor.export_to_json(db)

    record = result["records"][0]
    assert record["content"] == "first"
    assert record["retrieval_hint"] == {
        "encrypted": hintToken.decode("ascii"),
    }
    assert "原检索说明" not in json.dumps(result, ensure_ascii=False)


def test_dbeditor_unchanged_hint_wrapper_roundtrips_exact_token(tmp_path, dbeditorKey):
    db = tmp_path / "mem.db"
    hintToken = _make_memory_hint_db(db, dbeditorKey)
    exported = edit_data.DBEditor.export_to_json(db)

    edit_data.DBEditor.import_from_json(db, exported, dry_run=False)

    conn = sqlite3.connect(db)
    rawHint = conn.execute(
        "SELECT retrieval_hint FROM memory_entries WHERE id = 1"
    ).fetchone()[0]
    conn.close()
    assert rawHint == hintToken


def test_dbeditor_content_change_clears_unchanged_exported_hint(tmp_path, dbeditorKey):
    db = tmp_path / "mem.db"
    _make_memory_hint_db(db, dbeditorKey)
    exported = edit_data.DBEditor.export_to_json(db)
    exported["records"][0]["content"] = "updated"

    edit_data.DBEditor.import_from_json(db, exported, dry_run=False)

    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT content, retrieval_hint FROM memory_entries WHERE id = 1"
    ).fetchone()
    conn.close()
    assert dbeditorKey.decrypt(row[0]).decode("utf-8") == "updated"
    assert row[1] is None


def test_dbeditor_tags_change_without_hint_field_clears_hint(tmp_path, dbeditorKey):
    db = tmp_path / "mem.db"
    _make_memory_hint_db(db, dbeditorKey)
    exported = edit_data.DBEditor.export_to_json(db)
    exported["records"][0]["tags_json"] = ["new"]
    exported["records"][0].pop("retrieval_hint")

    edit_data.DBEditor.import_from_json(db, exported, dry_run=False)

    conn = sqlite3.connect(db)
    rawHint = conn.execute(
        "SELECT retrieval_hint FROM memory_entries WHERE id = 1"
    ).fetchone()[0]
    conn.close()
    assert rawHint is None


def test_dbeditor_encrypts_plaintext_hint(tmp_path, dbeditorKey):
    db = tmp_path / "mem.db"
    _make_memory_hint_db(db, dbeditorKey)
    exported = edit_data.DBEditor.export_to_json(db)
    exported["records"][0]["retrieval_hint"] = "plain hint"

    edit_data.DBEditor.import_from_json(db, exported, dry_run=False)

    conn = sqlite3.connect(db)
    rawHint = conn.execute(
        "SELECT retrieval_hint FROM memory_entries WHERE id = 1"
    ).fetchone()[0]
    conn.close()
    assert rawHint != b"plain hint"
    assert dbeditorKey.decrypt(rawHint).decode("utf-8") == "plain hint"


def test_dbeditor_migrates_old_memory_schema_for_new_fields(tmp_path, dbeditorKey):
    """旧版数据库也能接收 mode/hint，并且 hint 仍以密文落库。"""
    db = tmp_path / "mem.db"
    _make_single_table_db(db)
    data = {
        "table": "memory_entries",
        "records": [{
            "id": 1,
            "mode": "pinned",
            "retrieval_hint": "migration hint",
        }],
    }

    edit_data.DBEditor.import_from_json(db, data, dry_run=False)

    conn = sqlite3.connect(db)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(memory_entries)")}
    mode, rawHint = conn.execute(
        "SELECT mode, retrieval_hint FROM memory_entries WHERE id = 1"
    ).fetchone()
    conn.close()
    assert {"mode", "retrieval_hint"} <= columns
    assert mode == "pinned"
    assert dbeditorKey.decrypt(rawHint).decode("utf-8") == "migration hint"


def test_dbeditor_optimization_patch_only_updates_retrieval_metadata(tmp_path, dbeditorKey):
    """优化文件只改变 mode/hint，不覆盖正文、标签，也不删除缺失记录。"""
    db = tmp_path / "mem.db"
    _make_memory_hint_db(db, dbeditorKey)

    conn = sqlite3.connect(db)
    secondContent = dbeditorKey.encrypt(b"second")
    secondHint = dbeditorKey.encrypt(b"second hint")
    conn.execute(
        "INSERT INTO memory_entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            2, "global", "global", secondContent, json.dumps(["keep"]),
            1, 0, "manual", "contextual", secondHint,
        ),
    )
    originalContent = conn.execute(
        "SELECT content FROM memory_entries WHERE id = 1"
    ).fetchone()[0]
    conn.commit()
    conn.close()

    data = {
        "table": "memory_entries",
        "records": [{
            "id": 1,
            "content": "must not replace original content",
            "tags_json": ["must not replace tags"],
            "mode": "pinned",
            "retrieval_hint": "updated hint",
            "_optimization_reason": "metadata-only patch",
        }],
    }

    edit_data.DBEditor.import_from_json(db, data, dry_run=False)

    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT content, tags_json, mode, retrieval_hint FROM memory_entries WHERE id = 1"
    ).fetchone()
    count = conn.execute("SELECT COUNT(*) FROM memory_entries").fetchone()[0]
    conn.close()
    assert row[0] == originalContent
    assert json.loads(row[1]) == ["t1"]
    assert row[2] == "pinned"
    assert dbeditorKey.decrypt(row[3]).decode("utf-8") == "updated hint"
    assert count == 2


def test_dbeditor_export_empty_db_raises(tmp_path):
    """无表数据库导出应报错"""
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()
    with pytest.raises(ValueError):
        edit_data.DBEditor.export_to_json(db)


def test_dbeditor_import_insert_update_delete(tmp_path, dbeditorKey):
    """import_from_json 正确执行新增/更新/删除，且 content 列写入为密文"""
    db = tmp_path / "mem.db"
    _make_single_table_db(db)

    # id=1 改内容(update)，新增 id=null(insert)，原 id=1 保留 → 不删；这里删除靠"现有不在新列表"
    data = {
        "table": "memory_entries",
        "records": [
            {"id": 1, "content": "updated", "tags_json": ["x"]},
            {"id": None, "content": "brand new", "tags_json": []},
        ],
    }
    edit_data.DBEditor.import_from_json(db, data, dry_run=False)

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    raw = [r["content"] for r in conn.execute("SELECT content FROM memory_entries").fetchall()]
    conn.close()
    # content 应为密文（不再是明文），解密后才等于原文
    rows = {dbeditorKey.decrypt(c).decode("utf-8") for c in raw}
    assert "updated" in rows
    assert "brand new" in rows
    assert "first" not in rows  # 已被 update 覆盖


def test_dbeditor_import_delete_missing(tmp_path, dbeditorKey):
    """新 JSON 中不含的现有记录会被删除"""
    db = tmp_path / "mem.db"
    _make_single_table_db(db)

    data = {"table": "memory_entries", "records": []}  # 清空
    edit_data.DBEditor.import_from_json(db, data, dry_run=False)

    conn = sqlite3.connect(db)
    count = conn.execute("SELECT COUNT(*) FROM memory_entries").fetchone()[0]
    conn.close()
    assert count == 0


def test_dbeditor_import_dry_run_no_write(tmp_path, dbeditorKey):
    """dry_run 不应改动数据库，但返回 SQL 列表"""
    db = tmp_path / "mem.db"
    _make_single_table_db(db)

    data = {"table": "memory_entries", "records": []}
    stmts = edit_data.DBEditor.import_from_json(db, data, dry_run=True)

    conn = sqlite3.connect(db)
    count = conn.execute("SELECT COUNT(*) FROM memory_entries").fetchone()[0]
    conn.close()
    assert count == 1  # 未被删除
    assert len(stmts) == 1  # 有一条 DELETE 计划


def test_dbeditor_import_rejects_bad_table_name(tmp_path):
    """非法表名应被拒绝（SQL 注入防护）"""
    db = tmp_path / "mem.db"
    _make_single_table_db(db)
    data = {"table": "mem; DROP TABLE x", "records": []}
    with pytest.raises(ValueError):
        edit_data.DBEditor.import_from_json(db, data)


def test_dbeditor_import_rejects_unknown_column(tmp_path, dbeditorKey):
    """记录里出现 schema 之外的列名应被拒绝（防止恶意 key 注入 SQL）

    列名来自不可信 JSON 且会被直接拼进 INSERT/UPDATE 语句。
    即使表名合法，含未知/构造列名的记录也必须在执行前被挡下。
    """
    db = tmp_path / "mem.db"
    _make_single_table_db(db)
    data = {
        "table": "memory_entries",
        "records": [
            {"id": None, "content": "x", 'evil) VALUES (1)--': "boom"},
        ],
    }
    with pytest.raises(ValueError):
        edit_data.DBEditor.import_from_json(db, data, dry_run=False)

    # 表与原数据未被破坏
    conn = sqlite3.connect(db)
    count = conn.execute("SELECT COUNT(*) FROM memory_entries").fetchone()[0]
    conn.close()
    assert count == 1


def test_dbeditor_import_unknown_column_blocked_even_dry_run(tmp_path, dbeditorKey):
    """dry_run 下同样要拒绝未知列名（校验先于任何 SQL 生成）"""
    db = tmp_path / "mem.db"
    _make_single_table_db(db)
    data = {"table": "memory_entries", "records": [{"id": None, "bogus": 1}]}
    with pytest.raises(ValueError):
        edit_data.DBEditor.import_from_json(db, data, dry_run=True)


# ===========================================================================
# EncryptedDBEditor（加密聊天记录）
# ===========================================================================

def _make_messages_db(path):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE messages ("
        "id INTEGER PRIMARY KEY, chat_id TEXT, direction TEXT, "
        "sender TEXT, content BLOB, timestamp TEXT)"
    )
    conn.commit()
    conn.close()


def test_encrypted_load_key_bad_length(tmp_path):
    """密钥长度非 44 字节应报错"""
    key_path = tmp_path / ".chatKey"
    key_path.write_bytes(b"too short")
    with pytest.raises(ValueError):
        edit_data.EncryptedDBEditor.load_key(key_path)


def test_encrypted_load_key_missing(tmp_path):
    with pytest.raises(FileNotFoundError):
        edit_data.EncryptedDBEditor.load_key(tmp_path / "nope")


def test_encrypted_roundtrip(tmp_path):
    """加密导入后再解密导出，内容应一致"""
    from cryptography.fernet import Fernet

    key_path = tmp_path / ".chatKey"
    key_path.write_bytes(Fernet.generate_key())

    db = tmp_path / "chatHistory.db"
    _make_messages_db(db)

    data = {
        "table": "messages",
        "records": [
            {
                "id": None,
                "chat_id": "100",
                "direction": "in",
                "sender": "alice",
                "content": "你好喵\n第二行",
                "timestamp": "2026-06-06T12:00:00",
            },
        ],
    }
    edit_data.EncryptedDBEditor.import_from_json(db, key_path, data, dry_run=False)

    exported = edit_data.EncryptedDBEditor.export_to_json(db, key_path, limit=0)
    assert len(exported["records"]) == 1
    rec = exported["records"][0]
    assert rec["content"] == "你好喵\n第二行"
    assert rec["chat_id"] == "100"


def test_encrypted_export_chat_id_filter(tmp_path):
    """export 的 chat_id 过滤只返回指定聊天"""
    from cryptography.fernet import Fernet

    key_path = tmp_path / ".chatKey"
    key_path.write_bytes(Fernet.generate_key())
    db = tmp_path / "chatHistory.db"
    _make_messages_db(db)

    data = {
        "table": "messages",
        "records": [
            {"id": None, "chat_id": "100", "direction": "in", "sender": "a",
             "content": "m1", "timestamp": "2026-06-06T12:00:00"},
            {"id": None, "chat_id": "200", "direction": "in", "sender": "b",
             "content": "m2", "timestamp": "2026-06-06T12:01:00"},
        ],
    }
    edit_data.EncryptedDBEditor.import_from_json(db, key_path, data, dry_run=False)

    exported = edit_data.EncryptedDBEditor.export_to_json(db, key_path, chat_id="200", limit=0)
    assert len(exported["records"]) == 1
    assert exported["records"][0]["content"] == "m2"


def test_encrypted_import_dry_run_no_write(tmp_path):
    """加密导入 dry_run 不落库"""
    from cryptography.fernet import Fernet

    key_path = tmp_path / ".chatKey"
    key_path.write_bytes(Fernet.generate_key())
    db = tmp_path / "chatHistory.db"
    _make_messages_db(db)

    data = {
        "table": "messages",
        "records": [
            {"id": None, "chat_id": "1", "direction": "in", "sender": "a",
             "content": "x", "timestamp": "2026-06-06T12:00:00"},
        ],
    }
    edit_data.EncryptedDBEditor.import_from_json(db, key_path, data, dry_run=True)

    conn = sqlite3.connect(db)
    count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    conn.close()
    assert count == 0
