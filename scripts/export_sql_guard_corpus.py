"""导出 dm-sql-parser 语料快照到仓库 A（checklist §3）。

语料来源是 dm-sql-parser 仓库的测试用例（tests/sql/ 下 98 个文件）与入库基线
（tests/sql_baseline.jsonl）。扫描与连接口径沿用该仓库
scripts/sql_tests/check_sql_baseline.py：递归收集 *.jsonl/*.json，跳过 fuzz/keywords
与文件名含 fuzz 的文件，跳过空行、非法 JSON 行与空 SQL 用例；用例按
(file, line) 连接基线（file 为相对该仓库根的 POSIX 路径，line 为 1 起物理行号），
sql_sha1 为 SQL 原文 sha1 十六进制前 12 位。

快照全量入库、不抽样不裁剪（spec「测试接缝」语料来源）；导出前逐条核对
sql_sha1，发现不一致立即失败——语料约定只能追加，已有行被改动属于异常。
本脚本只读取来源仓库的测试用例与基线数据，不 import 其任何代码；导出的
快照不做手工编辑，依赖升级时用本脚本重新导出。

用法：
    uv run python scripts/export_sql_guard_corpus.py --source-repo <dm-sql-parser 仓库根>
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import sys
from datetime import date
from pathlib import Path

# sql_sha1 取 sha1 十六进制前 12 位（与 dm-sql-parser 基线口径一致：
# scripts/sql_tests/check_sql_baseline.py 的 SQL_SHA1_PREFIX_LEN）
SQL_SHA1_PREFIX_LEN = 12

# 不入基线的语料口径：目录段（小写）为 fuzz/keywords，或文件名（小写）含 fuzz。
# 与 check_sql_baseline.py 的 SKIP_DIR_SEGMENTS / FUZZ_FILENAME_SUBSTRING 保持一致，
# 两侧规则改动必须同步。
SKIP_DIR_SEGMENTS = frozenset({"fuzz", "keywords"})
FUZZ_FILENAME_SUBSTRING = "fuzz"

# 基线文件名：扫描语料时按名跳过，避免基线自身被当作语料
BASELINE_FILENAME = "sql_baseline.jsonl"

# 支持的语料文件后缀（与 check_sql_baseline.py 的 iter_corpus_files 一致）
CORPUS_SUFFIXES = (".jsonl", ".json")

# 快照与元数据的文件名（spec「测试接缝」语料来源）
SNAPSHOT_FILENAME = "dmparser_sql_cases.jsonl"
META_FILENAME = "dmparser_sql_cases.meta.json"

# meta 里的来源仓库标识：只记仓库归属，不记本机路径（快照是入库文件）
SOURCE_REPO_ID = "dmpr-opensource/dm-sql-parser"


def sql_sha1(sql: str) -> str:
    """SQL 原文的 sha1 十六进制前 12 位；按原文计算，不做 strip。"""
    return hashlib.sha1(sql.encode("utf-8")).hexdigest()[:SQL_SHA1_PREFIX_LEN]


def case_sql(case: object) -> str:
    """提取用例 SQL：dict 取 sql/SQL 键，其它类型 str()（与官方口径一致）。"""
    if isinstance(case, dict):
        sql = case.get("sql", case.get("SQL", ""))
        if sql is None:
            return ""
        return sql if isinstance(sql, str) else str(sql)
    return str(case)


def scan_corpus(corpus_dir: Path, repo_root: Path) -> list[tuple[str, int, str]]:
    """扫描语料目录，返回 [(file, line, sql)]，file 为相对 repo_root 的 POSIX 路径。

    行规则：strip 后为空的行跳过；非法 JSON 行跳过；空 SQL 用例跳过。
    """
    corpus_files: list[Path] = []
    for path in sorted(corpus_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in CORPUS_SUFFIXES:
            continue
        if path.name == BASELINE_FILENAME:
            continue
        parts = {part.lower() for part in path.parts}
        if parts & SKIP_DIR_SEGMENTS:
            continue
        if FUZZ_FILENAME_SUBSTRING in path.name.lower():
            continue
        corpus_files.append(path)
    corpus_files.sort(key=lambda p: p.relative_to(corpus_dir).as_posix())

    cases: list[tuple[str, int, str]] = []
    for path in corpus_files:
        rel = path.relative_to(repo_root).as_posix()
        with open(path, "r", encoding="utf-8") as f:
            for lineno, raw in enumerate(f, start=1):
                text = raw.strip()
                if not text:
                    continue
                try:
                    case = json.loads(text)
                except json.JSONDecodeError:
                    continue
                sql = case_sql(case)
                if not sql:
                    continue
                cases.append((rel, lineno, sql))
    return cases


def load_baseline(path: Path) -> dict[tuple[str, int], tuple[str, bool]]:
    """读取基线为 {(file, line): (sql_sha1, ok)}；字段类型异常的行跳过。"""
    entries: dict[tuple[str, int], tuple[str, bool]] = {}
    with open(path, "r", encoding="utf-8", newline="") as f:
        for raw in f:
            text = raw.strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            file_rel = obj.get("file")
            line_no = obj.get("line")
            sha = obj.get("sql_sha1")
            ok = obj.get("ok")
            if (
                isinstance(file_rel, str)
                and isinstance(line_no, int)
                and isinstance(sha, str)
                and isinstance(ok, bool)
            ):
                entries[(file_rel, line_no)] = (sha, ok)
    return entries


def sha256_of(path: Path) -> str:
    """文件的 SHA-256 十六进制值，用作 meta 里的完整性锚点。"""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def dmparser_identity() -> dict[str, str]:
    """读取当前安装的 dmparser 的版本、构建提交号与 registry 指纹。

    依赖必须已随项目装好（dmparser==0.1.0，spec 4.3.9）；指纹与提交号来自
    build_info()，是快照与共享库版本绑定的锚点，依赖升级重导出时会随之变化。
    """
    import dmparser

    info = dmparser.build_info()
    return {
        "dmparser_version": importlib.metadata.version("dmparser"),
        "dmparser_build_commit": info["commit"],
        "dmparser_registry_fingerprint": info["registry_fingerprint"],
    }


def export(source_repo: Path, output_dir: Path) -> int:
    """扫描语料、连接基线、逐条核对后写出快照与元数据，返回退出码。"""
    corpus_dir = source_repo / "tests" / "sql"
    baseline_path = source_repo / "tests" / BASELINE_FILENAME
    if not corpus_dir.is_dir():
        print(f"错误: 语料目录不存在 {corpus_dir}", file=sys.stderr)
        return 2
    if not baseline_path.is_file():
        print(f"错误: 基线文件不存在 {baseline_path}", file=sys.stderr)
        return 2

    cases = scan_corpus(corpus_dir, source_repo)
    baseline = load_baseline(baseline_path)

    # 语料与基线必须一一对应：语料约定只能追加，任何缺失/冗余都属异常
    case_keys = {(file_rel, line) for file_rel, line, _sql in cases}
    missing = sorted(case_keys - set(baseline))
    extra = sorted(set(baseline) - case_keys)
    if missing or extra:
        print(
            f"错误: 语料与基线的 (file, line) 不一致：语料有基线缺 {len(missing)} 条，"
            f"基线有语料缺 {len(extra)} 条；例如 {missing[:3]} / {extra[:3]}",
            file=sys.stderr,
        )
        return 1

    # 逐条核对 sql_sha1：已有行被改动属于异常，不允许带病导出
    sha_mismatch: list[str] = []
    for file_rel, line, sql in cases:
        baseline_sha, _ok = baseline[(file_rel, line)]
        if sql_sha1(sql) != baseline_sha:
            sha_mismatch.append(f"{file_rel}:{line}")
    if sha_mismatch:
        print(
            f"错误: {len(sha_mismatch)} 条用例的 sql_sha1 与基线不一致"
            f"（语料已有行被改动）；例如 {sha_mismatch[:5]}",
            file=sys.stderr,
        )
        return 1

    # 键序固定 file/line/sql_sha1/ok/sql；基线文件本身是 LF 行尾，快照保持一致
    output_dir.mkdir(parents=True, exist_ok=True)
    snapshot_path = output_dir / SNAPSHOT_FILENAME
    with open(snapshot_path, "w", encoding="utf-8", newline="\n") as f:
        for file_rel, line, sql in cases:
            _sha, ok = baseline[(file_rel, line)]
            record = {
                "file": file_rel,
                "line": line,
                "sql_sha1": sql_sha1(sql),
                "ok": ok,
                "sql": sql,
            }
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    accept = sum(1 for _f, _l, s in cases if baseline[(_f, _l)][1])
    meta = {
        "source_repo": SOURCE_REPO_ID,
        "exported_at": date.today().isoformat(),
        **dmparser_identity(),
        "baseline_sha256": sha256_of(baseline_path),
        "snapshot_sha256": sha256_of(snapshot_path),
        "total": len(cases),
        "accept": accept,
        "reject": len(cases) - accept,
    }
    meta_path = output_dir / META_FILENAME
    with open(meta_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
        f.write("\n")

    print(
        f"快照已导出: {snapshot_path}（{meta['total']} 条，accept {accept} / "
        f"reject {meta['reject']}）；元数据: {meta_path}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="导出 dm-sql-parser 语料快照到 tests/resources/sql_guard"
    )
    parser.add_argument(
        "--source-repo",
        type=Path,
        required=True,
        help="dm-sql-parser 仓库根（只读，用于读取 tests/sql 与 tests/sql_baseline.jsonl）",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("tests/resources/sql_guard"),
        help="快照输出目录（默认 tests/resources/sql_guard）",
    )
    args = parser.parse_args(argv)
    return export(args.source_repo.resolve(), args.output_dir.resolve())


if __name__ == "__main__":
    raise SystemExit(main())
