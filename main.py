# -*- coding: utf-8 -*-
"""违禁词拒答守卫：模型回 refusal 时，把那条消息从上下文里摘掉。

背景：DeepSeek 侧对违禁词会返回 `unsupported stop reason refusal`，AstrBot 把它
当错误往群里发一句「⚠️ agent 处理出错」。更麻烦的是，触发它的那条用户消息已经在
对话上下文里了，后面每轮都会被一起发上去。

这个插件做两件事：
1. 把那条报错文案换成人话，别让群里看到"agent 处理出错"
2. 把触发它的用户消息从 AstrBot 的会话记录、以及其它记忆插件的短期缓冲里删掉，
   避免它继续污染后续请求
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from astrbot.api.message_components import Plain

PLUGIN_NAME = "astrbot_plugin_refusal_guard"

DEFAULT_PATTERNS = (
    "unsupported stop reason refusal",
    "agent 处理出错",
)


def _cfg(config, key, default=None):
    try:
        value = config.get(key, default)
    except Exception:
        return default
    return default if value is None else value


def _as_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on", "开", "是"}


def _as_int(value, default: int, lo: int, hi: int) -> int:
    try:
        n = int(value)
    except Exception:
        n = default
    return max(lo, min(hi, n))


def _event_text(event) -> str:
    """取这条事件的用户文本，兼容不同版本的事件对象。"""
    try:
        getter = getattr(event, "get_message_str", None)
        if callable(getter):
            return (getter() or "").strip()
    except Exception:
        pass
    return (getattr(event, "message_str", "") or "").strip()


def _data_root() -> Path:
    """AstrBot 的 data 目录。"""
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        return Path(get_astrbot_data_path())
    except Exception:
        pass
    # 兜底：本文件位于 <AstrBot>/data/plugins/<插件>/
    return Path(__file__).resolve().parents[2]


class _WordList:
    """本地违禁词表，按 mtime 缓存。命中就本地拦下，别再送去让模型拒答。"""

    def __init__(self, path: Path):
        self.path = path
        self._mtime = 0.0
        self._words: list[str] = []

    def words(self) -> list[str]:
        try:
            mtime = self.path.stat().st_mtime
        except Exception:
            return self._words
        if mtime == self._mtime:
            return self._words
        try:
            text = self.path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return self._words
        self._words = [w.strip() for w in text.splitlines() if w.strip()]
        self._mtime = mtime
        return self._words

    def hit(self, text: str) -> str:
        low = (text or "").lower()
        if not low:
            return ""
        for word in self.words():
            w = word.lower()
            if not w:
                continue
            if w.isascii():
                # 英文词按边界匹配，避免 "cat" 命中 "concatenate"
                import re as _re

                if _re.search(rf"(?<![a-z0-9]){_re.escape(w)}(?![a-z0-9])", low):
                    return word
            elif w in low:
                return word
        return ""

    def mask(self, text: str, char: str = "＊") -> str:
        """把命中的词替换掉。ASCII 词按边界换，中文按出现位置换。"""
        import re as _re

        out = text or ""
        for word in self.words():
            w = word.strip()
            if not w:
                continue
            if w.isascii():
                out = _re.sub(
                    rf"(?<![a-z0-9]){_re.escape(w)}(?![a-z0-9])",
                    char * len(w),
                    out,
                    flags=_re.IGNORECASE,
                )
            else:
                out = out.replace(w, char * len(w))
        return out


@register(PLUGIN_NAME, "Fangnai-byte", "模型回 refusal 时，把那条消息从上下文里摘掉，别让它在后面每轮重复触发", "0.1.0")
class RefusalGuard(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self._blocklist = _WordList(self._blocklist_path())

    # ---------------- 配置

    @property
    def patterns(self) -> list[str]:
        raw = _cfg(self.config, "patterns", list(DEFAULT_PATTERNS))
        if isinstance(raw, str):
            raw = [x.strip() for x in re.split(r"[,\n]", raw) if x.strip()]
        return [str(x) for x in raw if str(x).strip()]

    def _hit(self, text: str) -> str:
        low = (text or "").lower()
        for p in self.patterns:
            if p.lower() in low:
                return p
        return ""


    def _blocklist_path(self) -> Path:
        raw = str(_cfg(self.config, "blocked_words_file", "") or "").strip()
        if raw:
            return Path(raw)
        return _data_root() / "plugin_data" / PLUGIN_NAME / "blocked.txt"

    @filter.event_message_type(filter.EventMessageType.ALL, priority=50)
    async def on_blocked_message(self, event: AstrMessageEvent):
        """在消息进入下游（记忆、历史、LLM）之前，把违禁词剥掉。

        默认是「替换成占位符，照常对话」——这样别人装不装星尘手账都无所谓，
        模型根本收不到那个词，也就不会拒答。关掉 mask 才退回原来的「拦下不回」。
        """
        if not _as_bool(_cfg(self.config, "blocked_enabled", True), True):
            return
        try:
            text = _event_text(event)
            # 只看 event.message_str 不够：引用消息的原文在 Reply 里，
            # 「回复一条含敏感词的消息」这条路要一起扫，否则照样送进 prompt。
            probe = text + " " + self._chain_text(event)
            if not probe.strip():
                return
            hit = self._blocklist.hit(probe)
            if not hit:
                return
            if _as_bool(_cfg(self.config, "mask_enabled", True), True):
                char = str(_cfg(self.config, "mask_char", "＊") or "＊")[:1]
                self._write_back(event, char)
                logger.info(
                    "[refusal_guard] 本地剥离违禁词 %d 个字，消息继续往下走", len(hit)
                )
                return
            logger.info("[refusal_guard] 本地命中违禁词，已拦下不送模型")
            event.should_call_llm(True)
            reply = str(_cfg(self.config, "blocked_reply", "") or "").strip()
            if reply:
                yield event.plain_result(reply)
            event.stop_event()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[refusal_guard] 违禁词处理失败: {e}")

    @staticmethod
    def _chain_text(event) -> str:
        """把消息链里所有可读文本拼起来，含多层引用的原文。"""
        parts: list[str] = []

        def walk(comp, depth: int = 0) -> None:
            if comp is None or depth > 4:
                return
            for field in ("text", "message_str"):
                val = getattr(comp, field, None)
                if isinstance(val, str) and val:
                    parts.append(val)
            for inner in getattr(comp, "chain", None) or []:
                if inner is not comp:
                    walk(inner, depth + 1)

        holder = getattr(event, "message_obj", None)
        for comp in getattr(holder, "message", None) or []:
            walk(comp)
        return " ".join(parts)

    def _write_back(self, event, char: str) -> None:
        """把每个组件、以及事件级文本，各自按词表剥一遍。

        逐组件处理而不是套用整段结果：链里可能有多段文字，整段替换对不上。
        """
        try:
            event.message_str = self._blocklist.mask(_event_text(event), char)
        except Exception:
            pass
        holder = getattr(event, "message_obj", None)
        if holder is None:
            return
        try:
            holder.message_str = self._blocklist.mask(
                str(getattr(holder, "message_str", "") or ""), char
            )
        except Exception:
            pass
        for comp in getattr(holder, "message", None) or []:
            self._mask_component(comp, char)

    def _mask_component(self, comp, char: str, depth: int = 0) -> None:
        """剥一个组件；引用消息的原文还要单独处理。

        `Reply.text` 是废弃字段（恒为空串），真正的引用原文在
        `Reply.message_str` 和 `Reply.chain` 里，而 AstrBot 会把它拼进 prompt。
        """
        if depth > 3:
            return
        txt = getattr(comp, "text", None)
        if isinstance(txt, str) and txt:
            try:
                comp.text = self._blocklist.mask(txt, char)
            except Exception:
                pass
        quoted = getattr(comp, "message_str", None)
        if isinstance(quoted, str) and quoted:
            try:
                comp.message_str = self._blocklist.mask(quoted, char)
            except Exception:
                pass
        for inner in getattr(comp, "chain", None) or []:
            if inner is not comp:
                self._mask_component(inner, char, depth + 1)

    # ---------------- 钩子

    @filter.on_decorating_result()
    async def on_result(self, event: AstrMessageEvent):
        if not _as_bool(_cfg(self.config, "enabled", True), True):
            return
        try:
            result = event.get_result()
            if result is None:
                return
            chain = getattr(result, "chain", None) or []
            texts = [str(getattr(c, "text", "") or "") for c in chain]
            joined = "\n".join(t for t in texts if t)
            marker = self._hit(joined)
            if not marker:
                return

            user_text = _event_text(event)
            window = _as_int(_cfg(self.config, "window_minutes", 10), 10, 1, 1440)
            cutoff = time.time() - window * 60

            logger.info(
                "[refusal_guard] 命中拒答（%s），清理触发它的消息：%r", marker, user_text[:40]
            )
            action = str(_cfg(self.config, "refusal_action", "mask") or "mask").strip().lower()
            if action not in ("mask", "delete", "off"):
                action = "mask"
            mask = str(_cfg(self.config, "refusal_mask", "[已过滤]") or "[已过滤]")
            if user_text and action != "off":
                if _as_bool(_cfg(self.config, "purge_conversation", True), True):
                    self._purge_conversation(event, user_text, cutoff, action, mask)
                if _as_bool(_cfg(self.config, "purge_platform_history", True), True):
                    self._purge_platform_history(event, user_text, cutoff, action, mask)
                if _as_bool(_cfg(self.config, "purge_diary", True), True):
                    self._purge_diary(user_text, cutoff, action, mask)

            await self._replace_text(result, chain, user_text)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[refusal_guard] 处理失败: {e}")

    async def _replace_text(self, result, chain, user_text: str):
        """把「⚠️ agent 处理出错…」换成人话，其余文字段清空。"""
        replacement = str(_cfg(self.config, "replacement", "") or "").strip()
        if not replacement:
            return
        # 不看组件类型，只看有没有 text：不同版本链里的组件类不完全一样
        textful = [c for c in chain if hasattr(c, "text")]
        if not textful:
            chain.insert(0, Plain(replacement))
            return
        first = textful[0]
        first.text = replacement
        for comp in textful[1:]:
            try:
                comp.text = ""
            except Exception:
                pass

    # ---------------- 清理

    def _purge_conversation(self, event, user_text: str, cutoff: float,
                            action: str = "delete", mask: str = "[已过滤]") -> None:
        """从 conversations.content 里删掉触发拒答的那条 user 消息。"""
        db = _data_root() / "data_v4.db"
        if not db.exists():
            return
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        try:
            with sqlite3.connect(f"file:{db.as_posix()}?mode=rw", uri=True, timeout=5) as con:
                con.row_factory = sqlite3.Row
                row = con.execute(
                    "select inner_conversation_id, content from conversations "
                    "where user_id = ? order by updated_at desc limit 1",
                    (umo,),
                ).fetchone()
                if not row:
                    return
                items = json.loads(row["content"] or "[]")
                kept, touched = [], 0
                for item in items:
                    if touched == 0 and item.get("role") == "user" and self._contains(item, user_text):
                        touched = 1
                        if action == "mask":
                            kept.append(self._masked_item(item, mask))
                            continue
                        continue          # delete 模式：整条丢掉
                    kept.append(item)
                if not touched:
                    return
                con.execute(
                    "update conversations set content = ?, updated_at = datetime('now') "
                    "where inner_conversation_id = ?",
                    (json.dumps(kept, ensure_ascii=False), row["inner_conversation_id"]),
                )
                con.commit()
            logger.info("[refusal_guard] 已从 conversations 摘掉 1 条")
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[refusal_guard] conversations 清理失败: {e}")

    @staticmethod
    def _masked_item(item: dict, mask: str) -> dict:
        """把一条消息的正文换成占位符，结构保持不变（保留轮次）。"""
        out = dict(item)
        content = item.get("content")
        if isinstance(content, str):
            out["content"] = mask
        elif isinstance(content, list):
            # 一条消息可能被拆成多个 text part，全都换，别只换第一段
            new_parts = [
                {**part, "text": mask}
                if isinstance(part, dict) and part.get("text")
                else part
                for part in content
            ]
            out["content"] = new_parts or [{"type": "text", "text": mask}]
        else:
            out["content"] = mask
        return out

    @staticmethod
    def _contains(item: dict, needle: str) -> bool:
        """这条消息里有没有 needle。

        content 有两种形状：块数组（`[{"type":"text","text":…}]`）和纯字符串。
        真实库里两种都有，只处理前者会静默漏删。
        """
        content = item.get("content")
        if isinstance(content, str):
            return needle in content
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and needle in str(part.get("text", "")):
                    return True
            return False
        return False

    def _purge_platform_history(self, event, user_text: str, cutoff: float,
                                action: str = "delete", mask: str = "[已过滤]") -> None:
        """删消息历史表里的那一行。

        注意 created_at 存的是 UTC（`datetime('now')` 的格式），不能拿本地时间直接比，
        所以取回来在 Python 里解析再比。
        """
        db = _data_root() / "data_v4.db"
        if not db.exists():
            return
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        sender = str(event.get_sender_id() or "")
        removed = 0
        try:
            with sqlite3.connect(f"file:{db.as_posix()}?mode=rw", uri=True, timeout=5) as con:
                rows = con.execute(
                    "select id, created_at, content from platform_message_history "
                    "where user_id = ? and sender_id = ?",
                    (umo, sender),
                ).fetchall()
                for rid, created, content in rows:
                    if self._ts_of(created) < cutoff:
                        continue
                    # content 是按 ensure_ascii=True 落库的，中文全是 \uXXXX，
                    # 直接拿原文比永远不命中。先解成 dict 再按可读形式重新序列化。
                    try:
                        hay = json.dumps(json.loads(content), ensure_ascii=False)
                    except Exception:
                        hay = str(content)
                    if user_text[:40] not in hay:
                        continue
                    if action == "mask":
                        # 保留原 content 里的其它键（agent_stats 之类），只把正文换掉
                        try:
                            payload = json.loads(content)
                            if not isinstance(payload, dict):
                                payload = {"type": "user", "message": mask}
                        except Exception:
                            payload = {"type": "user", "message": mask}
                        for key in ("message", "text", "content"):
                            if key in payload:
                                payload[key] = mask
                        if "message" not in payload and "text" not in payload:
                            payload["message"] = mask
                        con.execute(
                            "update platform_message_history set content = ? where id = ?",
                            (json.dumps(payload, ensure_ascii=False), rid),
                        )
                    else:
                        con.execute("delete from platform_message_history where id = ?", (rid,))
                    removed += 1
                con.commit()
            if removed:
                logger.info(f"[refusal_guard] 已从 platform_message_history 删 {removed} 行")
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[refusal_guard] platform_message_history 清理失败: {e}")

    @staticmethod
    def _ts_of(text: str) -> float:
        """把库里的 `YYYY-MM-DD HH:MM:SS(.ffffff)` 当 UTC 转成时间戳。"""
        import datetime as _dt

        try:
            s = str(text)[:26]
            fmt = "%Y-%m-%d %H:%M:%S.%f" if "." in s else "%Y-%m-%d %H:%M:%S"
            return _dt.datetime.strptime(s, fmt).replace(tzinfo=_dt.timezone.utc).timestamp()
        except Exception:
            return 0.0

    def _purge_diary(self, user_text: str, cutoff: float,
                     action: str = "delete", mask: str = "[已过滤]") -> None:
        """顺手处理其它记忆插件的短期缓冲。

        不点名某个插件：扫 `plugin_data/*/smart_memory/*.db`，哪个库里有
        `short_term` 表就动哪个，没装就自然跳过。
        """
        root = _data_root() / "plugin_data"
        if not root.exists():
            return
        total = 0
        for db in root.glob("*/smart_memory/memory_*.db"):
            try:
                with sqlite3.connect(f"file:{db.as_posix()}?mode=rw", uri=True, timeout=5) as con:
                    has = con.execute(
                        "select count(*) from sqlite_master where type='table' and name='short_term'"
                    ).fetchone()[0]
                    if not has:
                        continue
                    if action == "mask":
                        cur = con.execute(
                            "update short_term set content = ? "
                            "where content in (?, ?) and created_at >= ?",
                            (mask, user_text, user_text[:500], cutoff),
                        )
                    else:
                        cur = con.execute(
                            "delete from short_term where content in (?, ?) and created_at >= ?",
                            (user_text, user_text[:500], cutoff),
                        )
                    con.commit()
                    total += cur.rowcount or 0
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[refusal_guard] {db.name} 清理失败: {e}")
        if total:
            logger.info(f"[refusal_guard] 已处理记忆插件短期缓冲 {total} 行")

