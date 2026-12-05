"""双色提花返工 Flask 应用。

防陈旧结果机制
==============
图样有单调递增的 version：任何会改变指引的操作（录入/拆除实录、改浮线限制）
都会使 version+1，并清空已采纳的旧方案。后台求解任务提交时记录当时的
version，完成后只有 version 仍一致才写入结果；前端轮询时也核对本地
version，迟到的旧结果不会恢复旧指引。

渐进拆行提示（返工页优化）
==========================
完整针位方案受 ``SOLVE_DELAY`` 等影响可能较慢，但“先拆哪些行”可以用
:func:`app.solver.diagnose_hints` 立即算出，并签发带 ``hint_id`` 的提示。
织工可在完整方案出图前按提示逐行报拆：

- ``POST /api/patterns/<id>/hints`` 立即签发提示（含首违规到末行的必拆区间
  与已证实必拆链，报拆顺序为末行优先）。
- ``POST /api/patterns/<id>/unravel-hint`` 凭 ``hint_id`` + 目标行报拆；
  服务器只接受**仍有效**且**指向当前末行**的提示，成功后立即删除实录、
  版本 +1，并返回基于剩余实录的新提示。
- 求解任务与提示链共享一个 session：提示驱动的报拆会把新版本登记为
  “已授权变更”，慢任务结束时按**当前剩余实录**重算并采纳完整方案；
  其他实录改动（手工录入/重录/普通报拆）或 L 变化会作废全部旧提示与
  session，迟到方案按 stale 丢弃。
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from flask import Flask, jsonify, render_template, request

from . import db as dbmod
from .solver import (
    GridError,
    SolveError,
    diagnose_hints,
    gaps_from_mask,
    grid_symbols,
    legal_tuck_gaps,
    mask_from_gaps,
    parse_grid,
    row_segments,
    solve,
)

DB_PATH = os.environ.get("JACQUARD_DB", os.path.join(os.getcwd(), "data", "jacquard.db"))
# 模拟求解耗时（秒），仅用于演示/测试“求解期间交错报拆”，默认不延时
SOLVE_DELAY = float(os.environ.get("SOLVE_DELAY", "0"))

executor = ThreadPoolExecutor(max_workers=4)
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()

# hint_id -> {"hint": dict, "alive": bool, "reason": str|None}
_hint_store: dict[str, dict] = {}
_hint_lock = threading.Lock()
# pattern_id -> 当前求解 session（提示驱动报拆会登记 guided_versions）
_sessions: dict[int, dict] = {}
_session_lock = threading.Lock()


def create_app() -> Flask:
    app = Flask(__name__)
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    dbmod.init_db(DB_PATH)

    # ---------- 序列化 ----------
    def pattern_state(conn, pid: int) -> dict:
        pat = dbmod.get_pattern(conn, pid)
        if pat is None:
            raise KeyError(pid)
        grid = parse_grid(pat["grid_text"])
        records = dbmod.get_records(conn, pid)
        masks = [records.get(r, 0) for r in range(pat["height"])]
        rows = []
        for r, row in enumerate(grid):
            segs = row_segments(row)
            rows.append({
                "index": r,
                "cells": row,
                "segments": [[a, b] for a, b in segs],
                "legal_gaps": legal_tuck_gaps(row),
                "recorded_gaps": gaps_from_mask(masks[r], pat["width"]),
                "recorded_mask": masks[r],
                "woven": r in records,
            })
        woven_count = len(records)
        sol_row = dbmod.get_solution(conn, pid)
        return {
            "id": pid,
            "grid_text": pat["grid_text"],
            "grid": grid,
            "symbols": pat["symbols"],
            "width": pat["width"],
            "height": pat["height"],
            "max_float": pat["max_float"],
            "version": pat["version"],
            "rows": rows,
            "woven_count": woven_count,
            "solution": sol_row,
        }

    # ---------- 渐进拆行提示 ----------
    def issue_hint(pid: int, state: dict, job_id: str | None = None) -> dict:
        """基于当前实录立即签发一条拆行提示（快速诊断，不含针位方案）。"""
        diag = diagnose_hints(
            state["grid"], state["max_float"],
            [r["recorded_mask"] for r in state["rows"]],
            [r["woven"] for r in state["rows"]],
        )
        hid = f"h{pid}-v{state['version']}-{uuid4().hex[:10]}"
        hint = {
            "hint_id": hid,
            "pid": pid,
            "version": state["version"],
            "job_id": job_id,
            **diag,
            "current_last_row": max(
                (r["index"] for r in state["rows"] if r["woven"]), default=None
            ),
        }
        with _hint_lock:
            _hint_store[hid] = {"hint": hint, "alive": True, "reason": None}
        return hint

    def invalidate_hints(pid: int, reason: str) -> None:
        """其他实录改动 / L 变化：作废该图样全部未用提示与求解 session。"""
        with _hint_lock:
            for rec in _hint_store.values():
                if rec["hint"]["pid"] == pid and rec["alive"]:
                    rec["alive"] = False
                    rec["reason"] = reason
        with _session_lock:
            sess = _sessions.get(pid)
            if sess is not None:
                sess["alive"] = False
                sess["invalid_reason"] = reason

    def register_guided_version(pid: int, new_version: int) -> dict | None:
        """提示驱动报拆成功后，把新版本登记进当前求解 session。"""
        with _session_lock:
            sess = _sessions.get(pid)
            if sess is None or not sess.get("alive"):
                return None
            sess["guided_versions"].append(new_version)
            job_id = sess["job_id"]
        with _jobs_lock:
            job = _jobs.get(job_id)
            if job is not None:
                job.setdefault("guided_versions", []).append(new_version)
        return sess

    # ---------- 后台任务 ----------
    def run_job(job_id: str, pid: int, version: int, session: dict) -> None:
        delay = SOLVE_DELAY
        if delay > 0:
            time.sleep(delay)
        try:
            with closing(dbmod.get_db(DB_PATH)) as conn:
                pat = dbmod.get_pattern(conn, pid)
                if pat is None:
                    with _jobs_lock:
                        _jobs[job_id].update(status="error", error="图样已被删除")
                    return
                cur_version = pat["version"]
                # 完整方案始终按“求解结束时的剩余实录”计算：
                # 提示驱动的逐行报拆已经实时落库。
                state = pattern_state(conn, pid)
                result = solve(
                    state["grid"], state["max_float"],
                    [r["recorded_mask"] for r in state["rows"]],
                    [r["woven"] for r in state["rows"]],
                )
                with _session_lock:
                    session_alive = bool(session.get("alive"))
                    guided_versions = list(session.get("guided_versions", []))
                allowed_versions = {version} | set(guided_versions)
                adopt = session_alive and cur_version in allowed_versions
                if adopt:
                    dbmod.save_solution(conn, pid, cur_version, result)
                status = "done" if adopt else "stale"
            with _jobs_lock:
                _jobs[job_id].update(
                    status=status,
                    result=result,
                    current_version=cur_version,
                    adopted=adopt,
                    guided_versions=guided_versions,
                )
        except Exception as exc:  # pragma: no cover - 防御性
            with _jobs_lock:
                _jobs[job_id].update(status="error", error=str(exc))

    def enqueue_solve(conn, pid: int) -> tuple[str, dict]:
        state = pattern_state(conn, pid)
        version = state["version"]
        job_id = f"p{pid}-v{version}-{threading.get_ident()}-{len(_jobs)}"
        hint = issue_hint(pid, state, job_id=job_id)
        session = {
            "job_id": job_id,
            "version": version,
            "guided_versions": [],
            "alive": True,
        }
        with _jobs_lock:
            _jobs[job_id] = {"id": job_id, "pattern_id": pid, "version": version,
                             "status": "running", "hint": hint}
        with _session_lock:
            _sessions[pid] = session
        executor.submit(run_job, job_id, pid, version, session)
        return job_id, hint

    # ---------- 页面 ----------
    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/patterns")
    def api_list():
        with closing(dbmod.get_db(DB_PATH)) as conn:
            return jsonify({"patterns": dbmod.list_patterns(conn)})

    @app.post("/api/patterns")
    def api_create():
        data = request.get_json(force=True, silent=True) or {}
        text = data.get("grid_text", "")
        try:
            grid = parse_grid(text)
            symbols = grid_symbols(text)
            limit = int(data.get("max_float", 2))
            if limit < 1:
                raise SolveError("浮线最长跨针数必须为正整数")
        except (GridError, SolveError, TypeError, ValueError) as exc:
            return jsonify({"error": str(exc)}), 400
        with closing(dbmod.get_db(DB_PATH)) as conn:
            pid = dbmod.create_pattern(conn, text, grid, symbols, limit)
            return jsonify(pattern_state(conn, pid)), 201

    @app.get("/api/patterns/<int:pid>")
    def api_get(pid: int):
        with closing(dbmod.get_db(DB_PATH)) as conn:
            try:
                return jsonify(pattern_state(conn, pid))
            except KeyError:
                return jsonify({"error": "图样不存在"}), 404

    @app.patch("/api/patterns/<int:pid>/limit")
    def api_limit(pid: int):
        data = request.get_json(force=True, silent=True) or {}
        try:
            limit = int(data.get("max_float"))
            if limit < 1:
                raise SolveError("浮线最长跨针数必须为正整数")
        except (SolveError, TypeError, ValueError):
            return jsonify({"error": "浮线最长跨针数必须为正整数"}), 400
        with closing(dbmod.get_db(DB_PATH)) as conn:
            if dbmod.get_pattern(conn, pid) is None:
                return jsonify({"error": "图样不存在"}), 404
            conn.execute("DELETE FROM solutions WHERE pattern_id=?", (pid,))
            dbmod.update_max_float(conn, pid, limit)
        # 浮线上限变化使旧提示与在途迟到方案全部失效
        invalidate_hints(pid, f"max_float changed to {limit}")
        with closing(dbmod.get_db(DB_PATH)) as conn:
            return jsonify(pattern_state(conn, pid))

    @app.post("/api/patterns/<int:pid>/rows/<int:r>/record")
    def api_record(pid: int, r: int):
        data = request.get_json(force=True, silent=True) or {}
        gaps = data.get("gaps", [])
        if not isinstance(gaps, list) or not all(isinstance(g, int) for g in gaps):
            return jsonify({"error": "gaps 必须为整数数组（针缝编号）"}), 400
        with closing(dbmod.get_db(DB_PATH)) as conn:
            pat = dbmod.get_pattern(conn, pid)
            if pat is None:
                return jsonify({"error": "图样不存在"}), 404
            if r < 0 or r >= pat["height"]:
                return jsonify({"error": f"行号超出范围 0..{pat['height'] - 1}"}), 400
            records = dbmod.get_records(conn, pid)
            # 逐行连续录入：只能录首条未织行，防止出现实录空洞
            if r not in records and r != len(records):
                return jsonify({
                    "error": f"需从首行起逐行连续录入：下一条应录第 {len(records)} 行，"
                             f"不能跳过中间行直接录第 {r} 行"
                }), 400
            grid = parse_grid(pat["grid_text"])
            try:
                mask = mask_from_gaps(gaps, pat["width"])
            except SolveError as exc:
                return jsonify({"error": str(exc)}), 400
            legal = sum(1 << (g - 1) for g in legal_tuck_gaps(grid[r]))
            # 只拒绝物理上不可能的录入：段边界是天然固线点、缝编号超出针幅。
            # 浮线超限、相邻行同缝等“返工理由”允许如实记录，由求解器判定拆除。
            if mask & ~legal:
                return jsonify({"error": "该针缝是色段边界（天然固线点）或在针幅外，不能藏线"}), 400
            conn.execute("DELETE FROM solutions WHERE pattern_id=?", (pid,))
            dbmod.upsert_record(conn, pid, r, mask)
            state = pattern_state(conn, pid)
        # 任何实录改动（新录/重录修正）都使旧提示与在途方案失效
        invalidate_hints(pid, f"record row {r} changed")
        return jsonify(state)

    def _guided_unravel(pid: int, hint_id, row) -> tuple[dict, int]:
        """校验提示并按提示拆除当前末行。

        返回 ``(响应体, HTTP 状态码)``。成功响应体含
        ``unraveled_row / hint / state``；失败响应体含 ``error/code/state``，
        便于前端退回时直接显示当前实录。
        """
        with _hint_lock:
            rec = _hint_store.get(hint_id) if isinstance(hint_id, str) else None
        with closing(dbmod.get_db(DB_PATH)) as conn:
            pat = dbmod.get_pattern(conn, pid)
            if pat is None:
                return {"error": "图样不存在"}, 404

            def current_state() -> dict:
                return pattern_state(conn, pid)

            if rec is None or rec["hint"]["pid"] != pid:
                return ({"error": "提示不存在或已不属于该图样，旧提示不能入账，请重新获取提示",
                         "code": "hint_invalid", "state": current_state()}, 409)
            hint = rec["hint"]
            if not rec.get("alive"):
                reason = rec.get("reason") or "已被使用或被新提示取代"
                return ({"error": f"提示已失效（{reason}），不能再提交；请按当前实录重新获取提示",
                         "code": "hint_invalid", "state": current_state()}, 409)
            records = dbmod.get_records(conn, pid)
            if not records:
                return ({"error": "没有可拆除的已织行", "code": "no_records",
                         "state": current_state()}, 409)
            last = max(records)
            try:
                row_int = int(row)
            except (TypeError, ValueError):
                return ({"error": "row 必须是行号整数", "code": "bad_row",
                         "state": current_state()}, 400)
            # 入账只认指向“当前末行”的提示：客户端所报行、提示下一步、
            # 数据库当前最大实录行三者必须一致。
            if row_int != last or hint.get("next_row") != last:
                return ({
                    "error": f"该提示指向行 {hint.get('next_row')}，"
                             f"但当前末行实录是行 {last}；提示与当前实录不一致，已拒绝报拆",
                    "code": "target_mismatch",
                    "state": current_state(),
                    "current_last_row": last,
                }, 409)

            conn.execute("DELETE FROM solutions WHERE pattern_id=?", (pid,))
            dbmod.delete_record(conn, pid, last)
            new_state = pattern_state(conn, pid)
            new_version = new_state["version"]

        # 提示驱动的报拆是同一求解流程内的授权变更：登记版本，慢任务
        # 结束时按剩余实录采纳完整方案；同时作废被消费的旧提示并签发新提示。
        sess = register_guided_version(pid, new_version)
        with _hint_lock:
            rec["alive"] = False
            rec["reason"] = "consumed"
        linked_job = sess["job_id"] if sess is not None else hint.get("job_id")
        new_hint = issue_hint(pid, new_state, job_id=linked_job)
        return ({"unraveled_row": last, "hint": new_hint, "state": new_state,
                 "version": new_version}, 200)

    @app.post("/api/patterns/<int:pid>/unravel")
    def api_unravel(pid: int):
        """从末行逐行报拆：移除最大行号的一条实录。

        不带 ``hint_id`` 时为手工普通报拆（作废全部旧提示与在途方案）；
        带 ``hint_id`` 时走提示校验流程，响应额外包含 ``hint``。
        """
        data = request.get_json(force=True, silent=True) or {}
        hint_id = data.get("hint_id")
        if hint_id is not None:
            body, status = _guided_unravel(pid, hint_id, data.get("row"))
            return jsonify(body), status
        with closing(dbmod.get_db(DB_PATH)) as conn:
            pat = dbmod.get_pattern(conn, pid)
            if pat is None:
                return jsonify({"error": "图样不存在"}), 404
            records = dbmod.get_records(conn, pid)
            if not records:
                return jsonify({"error": "没有可拆除的已织行"}), 409
            last = max(records)
            conn.execute("DELETE FROM solutions WHERE pattern_id=?", (pid,))
            dbmod.delete_record(conn, pid, last)
            state = pattern_state(conn, pid)
        # 手工报拆属于“其他实录改动”：旧提示与在途迟到方案一律失效
        invalidate_hints(pid, "manual unravel")
        return jsonify({"unraveled_row": last, **state})

    @app.post("/api/patterns/<int:pid>/hints")
    def api_hints(pid: int):
        """立即签发拆行提示（快速诊断），不等完整求解。"""
        with closing(dbmod.get_db(DB_PATH)) as conn:
            if dbmod.get_pattern(conn, pid) is None:
                return jsonify({"error": "图样不存在"}), 404
            state = pattern_state(conn, pid)
            hint = issue_hint(pid, state)
        return jsonify({"hint": hint, "state": state}), 200

    @app.post("/api/patterns/<int:pid>/unravel-hint")
    def api_unravel_hint(pid: int):
        """凭提示逐行报拆：校验提示有效性与当前末行指向。"""
        data = request.get_json(force=True, silent=True) or {}
        body, status = _guided_unravel(pid, data.get("hint_id"), data.get("row"))
        return jsonify(body), status

    @app.post("/api/patterns/<int:pid>/solve")
    def api_solve(pid: int):
        with closing(dbmod.get_db(DB_PATH)) as conn:
            if dbmod.get_pattern(conn, pid) is None:
                return jsonify({"error": "图样不存在"}), 404
            job_id, hint = enqueue_solve(conn, pid)
            state = pattern_state(conn, pid)
        return jsonify({"job_id": job_id, "hint": hint, "state": state}), 202

    @app.get("/api/jobs/<job_id>")
    def api_job(job_id: str):
        with _jobs_lock:
            job = _jobs.get(job_id)
            if job is None:
                return jsonify({"error": "任务不存在"}), 404
            return jsonify(dict(job))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
