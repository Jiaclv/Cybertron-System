"""带版本的数据库迁移：迁移前自动备份，失败整体回滚，只保留最近几份备份。

- 版本号存在 SQLite 的 user_version 里，和 DDL 在同一个事务里提交或回滚，不需要额外的表；
- MIGRATIONS 从 1 连续编号，新增迁移只追加在末尾，不修改已经发布的迁移，也不在别处写建表语句；
- 一次运行里待执行的迁移放在同一个事务里：任何一步失败，数据库都回到迁移前的结构和版本；
- 迁移函数只拿到 MigrationConnection：它不提供 executescript，交出的游标带不回裸连接，事务控制语句会被拒绝，提交和回滚由这里负责。
  迁移函数如果仍然设法结束了事务，报错会写明无法确认数据库回到了迁移前，不会谎称已经回滚。

命令行（项目根目录）：python -m server.migrations status | migrate | backups [--db 路径]
"""
from __future__ import annotations

import argparse
import filecmp
import json
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence

from .db import DOCUMENT_COLUMNS, REQUIREMENT_COLUMNS, SCHEMA, _ensure_columns, connect, database_path

DEFAULT_BACKUP_KEEP = 5
BACKUP_KEEP_VARIABLE = 'CYBERTRON_BACKUP_KEEP'
BACKUP_DIRECTORY = 'backups'
# 备份先写到以 .partial 结尾的临时文件，校验通过后才改成正式文件名：复制途中进程被结束，留下的只是一份不会被当成备份的半截文件。
PARTIAL_SUFFIX = '.partial'
# 复制不会进行这么久。这么久以前留下的 .partial 只可能是进程被结束时留下的，下一次备份之前清掉。
STALE_PARTIAL_SECONDS = 3600
# Windows 上刚写完的文件可能正被别的程序读着（例如杀毒软件扫描新文件），紧接着改名会暂时失败：稍等重试几次。
RENAME_ATTEMPTS = 5
RENAME_RETRY_SECONDS = 0.2
_BACKUP_NAME = re.compile(r'^(\d{8}T\d{6}_\d{6}Z)\.v(\d+)\.db$')
_PARTIAL_NAME = re.compile(r'^\d{8}T\d{6}_\d{6}Z\.partial(?:-journal|-wal|-shm)?$')
_TRANSACTION_CONTROL = re.compile(r'^\s*(?:--[^\n]*\n\s*|/\*.*?\*/\s*)*(?:BEGIN|COMMIT|END|ROLLBACK|SAVEPOINT|RELEASE)\b', re.I | re.S)
# sqlite3.Connection 在 Python 3.12 是不可变类型，测试没法直接替换它的 backup()；从这里调用，测试替换这个别名来模拟备份失败。
_copy_pages = sqlite3.Connection.backup


class MigrationError(RuntimeError):
    """迁移没能完成。消息是给使用者看的说明：数据库没有被改动或已经回到迁移前的状态；无法确认这一点时消息里会写明。"""


class MigrationCursor:
    """迁移函数拿到的游标：只能读结果。connection、execute 这些属性会绕回裸连接或跳过检查，所以不带。"""

    __slots__ = ('_cursor',)
    _HIDDEN = frozenset({'connection', 'execute', 'executemany', 'executescript'})

    def __init__(self, cursor: sqlite3.Cursor) -> None:
        self._cursor = cursor

    def __getattr__(self, name: str):
        if name in self._HIDDEN:
            raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")
        return getattr(self._cursor, name)

    def __enter__(self) -> MigrationCursor:
        return self

    def __exit__(self, *exc_info) -> None:
        self._cursor.close()

    def __iter__(self):
        return iter(self._cursor)

    def __next__(self):
        return next(self._cursor)

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchmany(self, size=None):
        return self._cursor.fetchmany(size)

    def fetchall(self):
        return self._cursor.fetchall()


class MigrationConnection:
    """迁移函数拿到的连接：只能执行语句、读结果。

    executescript 会先提交挂起的事务，所以不提供；返回的游标带不回裸连接；BEGIN / COMMIT / ROLLBACK 这类事务控制语句直接拒绝；
    每条语句执行前后事务都还在（事务一旦被私下结束，后面的语句在执行之前就被拦下）。提交和回滚由迁移器负责。
    """

    __slots__ = ('_conn',)

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def execute(self, sql: str, parameters: Sequence = ()) -> MigrationCursor:
        self._refuse_transaction_control(sql)
        self._require_transaction()
        cursor = MigrationCursor(self._conn.execute(sql, parameters))
        self._require_transaction()
        return cursor

    def executemany(self, sql: str, parameters: Iterable[Sequence]) -> MigrationCursor:
        self._refuse_transaction_control(sql)
        self._require_transaction()
        cursor = MigrationCursor(self._conn.executemany(sql, parameters))
        self._require_transaction()
        return cursor

    def _refuse_transaction_control(self, sql: str) -> None:
        if _TRANSACTION_CONTROL.match(sql):
            raise MigrationError('迁移函数不能自己开始、提交或回滚事务：事务由迁移器负责')

    def _require_transaction(self) -> None:
        if not self._conn.in_transaction:  # 事务已经被私下结束：后面的每条语句都会直接落库，执行前后各查一次，尽量一条都不放过去
            raise MigrationError('迁移函数结束了事务，已经停止执行后面的语句')


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    apply: Callable[[MigrationConnection], None]


def _baseline(conn: MigrationConnection) -> None:
    """基线：现有全部建表语句，加上 documents、requirements 两张表的补列。对全新库和旧库都幂等。"""
    for statement in SCHEMA:
        conn.execute(statement)
    _ensure_columns(conn, 'documents', DOCUMENT_COLUMNS)
    _ensure_columns(conn, 'requirements', REQUIREMENT_COLUMNS)


def _analysis_jobs(conn: MigrationConnection) -> None:
    """持久化分析任务：任务表、逐次模型调用记录，抽取运行多一列指向发起它的任务（旧运行为 NULL）。"""
    statements = (
        """CREATE TABLE analysis_jobs (
            id TEXT PRIMARY KEY,
            job_type TEXT NOT NULL,
            document_id TEXT REFERENCES documents(id) ON DELETE CASCADE,
            requirement_id TEXT REFERENCES requirements(id) ON DELETE CASCADE,
            mode TEXT NOT NULL,
            status TEXT NOT NULL,
            stage TEXT,
            attempt INTEGER NOT NULL DEFAULT 0,
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            error_code TEXT,
            error TEXT,
            units_total INTEGER NOT NULL DEFAULT 0,
            units_done INTEGER NOT NULL DEFAULT 0,
            llm_calls INTEGER NOT NULL DEFAULT 0,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            input_hash TEXT NOT NULL,
            provider TEXT,
            model TEXT,
            prompt_version TEXT,
            reasoning_effort TEXT,
            result_json TEXT NOT NULL DEFAULT '{}',
            retry_of_job_id TEXT,
            run_id TEXT,
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT
        )""",
        "CREATE INDEX idx_jobs_document ON analysis_jobs(document_id, created_at)",
        "CREATE INDEX idx_jobs_queue ON analysis_jobs(status, job_type, created_at)",
        """CREATE TABLE analysis_runs (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES analysis_jobs(id) ON DELETE CASCADE,
            stage TEXT NOT NULL,
            unit_index INTEGER NOT NULL,
            block_ids_json TEXT NOT NULL DEFAULT '[]',
            input_hash TEXT NOT NULL,
            provider TEXT,
            model TEXT,
            prompt_version TEXT,
            taxonomy_version TEXT,
            reasoning_effort TEXT,
            output_text TEXT,
            validation_status TEXT NOT NULL,
            accepted INTEGER NOT NULL DEFAULT 0,
            rejected INTEGER NOT NULL DEFAULT 0,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            elapsed_ms INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            created_at TEXT NOT NULL
        )""",
        "CREATE INDEX idx_analysis_runs_job ON analysis_runs(job_id, unit_index)",
        "ALTER TABLE extraction_runs ADD COLUMN job_id TEXT",
        "CREATE UNIQUE INDEX idx_extraction_runs_job ON extraction_runs(job_id) WHERE job_id IS NOT NULL",
    )
    for statement in statements:
        conn.execute(statement)


def _candidate_fields(conn: MigrationConnection) -> None:
    """候选的结构化字段：参数、标准引用、不确定原因，建议行上人工的决定，需求上"人工改过候选"的标记，
    以及每次单元调用的上下文摘要（标题路径、承接上文的块 ID 和字数）。confidence 列保留，不清空历史值。

    列的添加顺序决定两张候选表行尾新列的顺序（迁移测试按它比对）。
    """
    statements = (
        "ALTER TABLE requirement_suggestions ADD COLUMN parameters_json TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE requirement_suggestions ADD COLUMN standards_json TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE requirement_suggestions ADD COLUMN uncertainty_reason TEXT",
        "ALTER TABLE requirement_suggestions ADD COLUMN decision TEXT NOT NULL DEFAULT 'pending'",
        "ALTER TABLE requirement_suggestions ADD COLUMN decided_at TEXT",
        "ALTER TABLE requirements ADD COLUMN parameters_json TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE requirements ADD COLUMN standards_json TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE requirements ADD COLUMN uncertainty_reason TEXT",
        "ALTER TABLE requirements ADD COLUMN human_edited INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE analysis_runs ADD COLUMN context_json TEXT",
    )
    for statement in statements:
        conn.execute(statement)
    # 回填建议行的决定：按关联需求此刻的工作流状态（评审中、已批准的记接受，已驳回的记驳回，其余保持待定）。
    # 迁移时所有行的决定都还是默认的待定，这是它们第一次有决定，所以不另记时间；被校验门拒收的行没有关联需求，不会改到。
    conn.execute(
        "UPDATE requirement_suggestions SET decision = CASE "
        "WHEN (SELECT workflow_state FROM requirements WHERE requirements.id = requirement_suggestions.requirement_id) IN ('approved', 'in_review') THEN 'accepted' "
        "WHEN (SELECT workflow_state FROM requirements WHERE requirements.id = requirement_suggestions.requirement_id) = 'rejected' THEN 'rejected' "
        "ELSE decision END "
        "WHERE requirement_id IS NOT NULL AND validation_status = 'accepted' AND decision = 'pending'"
    )


def _evidence_compliance(conn: MigrationConnection) -> None:
    """证据模型与符合性建议：证据条目及其全文索引、向量，符合性建议；需求多一列批准时间，任务多一列任务输入。

    evidence_fts 是 FTS5 虚拟表，会带出 _config、_content、_data、_docsize、_idx 五张影子表。
    approved_at 不回填：旧的已批准需求保持 NULL，它们没有批准日期，不能作为日期敏感类别的证据。
    """
    statements = (
        """CREATE TABLE evidence_items (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            source_ref TEXT NOT NULL,
            scope_json TEXT NOT NULL DEFAULT '{}',
            valid_from TEXT,
            valid_until TEXT,
            version TEXT NOT NULL DEFAULT '1',
            revoked_at TEXT,
            revoke_reason TEXT,
            created_at TEXT NOT NULL
        )""",
        "CREATE VIRTUAL TABLE evidence_fts USING fts5(evidence_id UNINDEXED, content, tokenize='unicode61')",
        """CREATE TABLE evidence_embeddings (
            evidence_id TEXT PRIMARY KEY REFERENCES evidence_items(id) ON DELETE CASCADE,
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            dimension INTEGER NOT NULL,
            vector BLOB NOT NULL
        )""",
        """CREATE TABLE compliance_suggestions (
            id TEXT PRIMARY KEY,
            requirement_id TEXT NOT NULL REFERENCES requirements(id) ON DELETE CASCADE,
            job_id TEXT REFERENCES analysis_jobs(id) ON DELETE SET NULL,
            status TEXT NOT NULL,
            validation_status TEXT NOT NULL,
            validation_errors_json TEXT NOT NULL DEFAULT '[]',
            evidence_links_json TEXT NOT NULL DEFAULT '[]',
            assumptions_json TEXT NOT NULL DEFAULT '[]',
            deviation TEXT NOT NULL DEFAULT '',
            clarifications_json TEXT NOT NULL DEFAULT '[]',
            reason_summary TEXT NOT NULL DEFAULT '',
            retrieval_snapshot_json TEXT NOT NULL,
            rerank_status TEXT NOT NULL DEFAULT 'skipped',
            model TEXT,
            prompt_version TEXT,
            reasoning_effort TEXT,
            decision TEXT NOT NULL DEFAULT 'pending',
            decision_note TEXT NOT NULL DEFAULT '',
            decided_at TEXT,
            invalidated_at TEXT,
            invalid_reason TEXT,
            created_at TEXT NOT NULL
        )""",
        "CREATE INDEX idx_compliance_suggestions_requirement ON compliance_suggestions(requirement_id, created_at)",
        "ALTER TABLE requirements ADD COLUMN approved_at TEXT",
        "ALTER TABLE analysis_jobs ADD COLUMN input_json TEXT NOT NULL DEFAULT '{}'",
    )
    for statement in statements:
        conn.execute(statement)


# 以后新增表或列只在末尾追加 Migration，不改已经发布的迁移。
MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, 'baseline', _baseline), Migration(2, 'analysis_jobs', _analysis_jobs), Migration(3, 'candidate_fields', _candidate_fields),
    Migration(4, 'evidence_compliance', _evidence_compliance),
)


def _check_registry(migrations: Sequence[Migration]) -> None:
    if not migrations or [item.version for item in migrations] != list(range(1, len(migrations) + 1)) or len({item.name for item in migrations}) != len(migrations):
        raise RuntimeError('迁移清单的版本号必须是从 1 开始的连续整数，名称不能重复')


def current_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute('PRAGMA user_version').fetchone()[0])


def backup_keep() -> int:
    raw = os.getenv(BACKUP_KEEP_VARIABLE, '').strip()
    if not raw:
        return DEFAULT_BACKUP_KEEP
    if not raw.isdecimal() or int(raw) < 1:
        raise MigrationError(f'{BACKUP_KEEP_VARIABLE} 取值无效：{raw}（应为不小于 1 的整数）')
    return int(raw)


def _backups_of(path: Path) -> list[tuple[str, int, Path]]:
    """某个数据库的迁移前备份（时间戳, 迁移前版本, 路径），最新的在前。只按文件名认，不打开任何文件。"""
    directory, prefix = path.parent / BACKUP_DIRECTORY, f'{path.name}.'
    found: list[tuple[str, int, Path]] = []
    if directory.is_dir():
        for item in directory.iterdir():
            match = _BACKUP_NAME.match(item.name[len(prefix):]) if item.is_file() and item.name.startswith(prefix) else None
            if match:
                found.append((match.group(1), int(match.group(2)), item))
    return sorted(found, reverse=True)


def list_backups(path: Path | None = None) -> list[dict]:
    """某个数据库的迁移前备份，最新的在前。只读：不创建目录，也不打开任何数据库。"""
    path = Path(path) if path is not None else database_path()
    return [
        {'path': str(item), 'version': version, 'created_at': datetime.strptime(stamp, '%Y%m%dT%H%M%S_%fZ').replace(tzinfo=timezone.utc).isoformat(), 'size': item.stat().st_size}
        for stamp, version, item in _backups_of(path)
    ]


def _partial_files(path: Path) -> list[Path]:
    """某个数据库没复制完的备份临时文件（含 SQLite 可能留下的 -journal 等）。只按文件名认。"""
    directory, prefix = path.parent / BACKUP_DIRECTORY, f'{path.name}.'
    if not directory.is_dir():
        return []
    return [item for item in sorted(directory.iterdir()) if item.is_file() and item.name.startswith(prefix) and _PARTIAL_NAME.match(item.name[len(prefix):])]


def _discard_stale_partials(path: Path) -> list[str]:
    """清掉进程被结束时留下的 .partial。正在进行的复制不会比 STALE_PARTIAL_SECONDS 更久，更久以前的只可能是没人再写的半截文件。"""
    warnings = []
    for item in _partial_files(path):
        try:
            info = item.stat()
            born = getattr(info, 'st_birthtime', None)  # 创建时间就是开始复制的时刻；没有这个属性的平台退回 st_ctime（写入时会更新）
            if born is None:
                born = info.st_ctime
            if time.time() - born > STALE_PARTIAL_SECONDS:
                item.unlink(missing_ok=True)
        except OSError as exc:
            warnings.append(f'清理没复制完的备份文件失败 {item.name}：{type(exc).__name__}: {exc}')
    return warnings


def _backup_failed(exc: BaseException, leftovers: Sequence[Path] = ()) -> MigrationError:
    message = f'备份失败，未执行迁移：{type(exc).__name__}: {exc}'
    if leftovers:
        message += f'；没能删掉的临时文件（不是备份，可以直接删除）：{"、".join(item.name for item in leftovers)}'
    return MigrationError(message)


def _unlink_all(paths: Iterable[Path]) -> list[Path]:
    """逐个删除，返回删不掉的那些。"""
    left: list[Path] = []
    for item in paths:
        try:
            item.unlink(missing_ok=True)
        except OSError:
            left.append(item)
    return left


def _publish(partial_path: Path, target_path: Path) -> None:
    """把校验通过的副本改成正式文件名。文件暂时被别的程序占着（Windows 上常见于刚写完的文件）时稍等重试，一直不行才报错。"""
    for attempt in range(1, RENAME_ATTEMPTS + 1):
        try:
            os.replace(partial_path, target_path)
            return
        except PermissionError:
            if attempt == RENAME_ATTEMPTS:
                raise
            time.sleep(RENAME_RETRY_SECONDS)


def _backup(conn: sqlite3.Connection, path: Path) -> Path:
    """迁移前备份整库（SQLite 在线备份接口，WAL 模式下也是一致的副本）。

    - 先写到 .partial 文件，quick_check 通过后才改成正式文件名：复制途中进程被结束，留下的只是不会被当成备份的半截文件；
    - 正式文件名里的版本号取自副本里实际读到的 user_version：备份不在锁里，复制之前另一个实例可能已经提交了迁移，
      备份前读到的版本号不一定是副本的版本；
    - 任何一步出错都以 MigrationError 报告，并删掉这次生成的临时文件；删不掉的在报错里点名。
    """
    directory = path.parent / BACKUP_DIRECTORY
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ')
    partial_path = directory / f'{path.name}.{stamp}{PARTIAL_SUFFIX}'
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:  # 例如 backups 这个位置被一个普通文件占着：还没有生成任何东西，那个文件也不能动
        raise _backup_failed(exc) from exc
    try:
        target = sqlite3.connect(partial_path)
        try:
            _copy_pages(conn, target)
            check = target.execute('PRAGMA quick_check').fetchone()[0]
            if check != 'ok':
                raise sqlite3.DatabaseError(f'备份副本校验未通过：{check}')
            version = int(target.execute('PRAGMA user_version').fetchone()[0])
        finally:
            target.close()
        target_path = directory / f'{path.name}.{stamp}.v{version}.db'
        if target_path.exists():  # 时间戳撞名：宁可失败，也不覆盖，更不能把已有的那份备份删掉
            raise FileExistsError(f'备份文件已存在：{target_path}')
        _publish(partial_path, target_path)
    except BaseException as exc:  # 包括 KeyboardInterrupt：复制被打断时同样不能留下半截文件
        sidecars = (partial_path, Path(f'{partial_path}-journal'), Path(f'{partial_path}-wal'), Path(f'{partial_path}-shm'))
        leftovers = [item for item in _unlink_all(sidecars) if item.exists()]  # 报错里只点名确实还留在磁盘上的
        if isinstance(exc, (sqlite3.Error, OSError)):
            raise _backup_failed(exc, leftovers) from exc
        raise
    return target_path


def _discard_identical_copies(path: Path, newest: Path) -> list[str]:
    """去掉与 newest 逐字节相同的旧备份，只留最新这一份。

    迁移反复失败、或者迁移做到一半进程被结束，会一次次留下内容相同的迁移前备份。按份数清理要等迁移成功（见 _prune），
    所以这里不按份数、只认内容：内容不同的旧备份一个都不动。删不掉的记成警告。
    """
    warnings = []
    for _, _, older in _backups_of(path):
        if older == newest:
            continue
        try:
            if older.stat().st_size == newest.stat().st_size and filecmp.cmp(older, newest, shallow=False):
                older.unlink(missing_ok=True)
        except OSError as exc:
            warnings.append(f'清理内容相同的旧备份失败 {older.name}：{type(exc).__name__}: {exc}')
    return warnings


def _prune(path: Path, keep: int) -> list[str]:
    """只保留最近 keep 份备份。删不掉的记成警告：迁移已经成功，不能因为清理失败报错。"""
    warnings = []
    for _, _, stale in _backups_of(path)[keep:]:
        try:
            stale.unlink(missing_ok=True)
        except OSError as exc:
            warnings.append(f'清理旧备份失败 {stale.name}：{type(exc).__name__}: {exc}')
    return warnings


def _apply_all(conn: sqlite3.Connection, migrations: Sequence[Migration], backup: Path | None = None) -> list[str]:
    """待执行的迁移放进同一个事务：全部成功才提交，任何一步失败都回到迁移前。返回真正执行的迁移名称。

    backup 是这次迁移前的备份；迁移自己把事务结束掉、回滚无从谈起时，报错里指向它。
    """
    conn.execute('BEGIN IMMEDIATE')
    version, failing = None, None
    try:
        version = current_version(conn)  # 拿到写锁之后再读一次：别的进程可能刚刚执行过其中一部分
        pending = [item for item in migrations if item.version > version]
        for failing in pending:
            failing.apply(MigrationConnection(conn))
        if not conn.in_transaction:  # 迁移自己结束了事务又正常返回：它的改动已经落库而版本号还没写，不能当作成功
            raise MigrationError('迁移函数结束了事务')
        if pending:
            conn.execute(f'PRAGMA user_version = {int(pending[-1].version)}')  # PRAGMA 不接受绑定参数
            conn.commit()
        else:
            conn.rollback()
    except Exception as exc:
        ended = version is not None and not conn.in_transaction  # 失败时事务已经不在了：不能报「已回到迁移前」
        conn.rollback()
        where = f'迁移 {failing.version}（{failing.name}）' if failing else '读取数据库版本'
        if version is None:
            state = '数据库没有被改动'
        elif ended:
            state = f'无法确认数据库已回到版本 {version}（失败时事务已经被结束）' + (f'，请用迁移前备份恢复：{backup}' if backup is not None else '，请先检查数据库')
        else:
            state = f'数据库已回到版本 {version}'
        raise MigrationError(f'{where}失败，{state}：{type(exc).__name__}: {exc}') from exc
    except BaseException:
        conn.rollback()
        raise
    return [item.name for item in pending]


def migrate(path: Path | None = None, migrations: Sequence[Migration] | None = None) -> dict:
    """把数据库迁移到最新版本，返回 {from_version, to_version, applied, backup_path, warnings}。

    已是最新版本时什么都不做；数据库比程序新时明确报错；旧库先备份再迁移，全新库（还没有任何表）不备份。
    from_version 是拿到写锁时读到的版本：备份前读到的那个不算，两个实例并发启动时另一个可能已经先提交过。
    """
    migrations = MIGRATIONS if migrations is None else migrations  # 不能写成默认参数：测试会替换模块里的 MIGRATIONS
    _check_registry(migrations)
    keep = backup_keep()  # 写错就明确报错，哪怕这次没有待执行的迁移；也在打开数据库、改动任何东西之前
    path = Path(path) if path is not None else database_path()
    conn = None
    try:
        conn = connect(path)
        version, latest = current_version(conn), migrations[-1].version
        if version > latest:  # 必须先于「没有待执行的迁移」判断：更新的库里待执行列表也是空的
            raise MigrationError(f'数据库 {path} 的版本 {version} 比程序支持的最新版本 {latest} 更新：请换用更新版本的程序，或用迁移前备份恢复后再启动')
        if version == latest:
            return {'from_version': version, 'to_version': version, 'applied': [], 'backup_path': None, 'warnings': []}
        has_tables = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' LIMIT 1").fetchone() is not None
        backup_path, warnings = None, []
        if has_tables:
            warnings += _discard_stale_partials(path)
            backup_path = _backup(conn, path)
            warnings += _discard_identical_copies(path, backup_path)
        applied = _apply_all(conn, migrations, backup_path)
        if backup_path is not None:
            warnings += _prune(path, keep)
        to_version = current_version(conn)
        # 待执行的迁移是清单末尾连续的一段，所以拿到写锁时的版本 = 最终版本 - 执行了的个数。
        return {'from_version': to_version - len(applied), 'to_version': to_version, 'applied': applied, 'backup_path': backup_path, 'warnings': warnings}
    except MigrationError:
        raise
    except sqlite3.Error as exc:
        raise MigrationError(f'无法读取数据库 {path}：{type(exc).__name__}: {exc}') from exc
    finally:
        if conn is not None:
            conn.close()


def status(path: Path | None = None) -> dict:
    """只读：当前版本和待执行的迁移。文件不存在时不创建它；不改日志模式，不建备份。"""
    path = (Path(path) if path is not None else database_path()).resolve()
    info = {'database': str(path), 'exists': path.is_file(), 'version': None, 'latest': MIGRATIONS[-1].version, 'pending': []}
    if not info['exists']:
        return info
    conn = sqlite3.connect(path)
    try:
        info['version'] = current_version(conn)
    finally:
        conn.close()
    info['pending'] = [{'version': item.version, 'name': item.name} for item in MIGRATIONS if item.version > info['version']]
    return info


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--db', help='数据库文件路径；不写时用 CYBERTRON_DB_PATH，再没有就是 server/data/cybertron.db')
    parser = argparse.ArgumentParser(prog='python -m server.migrations', description='数据库迁移：查看版本、执行迁移、列出备份')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('status', parents=[common], help='当前版本和待执行的迁移')
    commands.add_parser('migrate', parents=[common], help='执行待执行的迁移（迁移前自动备份）')
    commands.add_parser('backups', parents=[common], help='迁移前备份，最新的在前')
    args = parser.parse_args(argv)
    from .embeddings import load_env_file

    load_env_file()  # 和服务启动读同一份配置：.env 里的 CYBERTRON_BACKUP_KEEP 对命令行同样生效
    path = Path(args.db).resolve() if args.db else database_path()
    try:
        if args.command == 'status':
            payload = status(path)
        elif args.command == 'migrate':
            result = migrate(path)
            payload = {'database': str(path), **result, 'backup_path': str(result['backup_path']) if result['backup_path'] is not None else None}
        else:
            payload = {'database': str(path), 'backup_dir': str(path.parent / BACKUP_DIRECTORY), 'backups': list_backups(path)}
    except (MigrationError, sqlite3.Error) as exc:
        print(f'失败：{exc}', file=sys.stderr)
        return 1
    print(json.dumps(payload))  # 默认 ensure_ascii，纯 ASCII，任何终端编码下都能解析
    return 0


if __name__ == '__main__':
    sys.exit(main())
