# 受管只读记录目录

MEMO-41 提供本机入口 `python -X utf8 -m memory_core.managed_catalog`。它在访问来源前核对本机运行身份、完整 scope、一次性请求 ID 和 scope 凭据。成功响应中每条记录只含 `raw_id`、`timestamp`（Unix 秒）和 `source_kind`，按时间倒序、同时间按 ID 排序。缺少来源类型的旧记录标为 `unknown`。

## 受管部署前提

- 管理员指定专用无写权限账户，将 Windows SID（`whoami /user`）或 POSIX 有效 UID（`uid:<数字>`）写入登记。给此账户目录遍历权和索引、现有 `-wal`、`-shm` 的读取权。核对索引和旁文件的写入、删除、替换权限以及目录的建文件权限均被拒绝。权限在每次旁文件轮换后仍须生效。账户不获得原文归档、其他 scope 索引或生产写权限。
- 来源是本机独立的单 scope 元数据 SQLite 索引。管理员须核对发布内容和库边界。共享业务库的 SQLite 页面可能含其他 scope 或原文，因此该库不能登记为此入口的来源。索引发布由获授权的来源管理侧负责，此入口只消费已发布索引。MEMO-28 的实际 scope 标识由管理员在本机登记。
- WAL 模式要求现有且可读、可用于当前索引的 `-wal` 和 `-shm`。入口使用 SQLite `mode=ro`，缺失旁文件时报错。管理员须在授权查询前，用相同服务身份在现场核对有效 ACL、目录遍历和活动旁文件。SQLite 需支持只读 WAL。 [SQLite 只读 WAL](https://sqlite.org/wal.html#read_only_databases)
- 受管启动器固定可执行环境、参数与环境变量。仅获准成员可交付标准输入并接收结果。标准输出是本机抽查名单材料，禁止写入服务日志、共享目录或工单。错误响应只含状态和请求 ID。

## 来源索引契约

在独立索引中，发布侧仅写入已绑定 scope 的目录元数据。按现有归档索引的完整 `scope` 和 `session` 匹配，排除已退役及冲突记录。字段取自 `memory_pipeline_raw` 的 `raw_id`、`ts` 和 `source_tags.ingest_source_kind`，无需访问归档。只发布枚举 `direct`、`forward`、`quote`、`unknown`，无来源标签时可留空。 `scope` 使用 `memory_core.memory_evidence.scope_key` 的规范字符串。发布侧须保证主库和旁文件始终仅含该 scope 元数据。

```sql
CREATE TABLE record_catalog (
    scope TEXT NOT NULL,
    raw_id TEXT NOT NULL,
    ts REAL NOT NULL,
    source_kind TEXT,
    PRIMARY KEY (scope, raw_id)
);
CREATE INDEX record_catalog_scope_time
    ON record_catalog(scope COLLATE BINARY, ts DESC, raw_id, source_kind);
```

下列查询定义了来源管理侧可发布的列和行。用登记的完整 scope 绑定 `:scope`，以同一 scope 的 `raw_session` 绑定 `:session`，并以 `memory_evidence.RETIRED_RAW` 绑定 `:retired`。发布侧将结果写入上面的独立索引，并将未识别的来源标签归为 `unknown`。

```sql
SELECT raw.scope, raw.raw_id, raw.ts,
       CASE WHEN json_valid(raw.source_tags)
            THEN json_extract(raw.source_tags, '$.ingest_source_kind')
       END AS source_kind
FROM memory_pipeline_raw AS raw
WHERE raw.scope = :scope AND raw.session = :session AND raw.processed != :retired
  AND NOT EXISTS (
      SELECT 1 FROM memory_pipeline_conflicts AS conflict WHERE conflict.raw_id = raw.raw_id
  );
```

## 本机登记与调用

`MEMORY_CATALOG_CONTROL_DIR` 指向与来源分离的本机管控目录，内含管理员只读登记 `registration.json` 和预建的可写 `audit` 子目录。账户只需在 `audit` 内写入。 `MEMORY_SCOPE_CREDENTIALS_FILE` 指向管理员控制的 scope 鉴权文件，`MEMORY_CATALOG_SCOPE_CREDENTIAL` 由启动器注入。下例使用合成 scope，UUID 由管理员为获准的查询随机生成。

```json
{
  "version": 1,
  "runtime_identity": "S-1-5-21-1000-1001-1002-1003",
  "source_index": "C:/synthetic-catalog/records.sqlite3",
  "request_id": "1335a246-3661-4764-854c-d33f95bd9a71",
  "source_scope": {"bot_id": "111", "persona": "synthetic-owner", "conv_key": "private:222"}
}
```

标准输入 JSON 只含登记中的 `request_id` 和 `source_scope`。PowerShell 调用示例。

```powershell
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Get-Content -Raw -Encoding UTF8 ./request.json | python -X utf8 -m memory_core.managed_catalog
```

退出码 0 表示成功，退出码 1 表示拒绝或失败。授权在接触来源前由独立账本原子占用。同一请求 ID 并发或重试时最多进入一次来源查询。若查询失败或进程中断，由管理员核对账本后决定是否签发新 ID。

## 审计与合成复跑

在 `audit/catalog.sqlite3` 的 `catalog_audit` 表中按 `request_id` 对账。每次调用登记 UTC 时间、scope 校验结果、状态、目录查询次数、结果条数和原文读取次数。目录查询次数在提交 SELECT 前登记，进程中断时 `started` 行标识结果未确认。源连接或旁文件校验失败时次数为 0。原文读取次数始终为 0。账本不可用时入口关闭。

在仓库的 `memory-core` 目录运行。专项使用临时合成索引、凭据、归档哨兵及独立账本。Windows 用 `icacls` 验证文件和目录有效拒写，POSIX 上以普通用户运行可验证同样的边界。

```powershell
python -m unittest discover -s tests -p "test_managed_catalog.py" -v
```
