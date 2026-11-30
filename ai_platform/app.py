"""企业 AI 接口平台的 Flask 管理端。

数据都在 New API（QuantumNous/new-api，原 calciumion/new-api）里，这里只做登录代理和权限收口。
角色数字来自上游 common/constants.go，比较方式和上游 middleware/auth.go 一致：
role 小于要求的最小值就拒绝。

    RoleGuestUser  = 0
    RoleCommonUser = 1
    RoleAdminUser  = 10
    RoleRootUser   = 100

令牌状态同样来自 common/constants.go：1 启用，2 禁用，3 过期，4 耗尽。
日志类型来自 model/log.go：2 消费，5 错误。
"""

from flask import Flask, request, jsonify, send_from_directory, session
import json
import os
import secrets
import threading
import time
from collections import defaultdict

import requests

app = Flask(__name__, static_folder="static")
app.secret_key = "change-this-to-a-random-secret-key"
app.json.ensure_ascii = False

NEW_API_BASE = "http://localhost:3000"
REFRESH_COOKIE_NAME = "new_api_refresh"

# 与 New API common/constants.go 中的常量一致，不另起一套编号。
ROLE_GUEST = 0
ROLE_COMMON = 1
ROLE_ADMIN = 10
ROLE_ROOT = 100

TOKEN_STATUS_ENABLED = 1
TOKEN_STATUS_DISABLED = 2
TOKEN_STATUS_EXPIRED = 3
TOKEN_STATUS_EXHAUSTED = 4

LOG_TYPE_CONSUME = 2
LOG_TYPE_ERROR = 5

# 告警阈值。额度单位是 New API 的 quota，不是人民币。
# 上游默认 QuotaPerUnit = 500000，约合 1 美元；50000 约合 0.1 美元。
LOW_QUOTA_RATIO = 0.20
LOW_QUOTA_ABSOLUTE = 50000
FAILURE_RATE_THRESHOLD = 0.20
FAILURE_MIN_SAMPLES = 10
ALERT_WINDOW_SECONDS = 60 * 60
RATE_LIMIT_HIT_THRESHOLD = 5
RATE_LIMIT_LOG_SCAN_LIMIT = 200
# /api/data/self 写明跨度不能超过 2592000 秒（约 30 天）。全站查询也按这个上限收口。
STATS_MAX_SPAN = 2592000

THRESHOLD_NOTES = [
    "密钥或账户余额：不是无限额度时，剩余额度不超过（剩余+已用）的 20%，或剩余额度低于 50000 个额度单位，或令牌状态为已耗尽。",
    "失败率：最近 60 分钟内，消费日志（type=2）和错误日志（type=5）合计至少 10 条，且错误占比达到 20%。",
    "限流：最近 60 分钟内，下面任一来源达到 5 次就告警。本平台聊天接口自己的每分钟 30 次限制被拒绝；聊天接口转发到 New API 时收到 429 或限流原文；New API 错误日志正文含有「请求数限制」或 “request limit”。错误日志最多核对最近 200 条。三类次数分开计算，不相加。",
]

RATE_LIMIT_PHRASES = (
    "request limit",
    "rate limit",
    "rate_limit",
    "too many requests",
    "请求数限制",
    "过于频繁",
)

# 聊天接口的本机频率限制（生产环境更适合 Redis）。
rate_limit_store = defaultdict(list)
RATE_LIMIT_WINDOW = 60
RATE_LIMIT_MAX = 30
local_limit_hits = []
upstream_limit_hits = []
hit_lock = threading.Lock()

# 访问令牌大约 15 分钟过期。刷新令牌留在进程内存里，不放进浏览器可以读到的 Cookie。
credentials = {}
cred_locks = {}
credentials_lock = threading.Lock()


def role_label(role):
    try:
        role = int(role)
    except (TypeError, ValueError):
        return "未知角色"
    if role >= ROLE_ROOT:
        return "超级管理员"
    if role >= ROLE_ADMIN:
        return "管理员"
    if role >= ROLE_COMMON:
        return "普通用户"
    if role == ROLE_GUEST:
        return "访客"
    return "未知角色（role=%s）" % role


def public_from_role(username, role):
    role = int(role)
    return {
        "logged_in": True,
        "username": username or "",
        "role": role,
        "role_name": role_label(role),
        "is_admin": role >= ROLE_ADMIN,
        "is_root": role >= ROLE_ROOT,
    }


def threshold_payload():
    return {
        "low_quota_ratio": LOW_QUOTA_RATIO,
        "low_quota_absolute": LOW_QUOTA_ABSOLUTE,
        "failure_rate": FAILURE_RATE_THRESHOLD,
        "failure_min_samples": FAILURE_MIN_SAMPLES,
        "failure_window_seconds": ALERT_WINDOW_SECONDS,
        "rate_limit_hits": RATE_LIMIT_HIT_THRESHOLD,
        "rate_limit_window_seconds": ALERT_WINDOW_SECONDS,
        "notes": list(THRESHOLD_NOTES),
    }


def http_request(method, url, **kwargs):
    kwargs.setdefault("timeout", 20)
    return requests.request(method, url, **kwargs)


def refresh_cookie_from_response(resp):
    """取出 New API 的 new_api_refresh。它的 Path 是 /api/user/auth，响应 Cookie 罐可能丢掉。"""
    raw_headers = []
    raw = getattr(resp, "raw", None)
    header_map = getattr(raw, "headers", None)
    if header_map is not None and hasattr(header_map, "getlist"):
        raw_headers = list(header_map.getlist("Set-Cookie"))
    if not raw_headers:
        headers = getattr(resp, "headers", {}) or {}
        combined = headers.get("Set-Cookie") if hasattr(headers, "get") else None
        if combined:
            raw_headers = [combined]
    for header in raw_headers:
        for part in str(header).split(","):
            name, sep, rest = part.strip().partition("=")
            if sep and name.strip() == REFRESH_COOKIE_NAME:
                value = rest.split(";", 1)[0].strip()
                if value:
                    return value
    cookies = getattr(resp, "cookies", None)
    if cookies is not None and hasattr(cookies, "get"):
        value = cookies.get(REFRESH_COOKIE_NAME)
        if value:
            return value
    return None


def parse_login_payload(result, refresh_token):
    """从 /api/user/login 的 JSON 取出会话。缺少 role 时交给调用方再读 /api/user/self。"""
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, dict):
        return {"error": "登录响应缺少 data，无法建立会话"}
    token = data.get("access_token") or data.get("token")
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    if not token:
        if any(key in data for key in ("challenge", "require_2fa", "two_factor")):
            return {"error": "该账号启用了两步验证，请先在 New API 后台完成验证后再使用此页面。"}
        message = result.get("message") if isinstance(result, dict) else ""
        return {
            "error": message
            or "登录未完成，New API 没有返回 access_token。若开启了两步验证，请先在 New API 后台登录。"
        }
    role = user.get("role", data.get("role") if not user else None)
    user_id = user.get("id", data.get("id") if not user else None)
    username = user.get("username") or (data.get("username") if not user else "") or ""
    session_info = data.get("session") if isinstance(data.get("session"), dict) else {}
    try:
        role_value = None if role is None else int(role)
    except (TypeError, ValueError):
        return {"error": "登录响应中的 role 不是整数，无法判断权限"}
    try:
        user_id_value = None if user_id is None else int(user_id)
    except (TypeError, ValueError):
        user_id_value = None
    try:
        expires_value = int(data.get("access_expires_at") or 0)
    except (TypeError, ValueError):
        expires_value = 0
    return {
        "credential": {
            "access_token": token,
            "refresh_token": refresh_token or None,
            "access_expires_at": expires_value,
            "user_id": user_id_value,
            "username": username,
            "role": role_value,
            "session_sid": session_info.get("sid") or "",
        }
    }


def lock_for(cid):
    with credentials_lock:
        if cid not in cred_locks:
            cred_locks[cid] = threading.Lock()
        return cred_locks[cid]


def auth_headers(cred):
    headers = {"Authorization": "Bearer " + cred["access_token"]}
    if cred.get("user_id") is not None:
        headers["New-Api-User"] = str(cred["user_id"])
    return headers


def apply_refresh_response(cred, resp):
    try:
        body = resp.json()
    except ValueError:
        return None
    if resp.status_code >= 400 or not isinstance(body, dict) or not body.get("success"):
        return None
    parsed = parse_login_payload(body, refresh_cookie_from_response(resp) or cred.get("refresh_token"))
    if parsed.get("error"):
        return None
    updated = parsed["credential"]
    if updated.get("role") is None:
        updated["role"] = cred.get("role")
    if updated.get("user_id") is None:
        updated["user_id"] = cred.get("user_id")
    if not updated.get("username"):
        updated["username"] = cred.get("username") or ""
    if not updated.get("refresh_token"):
        updated["refresh_token"] = cred.get("refresh_token")
    return updated


def refresh_access(cred):
    if not cred.get("refresh_token"):
        return None
    headers = {}
    if cred.get("session_sid"):
        headers["X-Auth-Session"] = cred["session_sid"]
    resp = http_request(
        "POST",
        NEW_API_BASE + "/api/user/auth/refresh",
        headers=headers,
        cookies={REFRESH_COOKIE_NAME: cred["refresh_token"]},
    )
    return apply_refresh_response(cred, resp)


def ensure_credential(cid, force=False):
    if not cid:
        return None
    lock = lock_for(cid)
    with lock:
        with credentials_lock:
            cred = credentials.get(cid)
            if not cred:
                return None
            snapshot = dict(cred)
        expires = snapshot.get("access_expires_at") or 0
        fresh = expires and time.time() < float(expires) - 30
        if not force and (not expires or fresh):
            return snapshot
        if not snapshot.get("refresh_token"):
            if expires and time.time() >= float(expires):
                return None
            return snapshot
        try:
            updated = refresh_access(snapshot)
        except requests.RequestException:
            updated = None
        if not updated:
            if not force and expires and time.time() < float(expires):
                return snapshot
            return None
        with credentials_lock:
            current = credentials.get(cid)
            if not current:
                return None
            current.update(updated)
            return dict(current)


def current_credential():
    return ensure_credential(session.get("credential_id"))


def require_role(min_role, action):
    cred = current_credential()
    if not cred or cred.get("role") is None:
        return None, (jsonify({
            "success": False,
            "message": "未登录或登录已过期，请重新登录",
        }), 401)
    role = int(cred["role"])
    if role < min_role:
        return None, (jsonify({
            "success": False,
            "message": "没有权限执行%s。需要%s（role >= %s），当前是%s（role=%s）。"
            % (action, role_label(min_role), min_role, role_label(role), role),
        }), 403)
    return cred, None


def upstream_message(body, fallback):
    if isinstance(body, dict):
        if body.get("message"):
            return str(body["message"])
        err = body.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
        if isinstance(err, str) and err:
            return err
    return fallback


def decode_upstream(resp):
    try:
        body = resp.json()
    except ValueError:
        body = {"success": False, "message": "New API 返回了无法解析的内容"}
    if not isinstance(body, dict):
        body = {"success": False, "message": "New API 返回了无法识别的内容", "data": body}
    return body, resp.status_code


def upstream(method, path, *, params=None, json_body=None, timeout=20):
    cred = current_credential()
    if not cred:
        return {"success": False, "message": "未登录或登录已过期，请重新登录"}, 401

    def once(active):
        return http_request(
            method,
            NEW_API_BASE + path,
            headers=auth_headers(active),
            params=params,
            json=json_body,
            timeout=timeout,
        )

    try:
        resp = once(cred)
    except requests.RequestException as exc:
        return {"success": False, "message": "无法连接 New API：" + str(exc)}, 502
    if resp.status_code == 401 and cred.get("refresh_token"):
        refreshed = ensure_credential(session.get("credential_id"), force=True)
        if refreshed:
            try:
                resp = once(refreshed)
            except requests.RequestException as exc:
                return {"success": False, "message": "无法连接 New API：" + str(exc)}, 502
    return decode_upstream(resp)


def reject_scope(scope):
    return jsonify({
        "success": False,
        "message": "没有权限查看全站日志或统计。普通用户只能查看自己的记录（scope=self）。当前请求的 scope=%s。"
        % scope,
    }), 403


def resolve_scope(cred):
    requested = (request.args.get("scope") or "auto").strip().lower()
    role = int(cred["role"])
    if requested == "auto":
        requested = "all" if role >= ROLE_ADMIN else "self"
    if requested not in ("all", "self"):
        return None, (jsonify({
            "success": False,
            "message": "scope 只能是 self 或 all",
        }), 400)
    if requested == "all" and role < ROLE_ADMIN:
        return None, reject_scope(requested)
    return requested, None


def parse_time_range(required):
    raw_start = request.args.get("start_timestamp")
    raw_end = request.args.get("end_timestamp")
    if not raw_start and not raw_end and not required:
        return None, None, None
    try:
        start = int(raw_start)
        end = int(raw_end)
    except (TypeError, ValueError):
        return None, None, (jsonify({
            "success": False,
            "message": "请提供 start_timestamp 和 end_timestamp，单位是 Unix 秒",
        }), 400)
    if start <= 0 or end <= 0 or end < start:
        return None, None, (jsonify({
            "success": False,
            "message": "时间范围无效：结束时间必须不早于开始时间",
        }), 400)
    if end - start > STATS_MAX_SPAN:
        return None, None, (jsonify({
            "success": False,
            "message": "时间跨度不能超过 30 天。New API 的个人用量接口 /api/data/self 不允许更长的区间。",
        }), 400)
    return start, end, None


def check_rate_limit(ip):
    now = time.time()
    rate_limit_store[ip] = [t for t in rate_limit_store[ip] if now - t < RATE_LIMIT_WINDOW]
    if len(rate_limit_store[ip]) >= RATE_LIMIT_MAX:
        record_timestamp(local_limit_hits, now)
        return False
    rate_limit_store[ip].append(now)
    return True


def record_timestamp(store, now=None):
    now = time.time() if now is None else now
    with hit_lock:
        store.append(now)
        if len(store) > 1000:
            cutoff = now - ALERT_WINDOW_SECONDS
            store[:] = [item for item in store if item >= cutoff]


def count_recent(store, now=None):
    now = time.time() if now is None else now
    with hit_lock:
        return sum(1 for item in store if now - item < ALERT_WINDOW_SECONDS)


def text_is_rate_limit(text):
    folded = str(text or "").lower()
    return any(phrase in folded for phrase in RATE_LIMIT_PHRASES)


def response_text_for_limit(payload):
    if not isinstance(payload, dict):
        return ""
    err = payload.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err)
    if err:
        return str(err)
    return str(payload.get("message") or "")


def items_of(body):
    data = body.get("data") if isinstance(body, dict) else None
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        items = data.get("items")
        if isinstance(items, list):
            return items
    return []


def page_total(body):
    data = body.get("data") if isinstance(body, dict) else None
    if isinstance(data, dict) and "total" in data:
        try:
            return int(data["total"])
        except (TypeError, ValueError):
            return None
    return None


def upstream_failed(body, status):
    return status >= 400 or (isinstance(body, dict) and body.get("success") is False)


def log_path(scope):
    return "/api/log/" if scope == "all" else "/api/log/self"


def stat_path(scope):
    return "/api/log/stat" if scope == "all" else "/api/log/self/stat"


def data_path(scope):
    return "/api/data/" if scope == "all" else "/api/data/self"


def fetch_log_total(scope, log_type, start, end):
    body, status = upstream("GET", log_path(scope), params={
        "p": 1,
        "page_size": 1,
        "type": log_type,
        "start_timestamp": start,
        "end_timestamp": end,
    })
    if upstream_failed(body, status):
        return None, upstream_message(body, "读取日志条数失败")
    total = page_total(body)
    if total is None:
        return None, "日志接口没有返回 total，无法统计条数"
    return total, None


def aggregate_quota_rows(rows):
    total_count = 0
    total_tokens = 0
    total_quota = 0
    models = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        count = int(row.get("count") or 0)
        tokens = int(row.get("token_used") or 0)
        quota = int(row.get("quota") or 0)
        name = row.get("model_name") or "（未知模型）"
        total_count += count
        total_tokens += tokens
        total_quota += quota
        bucket = models.setdefault(name, {
            "model_name": name,
            "count": 0,
            "token_used": 0,
            "quota": 0,
        })
        bucket["count"] += count
        bucket["token_used"] += tokens
        bucket["quota"] += quota
    ordered = sorted(models.values(), key=lambda item: item["quota"], reverse=True)
    return total_count, total_tokens, total_quota, ordered


def success_ratio(success_count, error_count):
    if success_count is None or error_count is None:
        return None
    total = success_count + error_count
    if total <= 0:
        return None
    return success_count / total


def quota_to_currency(quota, per_unit):
    if quota is None or not per_unit:
        return None
    return quota / float(per_unit)


def read_quota_per_unit():
    try:
        resp = http_request("GET", NEW_API_BASE + "/api/status", timeout=5)
        body = resp.json()
    except (requests.RequestException, ValueError):
        return None
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        return None
    raw = data.get("quota_per_unit", data.get("QuotaPerUnit"))
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return value


def assemble_stats(*, scope, start, end, quota_rows, quota_error, stat, stat_error,
                   success_count, success_error, error_count, error_error, quota_per_unit):
    notes = []
    token_used = None
    quota_data_count = None
    quota_data_quota = None
    by_model = []
    if quota_error:
        notes.append("用量汇总（%s）没有读到：%s。Token 用量因此留空，不改用别的数字代替。" % (data_path(scope), quota_error))
    else:
        quota_data_count, token_used, quota_data_quota, by_model = aggregate_quota_rows(quota_rows)
        if not quota_rows:
            notes.append("用量汇总在这个时间范围内没有记录。Token 合计是 0，不是缺失。最近几分钟的调用可能还没被 New API 导出到 quota_data。")

    quota_used = None
    quota_source = None
    rpm = None
    tpm = None
    if stat_error:
        notes.append("日志汇总（%s）没有读到：%s。" % (stat_path(scope), stat_error))
    elif isinstance(stat, dict):
        if "quota" in stat:
            try:
                quota_used = int(stat.get("quota") or 0)
                quota_source = stat_path(scope)
            except (TypeError, ValueError):
                notes.append("日志汇总里的 quota 不是数字。")
        else:
            notes.append("日志汇总没有 quota 字段。")
        if "rpm" in stat:
            rpm = stat.get("rpm")
        if "tpm" in stat:
            tpm = stat.get("tpm")
        notes.append("RPM 和 TPM 只统计最近 60 秒的消费日志，不是所选时间范围的合计。")
    if quota_used is None and quota_data_quota is not None and not quota_error:
        quota_used = quota_data_quota
        quota_source = data_path(scope)
        notes.append("额度消耗改用用量汇总里的 quota 合计，因为日志汇总不可用。")

    if success_error or error_error:
        notes.append("调用次数和成功率留空：%s" % "；".join(item for item in (success_error, error_error) if item))
        call_count = None
    else:
        call_count = success_count + error_count
        if call_count == 0:
            notes.append("这个时间范围内没有消费日志或错误日志，成功率留空，不显示成 0% 或 100%。")

    rate = success_ratio(success_count, error_count)
    return {
        "success": True,
        "scope": scope,
        "scope_label": "全站" if scope == "all" else "仅本人",
        "start_timestamp": start,
        "end_timestamp": end,
        "call_count": call_count,
        "success_count": success_count,
        "error_count": error_count,
        "success_rate": rate,
        "token_used": token_used,
        "quota_data_count": quota_data_count,
        "quota_used": quota_used,
        "quota_source": quota_source,
        "quota_per_unit": quota_per_unit,
        "approx_currency": quota_to_currency(quota_used, quota_per_unit),
        "rpm_last_60s": rpm,
        "tpm_last_60s": tpm,
        "by_model": by_model,
        "notes": notes,
    }


def token_is_low(token):
    if not isinstance(token, dict) or token.get("unlimited_quota"):
        return False
    try:
        status = int(token.get("status") or 0)
    except (TypeError, ValueError):
        status = 0
    try:
        remain = int(token.get("remain_quota") or 0)
    except (TypeError, ValueError):
        remain = 0
    try:
        used = int(token.get("used_quota") or 0)
    except (TypeError, ValueError):
        used = 0
    if status == TOKEN_STATUS_EXHAUSTED or remain <= 0:
        return True
    granted = remain + used
    if granted > 0 and remain / granted <= LOW_QUOTA_RATIO:
        return True
    if remain < LOW_QUOTA_ABSOLUTE:
        return True
    return False


def balance_is_low(remain, used):
    try:
        remain = int(remain)
        used = int(used or 0)
    except (TypeError, ValueError):
        return False
    if remain <= 0:
        return True
    granted = remain + used
    if granted > 0 and remain / granted <= LOW_QUOTA_RATIO:
        return True
    return remain < LOW_QUOTA_ABSOLUTE


def assemble_alerts(*, tokens, token_error, user_quota, user_used, user_error,
                    success_count, error_count, count_error,
                    local_hits, upstream_hits, log_hits, log_scanned, log_total, log_error,
                    now=None):
    alerts = []
    notes = []
    if token_error:
        notes.append("没有读到密钥列表，余额告警不完整：%s" % token_error)
    else:
        low = [item for item in tokens if token_is_low(item)]
        if low:
            names = [str(item.get("name") or item.get("id") or "未命名") for item in low[:5]]
            extra = "" if len(low) <= 5 else " 等"
            alerts.append({
                "level": "warning",
                "kind": "low_quota",
                "title": "密钥余额偏低",
                "message": "有 %s 个密钥剩余额度偏低：%s%s。" % (len(low), "、".join(names), extra),
            })
    if user_error:
        notes.append("没有读到账户额度：%s" % user_error)
    elif user_quota is not None and balance_is_low(user_quota, user_used):
        alerts.append({
            "level": "warning",
            "kind": "low_user_quota",
            "title": "账户余额偏低",
            "message": "当前账户剩余额度 %s，已用 %s。" % (user_quota, user_used or 0),
        })

    if count_error:
        notes.append("没有读到最近 60 分钟的调用条数，失败率告警未判断：%s" % count_error)
    elif success_count is not None and error_count is not None:
        total = success_count + error_count
        if total >= FAILURE_MIN_SAMPLES and error_count / total >= FAILURE_RATE_THRESHOLD:
            alerts.append({
                "level": "danger",
                "kind": "failure_rate",
                "title": "失败率升高",
                "message": "最近 60 分钟有 %s 次调用，其中错误 %s 次，失败率 %.1f%%。"
                % (total, error_count, 100.0 * error_count / total),
            })

    if log_error:
        notes.append("没有读到错误日志，日志里的限流次数未统计：%s" % log_error)
    rate_parts = []
    if local_hits >= RATE_LIMIT_HIT_THRESHOLD:
        rate_parts.append("本平台聊天接口拒绝了 %s 次" % local_hits)
    if upstream_hits >= RATE_LIMIT_HIT_THRESHOLD:
        rate_parts.append("转发到 New API 时收到 %s 次限流响应" % upstream_hits)
    if log_hits >= RATE_LIMIT_HIT_THRESHOLD:
        rate_parts.append("错误日志里有 %s 条限流记录（检查了 %s 条）" % (log_hits, log_scanned))
    if rate_parts:
        alerts.append({
            "level": "danger",
            "kind": "rate_limit",
            "title": "限流触发较多",
            "message": "最近 60 分钟，" + "；".join(rate_parts) + "。",
        })
    if log_total is not None and log_scanned is not None and log_total > log_scanned:
        notes.append("错误日志共 %s 条，只核对了最近 %s 条的正文，更早的限流记录没有逐条读取。" % (log_total, log_scanned))

    return {
        "success": True,
        "alerts": alerts,
        "threshold_notes": list(THRESHOLD_NOTES),
        "thresholds": threshold_payload(),
        "notes": notes,
        "rate_limit": {
            "local_hits": local_hits,
            "upstream_hits": upstream_hits,
            "log_hits": log_hits,
            "log_scanned": log_scanned,
            "log_total": log_total,
        },
    }


def options_to_map(body):
    data = body.get("data") if isinstance(body, dict) else None
    if isinstance(data, dict):
        return {str(key): data[key] for key in data}
    mapped = {}
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and item.get("key") is not None:
                mapped[str(item["key"])] = item.get("value")
    return mapped


def parse_bool_option(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    return str(value).strip().lower() in ("true", "1", "yes")


def parse_int_option(value):
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def merge_group_rate_limit(raw, group, total, success):
    if raw in (None, ""):
        current = {}
    else:
        current = json.loads(raw)
    if not isinstance(current, dict):
        raise ValueError("ModelRequestRateLimitGroup 不是 JSON 对象，没有覆盖它")
    current[group] = [int(total), int(success)]
    normalized = {}
    for name, limits in current.items():
        if not isinstance(limits, (list, tuple)) or len(limits) != 2:
            raise ValueError("分组 %s 的限流不是 [总请求, 成功请求]，没有覆盖原配置" % name)
        total_count = int(limits[0])
        success_count = int(limits[1])
        if total_count < 0 or success_count < 1:
            raise ValueError("分组 %s 的成功请求上限至少为 1，总请求上限不能为负" % name)
        normalized[str(name)] = [total_count, success_count]
    return json.dumps(normalized, ensure_ascii=False)


def load_self_profile():
    body, status = upstream("GET", "/api/user/self")
    if upstream_failed(body, status):
        return None, upstream_message(body, "读取当前用户失败")
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        return None, "当前用户接口没有返回 data"
    return data, None


def window_bounds(now=None):
    now = int(time.time() if now is None else now)
    return now - ALERT_WINDOW_SECONDS, now


@app.route("/")
def index():
    return send_from_directory("static", "index.html")


@app.route("/api/login", methods=["POST"])
def login():
    data = request.json or {}
    username = str(data.get("username") or "").strip()
    password = str(data.get("password") or "")
    if not username or not password:
        return jsonify({"success": False, "message": "请填写用户名和密码"})
    try:
        resp = http_request(
            "POST",
            NEW_API_BASE + "/api/user/login",
            json={"username": username, "password": password},
            timeout=10,
        )
        result = resp.json()
    except requests.RequestException as exc:
        return jsonify({"success": False, "message": "无法连接 New API：" + str(exc)})
    except ValueError:
        return jsonify({"success": False, "message": "New API 登录接口没有返回 JSON"})
    if not isinstance(result, dict) or not result.get("success"):
        message = result.get("message") if isinstance(result, dict) else ""
        return jsonify({"success": False, "message": message or "用户名或密码错误"})
    parsed = parse_login_payload(result, refresh_cookie_from_response(resp))
    if parsed.get("error"):
        return jsonify({"success": False, "message": parsed["error"]})
    cred = parsed["credential"]
    if cred.get("role") is None:
        try:
            self_resp = http_request(
                "GET",
                NEW_API_BASE + "/api/user/self",
                headers=auth_headers(cred),
                timeout=10,
            )
            self_body = self_resp.json()
        except (requests.RequestException, ValueError) as exc:
            return jsonify({"success": False, "message": "登录成功但没有 role，补充读取用户信息失败：" + str(exc)})
        self_data = self_body.get("data") if isinstance(self_body, dict) else None
        if not isinstance(self_data, dict) or self_data.get("role") is None:
            return jsonify({"success": False, "message": "登录响应和 /api/user/self 都没有 role，无法判断权限"})
        try:
            cred["role"] = int(self_data["role"])
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "/api/user/self 返回的 role 不是整数"})
        if cred.get("user_id") is None and self_data.get("id") is not None:
            cred["user_id"] = int(self_data["id"])
        if not cred.get("username"):
            cred["username"] = self_data.get("username") or username
    if not cred.get("username"):
        cred["username"] = username
    cid = secrets.token_urlsafe(24)
    with credentials_lock:
        credentials[cid] = cred
    session.clear()
    session["credential_id"] = cid
    session["logged_in"] = True
    session["username"] = cred["username"]
    payload = {"success": True, "message": "登录成功"}
    payload.update(public_from_role(cred["username"], cred["role"]))
    return jsonify(payload)


@app.route("/api/logout", methods=["POST"])
def logout():
    cid = session.get("credential_id")
    cred = None
    if cid:
        with credentials_lock:
            cred = credentials.pop(cid, None)
            cred_locks.pop(cid, None)
    if cred and cred.get("refresh_token"):
        headers = {}
        if cred.get("session_sid"):
            headers["X-Auth-Session"] = cred["session_sid"]
        try:
            http_request(
                "POST",
                NEW_API_BASE + "/api/user/auth/logout",
                headers=headers,
                cookies={REFRESH_COOKIE_NAME: cred["refresh_token"]},
                timeout=5,
            )
        except requests.RequestException:
            pass
    session.clear()
    return jsonify({"success": True})


@app.route("/api/status")
def status():
    cred = current_credential()
    if not cred or cred.get("role") is None:
        return jsonify({
            "logged_in": False,
            "username": "",
            "role": None,
            "role_name": "",
            "is_admin": False,
            "is_root": False,
        })
    return jsonify(public_from_role(cred.get("username"), cred["role"]))


@app.route("/api/chat", methods=["POST"])
def chat():
    client_ip = request.remote_addr or "unknown"
    if not check_rate_limit(client_ip):
        return jsonify({"error": "请求过于频繁，请稍后再试"}), 429

    data = request.json or {}
    api_key = str(data.get("api_key") or "").strip()
    model = str(data.get("model") or "testmodel").strip()
    messages = data.get("messages") or []

    if not api_key or not api_key.startswith("sk-"):
        return jsonify({"error": "请提供有效的 API Key（以 sk- 开头）"}), 400
    if not messages or not isinstance(messages, list):
        return jsonify({"error": "请提供有效的消息内容"}), 400
    if len(messages) > 20:
        return jsonify({"error": "消息条数过多"}), 400
    for item in messages:
        if len(str((item or {}).get("content", ""))) > 8000:
            return jsonify({"error": "单条消息过长"}), 400

    try:
        resp = http_request(
            "POST",
            NEW_API_BASE + "/v1/chat/completions",
            headers={
                "Authorization": "Bearer " + api_key,
                "Content-Type": "application/json",
            },
            json={"model": model, "messages": messages},
            timeout=90,
        )
    except requests.RequestException as exc:
        return jsonify({"error": str(exc)}), 500
    try:
        payload = resp.json()
    except ValueError:
        payload = {"error": "New API 返回了无法解析的内容"}
    if resp.status_code == 429 or text_is_rate_limit(response_text_for_limit(payload)):
        record_timestamp(upstream_limit_hits)
    return jsonify(payload), resp.status_code


@app.route("/api/channels", methods=["GET"])
def get_channels():
    _, denied = require_role(ROLE_ADMIN, "渠道管理")
    if denied:
        return denied
    body, status = upstream("GET", "/api/channel/", params={"p": 1, "page_size": 50})
    return jsonify(body), status


@app.route("/api/channel", methods=["POST"])
def add_channel():
    _, denied = require_role(ROLE_ADMIN, "渠道管理")
    if denied:
        return denied
    data = request.json or {}
    payload = {
        "mode": "single",
        "channel": {
            "name": data.get("name"),
            "type": data.get("type", 1),
            "key": data.get("key"),
            "base_url": data.get("base_url", ""),
            "models": data.get("models"),
            "weight": data.get("weight", 1),
            "priority": 0,
            "status": 1,
            "groups": ["default"],
        },
    }
    body, status = upstream("POST", "/api/channel/", json_body=payload)
    return jsonify(body), status


@app.route("/api/tokens", methods=["GET"])
def get_tokens():
    _, denied = require_role(ROLE_COMMON, "查看自己的密钥")
    if denied:
        return denied
    params = {
        "p": request.args.get("p", 1),
        "page_size": request.args.get("page_size", 100),
    }
    body, status = upstream("GET", "/api/token/", params=params)
    return jsonify(body), status


@app.route("/api/token", methods=["POST"])
def create_token():
    _, denied = require_role(ROLE_COMMON, "创建自己的密钥")
    if denied:
        return denied
    data = request.json or {}
    name = str(data.get("name") or "").strip()
    if not name:
        return jsonify({"success": False, "message": "请填写密钥名称"}), 400
    try:
        quota = int(data.get("remain_quota") if data.get("remain_quota") is not None else 500000)
    except (TypeError, ValueError):
        return jsonify({"success": False, "message": "额度必须是整数"}), 400
    payload = {
        "name": name,
        "remain_quota": quota,
        "expired_time": -1,
        "unlimited_quota": False,
    }
    body, status = upstream("POST", "/api/token/", json_body=payload)
    return jsonify(body), status


@app.route("/api/token/<int:token_id>/status", methods=["PUT"])
def update_token_status(token_id):
    _, denied = require_role(ROLE_COMMON, "启用或禁用自己的密钥")
    if denied:
        return denied
    data = request.json or {}
    try:
        status_value = int(data.get("status"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "message": "请提供状态：1 启用，2 禁用"}), 400
    if status_value not in (TOKEN_STATUS_ENABLED, TOKEN_STATUS_DISABLED):
        return jsonify({"success": False, "message": "只能把密钥设为启用（1）或禁用（2）"}), 400
    body, status = upstream(
        "PUT",
        "/api/token/",
        params={"status_only": "true"},
        json_body={"id": token_id, "status": status_value},
    )
    return jsonify(body), status


@app.route("/api/token/<int:token_id>", methods=["DELETE"])
def delete_token(token_id):
    _, denied = require_role(ROLE_COMMON, "删除自己的密钥")
    if denied:
        return denied
    body, status = upstream("DELETE", "/api/token/%s" % token_id)
    return jsonify(body), status


@app.route("/api/token/<int:token_id>/key", methods=["POST"])
def reveal_token_key(token_id):
    _, denied = require_role(ROLE_COMMON, "查看自己的密钥")
    if denied:
        return denied
    body, status = upstream("POST", "/api/token/%s/key" % token_id, json_body={})
    return jsonify(body), status


@app.route("/api/logs", methods=["GET"])
def get_logs():
    cred, denied = require_role(ROLE_COMMON, "查看调用记录")
    if denied:
        return denied
    scope, scope_error = resolve_scope(cred)
    if scope_error:
        return scope_error
    start, end, range_error = parse_time_range(False)
    if range_error:
        return range_error
    params = {
        "p": request.args.get("p", 1),
        "page_size": request.args.get("page_size", 30),
    }
    if request.args.get("type"):
        params["type"] = request.args.get("type")
    if start is not None:
        params["start_timestamp"] = start
        params["end_timestamp"] = end
    body, status = upstream("GET", log_path(scope), params=params)
    if isinstance(body, dict):
        body = dict(body)
        body["scope"] = scope
        body["scope_label"] = "全站" if scope == "all" else "仅本人"
    return jsonify(body), status


@app.route("/api/stats", methods=["GET"])
def stats():
    cred, denied = require_role(ROLE_COMMON, "查看用量统计")
    if denied:
        return denied
    scope, scope_error = resolve_scope(cred)
    if scope_error:
        return scope_error
    start, end, range_error = parse_time_range(True)
    if range_error:
        return range_error

    quota_body, quota_status = upstream("GET", data_path(scope), params={
        "start_timestamp": start,
        "end_timestamp": end,
    })
    if upstream_failed(quota_body, quota_status):
        quota_rows = None
        quota_error = upstream_message(quota_body, "用量汇总请求失败")
    else:
        data = quota_body.get("data")
        if isinstance(data, list):
            quota_rows = data
            quota_error = None
        else:
            quota_rows = None
            quota_error = "用量汇总没有返回数组"

    stat_body, stat_status = upstream("GET", stat_path(scope), params={
        "type": LOG_TYPE_CONSUME,
        "start_timestamp": start,
        "end_timestamp": end,
    })
    if upstream_failed(stat_body, stat_status):
        stat = None
        stat_error = upstream_message(stat_body, "日志汇总请求失败")
    else:
        stat = stat_body.get("data") if isinstance(stat_body.get("data"), dict) else None
        stat_error = None if stat is not None else "日志汇总没有返回 data"

    success_count, success_error = fetch_log_total(scope, LOG_TYPE_CONSUME, start, end)
    error_count, error_error = fetch_log_total(scope, LOG_TYPE_ERROR, start, end)
    payload = assemble_stats(
        scope=scope,
        start=start,
        end=end,
        quota_rows=quota_rows,
        quota_error=quota_error,
        stat=stat,
        stat_error=stat_error,
        success_count=success_count,
        success_error=success_error,
        error_count=error_count,
        error_error=error_error,
        quota_per_unit=read_quota_per_unit(),
    )
    return jsonify(payload)


@app.route("/api/alerts", methods=["GET"])
def alerts():
    cred, denied = require_role(ROLE_COMMON, "查看告警")
    if denied:
        return denied
    scope = "all" if int(cred["role"]) >= ROLE_ADMIN else "self"
    start, end = window_bounds()

    token_body, token_status = upstream("GET", "/api/token/", params={"p": 1, "page_size": 100})
    if upstream_failed(token_body, token_status):
        tokens = []
        token_error = upstream_message(token_body, "读取密钥失败")
    else:
        tokens = items_of(token_body)
        token_error = None

    profile, user_error = load_self_profile()
    user_quota = profile.get("quota") if isinstance(profile, dict) else None
    user_used = profile.get("used_quota") if isinstance(profile, dict) else None

    success_count, success_error = fetch_log_total(scope, LOG_TYPE_CONSUME, start, end)
    error_count, error_error = fetch_log_total(scope, LOG_TYPE_ERROR, start, end)
    count_error = "；".join(item for item in (success_error, error_error) if item) or None

    scanned = []
    log_total = None
    log_error = None
    page = 1
    while len(scanned) < RATE_LIMIT_LOG_SCAN_LIMIT:
        body, status = upstream("GET", log_path(scope), params={
            "p": page,
            "page_size": 100,
            "type": LOG_TYPE_ERROR,
            "start_timestamp": start,
            "end_timestamp": end,
        })
        if upstream_failed(body, status):
            log_error = upstream_message(body, "读取错误日志失败")
            break
        if log_total is None:
            log_total = page_total(body)
        items = items_of(body)
        scanned.extend(items)
        if not items or (log_total is not None and len(scanned) >= log_total):
            break
        page += 1
    scanned = scanned[:RATE_LIMIT_LOG_SCAN_LIMIT]
    log_hits = sum(1 for item in scanned if text_is_rate_limit((item or {}).get("content")))

    payload = assemble_alerts(
        tokens=tokens,
        token_error=token_error,
        user_quota=user_quota,
        user_used=user_used,
        user_error=user_error,
        success_count=success_count,
        error_count=error_count,
        count_error=count_error,
        local_hits=count_recent(local_limit_hits),
        upstream_hits=count_recent(upstream_limit_hits),
        log_hits=log_hits,
        log_scanned=len(scanned) if log_error is None else 0,
        log_total=log_total,
        log_error=log_error,
    )
    payload["scope"] = scope
    payload["scope_label"] = "全站" if scope == "all" else "仅本人"
    return jsonify(payload)


def rate_limit_view(mapped):
    raw_group = mapped.get("ModelRequestRateLimitGroup")
    groups = None
    notes = []
    if raw_group in (None, ""):
        notes.append("New API 没有返回 ModelRequestRateLimitGroup。")
    else:
        try:
            parsed = json.loads(raw_group)
            if isinstance(parsed, dict):
                groups = parsed
            else:
                notes.append("ModelRequestRateLimitGroup 不是 JSON 对象。")
        except (TypeError, ValueError):
            notes.append("ModelRequestRateLimitGroup 不是合法 JSON，页面没有改写它。")
    missing = [
        key for key in (
            "ModelRequestRateLimitEnabled",
            "ModelRequestRateLimitCount",
            "ModelRequestRateLimitSuccessCount",
            "ModelRequestRateLimitDurationMinutes",
        ) if key not in mapped
    ]
    if missing:
        notes.append("这些选项没有从 /api/option/ 返回：" + "、".join(missing) + "。")
    notes.append("分组值的格式是 {\"分组名\": [总请求上限, 成功请求上限]}。总请求填 0 表示不限制总次数；分组里的成功请求上限至少为 1。这里没有每小时 Token 上限，New API 不保存 TPH。")
    return {
        "success": True,
        "enabled": parse_bool_option(mapped.get("ModelRequestRateLimitEnabled")),
        "total_count": parse_int_option(mapped.get("ModelRequestRateLimitCount")),
        "success_count": parse_int_option(mapped.get("ModelRequestRateLimitSuccessCount")),
        "duration_minutes": parse_int_option(mapped.get("ModelRequestRateLimitDurationMinutes")),
        "groups": groups,
        "raw_group": raw_group,
        "notes": notes,
    }


def put_option(key, value):
    body, status = upstream("PUT", "/api/option/", json_body={"key": key, "value": value})
    if upstream_failed(body, status):
        return upstream_message(body, "保存 %s 失败" % key)
    return None


@app.route("/api/rate-limit", methods=["GET", "POST"])
def rate_limit():
    _, denied = require_role(
        ROLE_ROOT,
        "限流配置。New API 的 /api/option/ 使用 RootAuth，只有超级管理员（role >= 100）可以读写系统选项",
    )
    if denied:
        return denied
    if request.method == "GET":
        body, status = upstream("GET", "/api/option/")
        if upstream_failed(body, status):
            return jsonify({
                "success": False,
                "message": upstream_message(body, "读取系统选项失败"),
            }), status
        return jsonify(rate_limit_view(options_to_map(body)))

    data = request.json or {}
    updates = []
    if "enabled" in data:
        updates.append(("ModelRequestRateLimitEnabled", "true" if data.get("enabled") else "false"))
    if data.get("duration_minutes") is not None:
        try:
            minutes = int(data.get("duration_minutes"))
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "统计窗口必须是整数分钟"}), 400
        if minutes < 1:
            return jsonify({"success": False, "message": "统计窗口至少为 1 分钟"}), 400
        updates.append(("ModelRequestRateLimitDurationMinutes", str(minutes)))
    if data.get("total_count") is not None:
        try:
            total_count = int(data.get("total_count"))
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "全局总请求上限必须是整数"}), 400
        if total_count < 0:
            return jsonify({"success": False, "message": "全局总请求上限不能为负，0 表示不限制总次数"}), 400
        updates.append(("ModelRequestRateLimitCount", str(total_count)))
    if data.get("success_count") is not None:
        try:
            success_count = int(data.get("success_count"))
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "全局成功请求上限必须是整数"}), 400
        if success_count < 0:
            return jsonify({"success": False, "message": "全局成功请求上限不能为负，0 表示不限制成功次数"}), 400
        updates.append(("ModelRequestRateLimitSuccessCount", str(success_count)))

    group_name = str(data.get("group") or "").strip()
    has_group_limit = data.get("group_total") is not None or data.get("group_success") is not None
    if has_group_limit and not group_name:
        return jsonify({"success": False, "message": "填写分组限流时必须提供分组名称"}), 400
    if group_name and has_group_limit:
        try:
            group_total = int(data.get("group_total"))
            group_success = int(data.get("group_success"))
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "分组限流必须是整数：[总请求上限, 成功请求上限]"}), 400
        if group_total < 0 or group_success < 1:
            return jsonify({
                "success": False,
                "message": "分组成功请求上限至少为 1，总请求上限不能为负。这是 New API 对 ModelRequestRateLimitGroup 的校验。",
            }), 400
        current_body, current_status = upstream("GET", "/api/option/")
        if upstream_failed(current_body, current_status):
            return jsonify({
                "success": False,
                "message": "读取现有分组限流失败，没有写入，避免覆盖其他分组："
                + upstream_message(current_body, "读取系统选项失败"),
            }), current_status
        raw_group = options_to_map(current_body).get("ModelRequestRateLimitGroup")
        try:
            merged = merge_group_rate_limit(raw_group, group_name, group_total, group_success)
        except (ValueError, json.JSONDecodeError) as exc:
            return jsonify({"success": False, "message": str(exc)}), 400
        updates.append(("ModelRequestRateLimitGroup", merged))

    if not updates:
        return jsonify({"success": False, "message": "没有要保存的限流项"}), 400
    saved = []
    for key, value in updates:
        error = put_option(key, value)
        if error:
            return jsonify({
                "success": False,
                "message": "保存 %s 失败：%s。已成功写入：%s。" % (key, error, "、".join(saved) or "无"),
            }), 502
        saved.append(key)
    return jsonify({"success": True, "message": "限流设置已保存", "saved": saved})


@app.route("/api/boot-status")
def boot_status():
    newapi_running = False
    try:
        resp = http_request("GET", NEW_API_BASE + "/api/status", timeout=3)
        newapi_running = resp.status_code < 500
    except requests.RequestException:
        pass
    payload = {"newapi_running": newapi_running}
    cred = current_credential()
    if not cred or cred.get("role") is None:
        payload.update({
            "logged_in": False,
            "username": "",
            "role": None,
            "role_name": "",
            "is_admin": False,
            "is_root": False,
        })
    else:
        payload.update(public_from_role(cred.get("username"), cred["role"]))
    return jsonify(payload)


@app.route("/api/start-newapi", methods=["POST"])
def start_newapi():
    import subprocess
    try:
        subprocess.Popen(["wslc", "start", "new-api"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return jsonify({"success": True, "message": "已发送启动命令"})
    except Exception as exc:
        return jsonify({"success": False, "message": str(exc)})


if __name__ == "__main__":
    os.makedirs("static", exist_ok=True)
    app.run(host="0.0.0.0", port=5000, debug=True)
