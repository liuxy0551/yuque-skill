#!/usr/bin/env python3
"""只读获取语雀文档、数据表、知识库或笔记，保存到独立的私有目录。"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import unquote, urlencode, urlparse, urlunparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


MARKDOWN_OPTIONS = {
    "attachment": "true", "latexcode": "true", "anchor": "false",
    "linebreak": "false", "useMdai": "true",
}


class YuqueError(RuntimeError):
    pass


class YuqueHttpError(YuqueError):
    """HTTP-layer Yuque error with a machine-readable status code."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = int(status_code)


def get_session_value() -> str:
    value = os.getenv("YUQUE_SESSION", "").strip()
    if not value:
        raise YuqueError(
            '缺少环境变量 YUQUE_SESSION，请先执行 '
            'export YUQUE_SESSION="<your _yuque_session value>"'
        )
    # Cookie 只接收单个会话值，避免请求头校验异常回显凭据
    if not value.isascii() or not value.isprintable() or " " in value or ";" in value:
        raise YuqueError("YUQUE_SESSION 格式无效，请核对本机登录态")
    return value


def _normalize_yuque_origin(value: str) -> str:
    """Validate a Yuque HTTPS origin without relying on environment config."""
    value = value.strip().rstrip("/")
    if not value:
        raise YuqueError("语雀 Host 不能为空")

    parsed = urlparse(value)
    if parsed.scheme != "https":
        raise YuqueError(f"语雀 Host 必须使用 HTTPS: {value!r}")

    if (
        not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        raise YuqueError(
            "语雀 Host 必须是纯站点根地址，例如 "
            "https://dtstack.yuque.com"
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise YuqueError(f"非法语雀 Host 端口: {value!r}") from exc

    if port not in {None, 443}:
        raise YuqueError("语雀 Host 不允许自定义端口，仅允许 HTTPS 443")

    hostname = parsed.hostname.lower().rstrip(".")
    if hostname == "yuque.com":
        hostname = "www.yuque.com"

    if hostname != "yuque.com" and not hostname.endswith(".yuque.com"):
        raise YuqueError(
            f"只允许 yuque.com 或其子域名，当前 Host: {hostname!r}"
        )

    return f"https://{hostname}"


def same_origin(url: str, origin: str) -> bool:
    a = urlparse(url)
    b = urlparse(origin)
    return (
        a.scheme.lower() == b.scheme.lower()
        and (a.hostname or "").lower().rstrip(".")
        == (b.hostname or "").lower().rstrip(".")
        and (a.port or 443) == (b.port or 443)
    )


def clean_url(url: str) -> str:
    """Validate an absolute Yuque URL and canonicalize its origin."""
    value = url.strip()
    if not value:
        raise YuqueError("语雀 URL 不能为空")

    if value.startswith("/") or "://" not in value:
        raise YuqueError(
            "必须提供完整 HTTPS 语雀 URL，例如 "
            "https://dtstack.yuque.com/team/book/doc"
        )

    parsed = urlparse(value)
    if parsed.scheme != "https" or not parsed.hostname:
        raise YuqueError(f"非法语雀 URL: {url}")

    if parsed.username or parsed.password:
        raise YuqueError("语雀 URL 不允许包含用户名或密码")

    try:
        port = parsed.port
    except ValueError as exc:
        raise YuqueError(f"非法语雀 URL 端口: {url!r}") from exc

    if port not in {None, 443}:
        raise YuqueError("语雀 URL 不允许自定义端口，仅允许 HTTPS 443")

    hostname = parsed.hostname.lower().rstrip(".")
    if hostname == "yuque.com":
        hostname = "www.yuque.com"

    if hostname != "yuque.com" and not hostname.endswith(".yuque.com"):
        raise YuqueError(
            f"只允许 yuque.com 或其子域名，当前地址: {hostname!r}"
        )

    path = parsed.path.rstrip("/")
    return urlunparse(("https", hostname, path, "", "", ""))


def parse_yuque_url(url: str) -> dict[str, Any]:
    url = clean_url(url)
    parsed = urlparse(url)
    parts = [part for part in parsed.path.split("/") if part]

    if len(parts) < 2:
        raise YuqueError(f"语雀链接路径不足: {url}")

    user = parts[0]
    book = parts[1]

    if book == "notes":
        if len(parts) < 3:
            raise YuqueError("笔记链接缺少 note_id")
        return {
            "type": "note",
            "url": url,
            "origin": f"{parsed.scheme}://{parsed.netloc}",
            "user": user,
            "book": "notes",
            "doc": parts[2],
        }

    return {
        "type": "book" if len(parts) == 2 else "doc",
        "url": url,
        "origin": f"{parsed.scheme}://{parsed.netloc}",
        "user": user,
        "book": book,
        "doc": parts[2] if len(parts) > 2 else None,
    }


def unwrap_data(value: Any) -> Any:
    if isinstance(value, dict) and "data" in value:
        return value["data"]
    return value


def _is_export_error(content: str) -> bool:
    # 接口示例本身可能就是 JSON，只对可识别的错误响应回退
    if not content.startswith("{"):
        return False
    try:
        payload = json.loads(content)
    except ValueError:
        return False
    # 日志统计也会有 error 计数，单独的错误信号必须符合错误响应结构
    error = payload.get("error")
    if (isinstance(error, (str, dict)) and error
            and payload.keys() <= {"error", "message", "status", "code", "success", "data"}):
        return True
    status = payload.get("status", payload.get("code"))
    return bool(payload.get("message")) and (
        payload.get("success") is False or re.fullmatch(r"[45]\d\d", str(status)) is not None
    )


def _book_identity_candidates(
    book: dict[str, Any],
) -> tuple[set[str], set[str]]:
    """Return full namespaces and owner slugs exposed by a book payload."""
    namespaces: set[str] = set()
    owners: set[str] = set()

    namespace = book.get("namespace")
    if isinstance(namespace, str) and namespace.strip():
        normalized = namespace.strip().strip("/")
        namespaces.add(normalized)
        if "/" in normalized:
            owners.add(normalized.rsplit("/", 1)[0])

    for key in ("user", "owner", "group", "organization"):
        entity = book.get(key)
        if not isinstance(entity, dict):
            continue
        for field in ("login", "slug"):
            value = entity.get(field)
            if isinstance(value, str) and value.strip():
                owners.add(value.strip().strip("/"))

    return namespaces, owners


def _book_identity_match(
    book: dict[str, Any],
    requested_owner: str,
    requested_namespace: str,
) -> str:
    """Return exact / owner / mismatch / unknown for one book object.

    A concrete namespace is authoritative. Owner metadata is used only
    when the payload does not expose a namespace.
    """
    namespaces, owners = _book_identity_candidates(book)

    if namespaces:
        return "exact" if requested_namespace in namespaces else "mismatch"

    if owners:
        return "owner" if requested_owner in owners else "mismatch"

    return "unknown"


def _fetch_book_detail(
    client: ReadClient,
    book_id: int,
) -> dict[str, Any] | None:
    """Fetch richer identity metadata for strict write-target validation."""
    try:
        payload = client.request_json(
            "GET",
            f"/api/books/{book_id}",
        )
    except YuqueHttpError as exc:
        # A deployment may simply not expose this detail route. Authentication,
        # permission, and server failures must not be hidden as "unknown".
        if exc.status_code in {404, 405}:
            return None
        raise

    data = unwrap_data(payload)
    return data if isinstance(data, dict) else None


def get_book_id(
    client: ReadClient,
    info: dict[str, Any],
    *,
    require_verified_namespace: bool = False,
) -> int:
    if info["type"] == "note":
        raise YuqueError("笔记不需要 book_id")

    payload = client.request_json(
        "GET",
        "/api/mine/books",
        params={"limit": 1000},
    )

    books = payload.get("data") or []
    slug_matches = [
        book
        for book in books
        if isinstance(book, dict)
        and book.get("slug") == info["book"]
        and book.get("id") is not None
    ]

    if not slug_matches:
        raise YuqueError(
            f'当前账号可见知识库中找不到 slug={info["book"]}，'
            "请检查账号权限或 YUQUE_SESSION"
        )

    requested_owner = str(info["user"]).strip().strip("/")
    requested_namespace = f'{requested_owner}/{info["book"]}'

    matched: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    mismatch: list[dict[str, Any]] = []

    for book in slug_matches:
        state = _book_identity_match(
            book,
            requested_owner,
            requested_namespace,
        )
        if state in {"exact", "owner"}:
            matched.append(book)
        elif state == "unknown":
            unknown.append(book)
        else:
            mismatch.append(book)

    if len(matched) == 1:
        return int(matched[0]["id"])

    if len(matched) > 1:
        raise YuqueError(
            "知识库 namespace/owner 匹配到多个候选，拒绝自动选择："
            f"{requested_namespace}"
        )

    # When only one slug candidate exists but identity metadata is absent,
    # read-only operations may use it as a compatibility fallback. Writes
    # must first obtain richer metadata and prove the URL namespace/owner.
    if len(slug_matches) == 1 and len(unknown) == 1:
        candidate = unknown[0]
        candidate_id = int(candidate["id"])

        if not require_verified_namespace:
            return candidate_id

        detail = _fetch_book_detail(client, candidate_id)
        if detail is not None:
            detail_state = _book_identity_match(
                detail,
                requested_owner,
                requested_namespace,
            )
            if detail_state in {"exact", "owner"}:
                return candidate_id
            if detail_state == "mismatch":
                namespaces, owners = _book_identity_candidates(detail)
                observed = sorted(namespaces or owners)
                raise YuqueError(
                    "知识库 slug 匹配，但 URL namespace 与知识库详情不一致："
                    f"requested={requested_namespace}, observed={observed}"
                )

        raise YuqueError(
            "写操作拒绝仅凭唯一 slug 选择知识库："
            f"无法验证 URL namespace={requested_namespace}。"
            "请确认当前语雀实例的知识库接口能返回 namespace/owner 元数据"
        )

    if len(slug_matches) == 1 and mismatch:
        namespaces, owners = _book_identity_candidates(mismatch[0])
        observed = sorted(namespaces or owners)
        raise YuqueError(
            "知识库 slug 匹配，但 URL namespace 与服务端知识库归属不一致："
            f"requested={requested_namespace}, observed={observed}"
        )

    raise YuqueError(
        "存在多个相同 slug 的知识库，且无法唯一匹配 URL namespace；"
        f"拒绝按列表顺序选择。requested={requested_namespace}"
    )


def decode_markdown(status: int, content_type: str, payload: bytes) -> str | None:
    # 两个入口共用导出校验，拒绝登录页、错误响应及无效正文
    mime = content_type.split(";")[0].strip().lower()
    if status != 200 or mime not in {
        "text/markdown", "text/x-markdown", "text/plain", "application/octet-stream",
    }:
        return None
    try:
        body = payload.decode("utf-8-sig")
    except UnicodeError:
        return None
    content = body.lstrip()
    if not content or re.match(r"(?i)^(?:<!doctype\s+html|<(?:html|head|body|script)\b)", content):
        return None
    return None if _is_export_error(content) else body


class NoRedirect(HTTPRedirectHandler):
    # 不携带登录态跟随跳转
    def redirect_request(self, *args):
        return None


class ReadClient:
    """标准库只读客户端，禁用环境代理、重定向和非同源请求。"""

    def __init__(self, origin: str):
        self.origin = _normalize_yuque_origin(origin)
        self.session = get_session_value()
        self.opener = build_opener(ProxyHandler({}), NoRedirect)

    def _get(self, path, params=None):
        url = self.origin + path if path.startswith("/") else path
        if not same_origin(url, self.origin):
            raise YuqueError("拒绝向语雀原域名以外的地址发送请求")
        if params:
            url += "?" + urlencode(params)
        try:
            request = Request(url, headers={"Cookie": "_yuque_session=" + self.session}, method="GET")
            with self.opener.open(request, timeout=40) as response:
                return response.status, response.headers.get("Content-Type", ""), response.read()
        except HTTPError as exc:
            raise YuqueHttpError(exc.code, f"语雀 HTTP {exc.code}，请检查链接、登录态及权限") from None
        except (OSError, HTTPException, ValueError) as exc:
            # 底层异常可能含 Cookie，仅输出异常类型
            raise YuqueError(f"语雀请求失败（{type(exc).__name__}），请检查网络和登录态") from None

    def request_json(self, method, path, *, params=None):
        if method != "GET" or not path.startswith("/api/"):
            raise YuqueError("只读客户端仅允许 GET 语雀 API")
        status, mime, body = self._get(path, params)
        if status != 200 or "text/html" in mime.lower():
            raise YuqueError("语雀 API 未返回有效数据，请检查登录态和权限")
        try:
            payload = json.loads(body)
        except ValueError:
            raise YuqueError("语雀 API 未返回有效 JSON") from None
        if not isinstance(payload, dict) or payload.get("data") is None:
            raise YuqueError("语雀 API 缺少 data，请检查链接、登录态和权限")
        return payload

    def read_markdown(self, url, *, raw=False):
        # 落盘时保留原始字节，包括 UTF-8 BOM 与换行
        if not same_origin(url, self.origin):
            raise YuqueError("拒绝跨域读取 Markdown")
        try:
            response = self._get(url + "/markdown", MARKDOWN_OPTIONS)
        except YuqueError:
            return None
        text = decode_markdown(*response)
        return response[2] if raw and text is not None else text


def validate_read_identity(doc: dict[str, Any], book_id: int, slug: str) -> None:
    # 部分只读响应省略归属字段，仅校验实际返回的值，兼容数字和字符串形式的 ID
    if not isinstance(doc, dict):
        raise YuqueError("文档接口响应格式异常")
    actual_book = doc.get("book_id")
    actual_slug = doc.get("slug")
    if (actual_book not in (None, "") and str(actual_book) != str(book_id)) or (
        actual_slug not in (None, "") and actual_slug != slug
    ):
        raise YuqueError("返回的文档与请求链接不匹配")


def draft_notice(doc: dict[str, Any]) -> dict[str, Any]:
    """仅在有发布记录且语雀明确标记正文已修改时提示，版本号本身不代表有新草稿"""
    if (doc.get("type") != "Doc" or doc.get("format") == "laketable"
            or not (doc.get("published_at") or doc.get("first_published_at"))
            or doc.get("content_modified") is not True):
        return {}
    return {
        "has_unpublished_changes": True,
        "notice": "当前读取的是已发布版本，另有更新的未发布草稿。可用 --draft 查看最新草稿。",
    }


def markdown_draft_notice(client: ReadClient, info: dict[str, Any]) -> dict[str, Any]:
    """Markdown 不含发布状态，补查普通文档接口，不请求编辑页草稿"""
    try:
        book_id = get_book_id(client, info)
        payload = client.request_json("GET", f'/api/docs/{info["doc"]}', params={"book_id": book_id})
        doc = unwrap_data(payload)
        validate_read_identity(doc, book_id, info["doc"])
        return draft_notice(doc)
    except (YuqueError, ValueError, TypeError, AttributeError):
        # 部分分享链接只允许导出，状态查询失败仍保留已获取的 Markdown
        return {}


def should_read_draft(doc: dict[str, Any]) -> bool:
    """只有普通文档明确未发布且阅读接口没有正文时才自动查看草稿"""
    if doc.get("type") != "Doc" or doc.get("format") == "laketable":
        return False
    # 发布记录优先于状态值，缺少发布信息时不能仅凭空正文推断未发布
    if doc.get("published_at") or doc.get("first_published_at"):
        return False
    status = doc.get("status")
    if status is None:
        if "published_at" not in doc:
            return False
    elif status not in (0, "0", "draft", "unpublished"):
        return False
    # 草稿字段不属于阅读版正文，不能阻止未发布文档进入草稿读取流程
    fields = ("content", "body_html", "body", "body_asl")
    return not any(str(doc.get(key) or "").strip() for key in fields)


def read_draft(client: ReadClient, info: dict[str, Any], book_id: int | None = None) -> dict[str, Any]:
    """只读获取编辑页已保存的草稿，过滤协作令牌和已发布正文"""
    if info["type"] != "doc":
        raise YuqueError("--draft 仅支持普通文档链接")
    if book_id is None:
        book_id = get_book_id(client, info)
    payload = client.request_json(
        "GET", f'/api/docs/{info["doc"]}', params={"book_id": book_id, "mode": "edit"},
    )
    doc = unwrap_data(payload)
    validate_read_identity(doc, book_id, info["doc"])
    if doc.get("type") != "Doc" or doc.get("format") == "laketable":
        raise YuqueError("--draft 仅支持普通文档")

    # 同一响应中的 body 和 body_asl 可能仍是发布版，不能用于补齐空草稿
    version = doc.get("draft_version")
    if type(version) is not int or version < 0:
        raise YuqueError("编辑接口未返回有效的草稿版本")
    fields = ("id", "book_id", "slug", "type", "format", "title", "title_draft",
              "updated_at", "content_updated_at", "published_at", "status", "draft_version")
    draft = {key: doc[key] for key in fields if key in doc}
    for key in ("body_draft", "body_draft_asl"):
        value = doc.get(key)
        if isinstance(value, str) and value.strip():
            draft[key] = value
    if "body_draft" not in draft and "body_draft_asl" not in draft:
        raise YuqueError(f"第 {version} 版草稿正文为空或不可见，请检查编辑权限")
    return draft


def _save_files(directory: Path, files: dict[str, Any], *, refresh_schema: bool = False):
    # 同一批文件全部写完并关闭后再发布，异常时自动清理临时文件
    with tempfile.TemporaryDirectory(dir=directory, prefix=".yuque-") as tmp:
        staging = Path(tmp)
        for name, payload in files.items():
            body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
            fd = os.open(staging / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())

        for name in files:
            target = directory / name
            if refresh_schema and name == "table.json":
                # 新结构写好后才留存旧版本并原子替换，避免刷新失败时丢失表结构
                os.link(target, directory / "table-original.json")
                os.replace(staging / name, target)
            else:
                # 同文件系统硬链接可原子创建正式文件，目标已存在时不会被覆盖
                os.link(staging / name, target)


def save(directory: Path, name: str, payload):
    _save_files(directory, {name: payload})


def _table_cells(row: dict[str, Any]) -> dict[str, Any]:
    # data 可能是 JSON 字符串，字段顺序变化不代表单元格有改动
    cells = row.get("data")
    if isinstance(cells, str):
        try:
            cells = json.loads(cells)
        except ValueError as exc:
            raise YuqueError("数据表记录 data 不是有效 JSON") from exc
    if not isinstance(cells, dict):
        raise YuqueError("数据表记录缺少有效单元格")
    return cells


def _table_records(client: ReadClient, doc_id: int, limit: int, directory: Path | None = None) -> dict[str, Any]:
    # 按原始页长度推进 offset，使用 UUID 去重，不依据当前视图或不足一页判断结束
    records, users = {}, {}
    offset = pages = 0
    total = None
    while True:
        page = client.request_json(
            "GET", "/api/tables/records",
            params={"doc_id": doc_id, "limit": limit, "offset": offset},
        )
        pages += 1
        # 每页单独保留，后续失败时可以定位到最后一次响应
        if directory is not None:
            save(directory, f"page-{pages}.json", page)
        batch = page.get("data")
        if not isinstance(batch, list) or not isinstance(page.get("hasMore"), bool):
            raise YuqueError(f"数据表第 {pages} 页记录或 hasMore 无效，无法确认完整性")
        if page.get("total") is not None:
            if total is not None and total != page["total"]:
                raise YuqueError("数据表分页期间 total 发生变化，请重新读取")
            total = page["total"]
        before = len(records)
        for row in batch:
            uid = row.get("uuid") if isinstance(row, dict) else None
            if not isinstance(uid, str) or not uid:
                raise YuqueError(f"数据表第 {pages} 页缺少有效 UUID")
            if uid in records:
                previous = records[uid]
                if (previous.get("sheet_id") != row.get("sheet_id")
                        or _table_cells(previous) != _table_cells(row)):
                    raise YuqueError("数据表重复 UUID 内容冲突，请重新读取")
            records[uid] = row
        for user in page.get("users") or []:
            users[user["id"]] = user
        offset += len(batch)
        if before == len(records) and (batch or page["hasMore"]):
            raise YuqueError(f"数据表第 {pages} 页没有新增记录，分页未前进")
        if not page["hasMore"]:
            if total is not None and total != len(records):
                raise YuqueError("数据表去重后的记录数与 total 不符")
            return {"records": list(records.values()), "users": list(users.values()),
                    "pages": pages, "hasMore": page["hasMore"]}


def _table_value(column: dict[str, Any], cell: Any) -> Any:
    # 选项 ID 仅在当前列有效，未知值和链接保留原结构
    value = cell.get("value", cell) if isinstance(cell, dict) else cell
    kind = column["type"]
    if kind in ("select", "multiSelect"):
        choices = {str(o["id"]): o["value"] for o in column.get("options") or []}
        if isinstance(value, list):
            return [choices.get(str(item), item) for item in value]
        return choices.get(str(value), value)
    if kind == "date" and isinstance(value, dict):
        return value.get("text") or value
    if kind == "mention" and isinstance(value, list):
        return [(item.get("name") or item) if isinstance(item, dict) else item for item in value]
    return value


_RECORD_METADATA = {"createdAt", "updatedAt", "userId", "modifierId"}


class _UnknownColumnError(YuqueError):
    """记录中出现当前表结构未声明的列"""


def _decode_table(schema: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    # 各工作表独立核对列 ID，排除记录自带的系统字段
    sheets = {sheet["id"]: sheet for sheet in schema["sheet"]}
    if not sheets or len(sheets) != len(schema["sheet"]):
        raise YuqueError("工作表为空或 ID 重复")
    known = {key: _RECORD_METADATA | {col["id"] for col in sheet["columns"]}
             for key, sheet in sheets.items()}
    ids = {key: set() for key in sheets}
    rows = []
    for row in result["records"]:
        key = row.get("sheet_id")
        if key not in sheets:
            raise YuqueError("记录所属工作表与表结构不一致")
        ids[key].add(row["uuid"])
        cells = _table_cells(row)
        if not cells.keys() <= known[key]:
            raise _UnknownColumnError("记录包含未知列，无法确认字段完整性，请重新读取")
        fields = {}
        for col in sheets[key]["columns"]:
            name = col["name"]
            if name in fields:
                name += f" ({col['id']})"
            fields[name] = _table_value(col, cells.get(col["id"]))
        rows.append({"sheet_id": key, "uuid": row["uuid"], "fields": fields})

    stats = []
    for key, sheet in sheets.items():
        checked = False
        # 筛选视图可能保留旧行号，只用未筛选的「全部数据」额外交叉核验
        for view in sheet.get("views", {}).values():
            if view.get("name") != "全部数据" or view.get("filter") or "rows" not in view:
                continue
            expected = {item["id"] for item in view["rows"]}
            if expected != ids[key] or len(expected) != view.get("rowCount", len(expected)):
                raise YuqueError("全部数据视图与记录 UUID 或行数不一致，请重新读取")
            checked = True
        stats.append({"sheet_id": key, "columns": len(sheet["columns"]),
                      "records": len(ids[key]), "all_view_checked": checked})
    return {**result, "schema": schema, "rows": rows, "sheets": stats}


def _read_table(client: ReadClient, doc_id: int, limit: int, directory: Path | None = None) -> dict[str, Any]:
    def load_schema():
        return client.request_json("GET", "/api/tables/table", params={"doc_id": doc_id})

    schema = load_schema()
    if directory is not None:
        save(directory, "table.json", schema)
    result = _table_records(client, doc_id, limit, directory)
    try:
        return _decode_table(schema["data"], result)
    except _UnknownColumnError:
        # 分页期间可能新增了列，只刷新一次，保留首次结构供核对
        refreshed = load_schema()
        if directory is not None:
            _save_files(directory, {"table.json": refreshed}, refresh_schema=True)
        return _decode_table(refreshed["data"], result)


class ImageCards(HTMLParser):
    """提取 Lake 图片卡片中已有的 OCR，不下载外部图片。"""

    def __init__(self):
        super().__init__()
        self.images = []

    def handle_starttag(self, tag, attrs):
        if tag != "card":
            return
        card = dict(attrs)
        if card.get("name") != "image":
            return
        try:
            data = json.loads(unquote((card.get("value") or "").removeprefix("data:")))
        except ValueError:
            return
        if isinstance(data, dict):
            self.images.append({key: data[key] for key in ("src", "width", "height", "search", "ocrLocations")
                                if key in data})


def save_images(directory, data):
    # 只提取图片元数据，完整原文始终保留在原始响应中
    parser = ImageCards()
    parser.feed(data.get("content") or data.get("body_html") or data.get("body") or "")
    parser.close()
    if parser.images:
        save(directory, "images.json", parser.images)
    return len(parser.images)


def _save_draft(directory: Path, doc: dict[str, Any]) -> dict[str, Any]:
    """显式读取和自动回退共用同一种草稿文件格式"""
    save(directory, "document.json", {"data": doc})
    # 编辑页 HTML 使用 img 标签，图片卡片和已有 OCR 在 Lake 原文里
    images = save_images(directory, {"content": doc.get("body_draft_asl") or doc.get("body_draft")})
    return {"mode": "draft", "id": doc.get("id"), "title": doc.get("title_draft") or doc.get("title"),
            "draft_version": doc["draft_version"], "images": images}


def fetch(url: str, directory: Path, force_api: bool = False, limit: int = 500, *, draft: bool = False):
    """兼容 yuque-reader 的文件名、原始 API 包装和摘要。"""
    if limit < 1:
        raise YuqueError("表格每页记录数必须大于零")
    info = parse_yuque_url(url)
    client = ReadClient(info["origin"])
    if draft:
        return _save_draft(directory, read_draft(client, info))
    if info["type"] == "note":
        payload = client.request_json("GET", f'/api/notes/{info["doc"]}')
        save(directory, "note.json", payload)
        return {"mode": "note", "images": save_images(directory, payload["data"])}
    if info["type"] == "doc" and not force_api:
        body = client.read_markdown(info["url"], raw=True)
        if body is not None:
            save(directory, "document.md", body)
            return {"mode": "markdown", "bytes": len(body), **markdown_draft_notice(client, info)}

    bid = get_book_id(client, info)
    if info["type"] == "book":
        payload = client.request_json("GET", f"/api/books/{bid}/docs", params={"limit": 100})
        save(directory, "book.json", payload)
        return {"mode": "book", "book_id": bid}

    payload = client.request_json("GET", f'/api/docs/{info["doc"]}', params={"book_id": bid})
    doc = payload["data"]
    validate_read_identity(doc, bid, info["doc"])
    if should_read_draft(doc):
        return _save_draft(directory, read_draft(client, info, bid))
    save(directory, "document.json", payload)
    meta = {k: doc.get(k) for k in ("id", "title", "type", "format", "word_count", "updated_at")}
    if doc.get("type") != "Table" and doc.get("format") != "laketable":
        return {"mode": "document", **meta, "images": save_images(directory, doc), **draft_notice(doc)}

    # 通过分页和结构校验后才输出合并记录，保留季度报告需要的 data 和 hasMore
    table = _read_table(client, doc["id"], limit, directory)
    _save_files(directory, {
        "rows.json": table["rows"],
        "records.json": {"data": table["records"], "users": table["users"], "hasMore": table["hasMore"]},
    })
    return {"mode": "table", **meta, "pages": table["pages"], "records": len(table["rows"]),
            "sheets": table["sheets"]}


def output_directory(out):
    # 默认每次独立落盘，指定目录时拒绝混入旧结果
    if not out:
        return Path(tempfile.mkdtemp(prefix="yuque-"))
    directory = Path(out).expanduser().absolute()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or any(directory.iterdir()) or directory.stat().st_mode & 0o077:
        raise YuqueError("--out 请指定新目录或权限为 0700 的空目录")
    return directory


def run_fetch(url, out, force_api, limit, *, draft=False):
    directory = None
    try:
        directory = output_directory(out)
        summary = fetch(url, directory, force_api, limit, draft=draft)
    except (YuqueError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        message = str(exc) if isinstance(exc, YuqueError) else f"文件或响应格式异常（{type(exc).__name__}）"
        suffix = f"，已获取的文件位于 {directory}" if directory else ""
        print(f"读取未完成，{message}{suffix}", file=sys.stderr)
        return 1
    if summary.get("notice"):
        print(summary["notice"], file=sys.stderr)
    print(json.dumps({"directory": str(directory), **summary}, ensure_ascii=False))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--api", action="store_true", help="跳过 Markdown，直接获取文档或表格 API")
    parser.add_argument("--draft", action="store_true", help="只读获取普通文档最新保存的草稿")
    parser.add_argument("--page-size", type=int, default=500, help="表格每页请求记录数")
    parser.add_argument("--out", metavar="DIR", help="新目录或私有空目录，默认使用临时目录")
    args = parser.parse_args()
    return run_fetch(args.url, args.out, args.api, args.page_size, draft=args.draft)


if __name__ == "__main__":
    sys.exit(main())
