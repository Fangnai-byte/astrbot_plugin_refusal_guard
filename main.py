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

import re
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

            logger.info(
                "[refusal_guard] 命中拒答（%s），清理触发它的消息：%r", marker, user_text[:40]
            )
            action = str(_cfg(self.config, "refusal_action", "mask") or "mask").strip().lower()
            if action not in ("mask", "delete", "off"):
                action = "mask"
            mask = str(_cfg(self.config, "refusal_mask", "[已过滤]") or "[已过滤]")
            if user_text and action != "off":
                if _as_bool(_cfg(self.config, "purge_conversation", True), True):
                    await self._mask_in_history(event, user_text, action, mask)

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

    # ---------------- 清理（只走官方接口）

    async def _mask_in_history(self, event, user_text: str, action: str, mask: str) -> None:
        """把触发拒答的那条用户消息从会话历史里掩掉或删掉。

        只通过 ConversationManager 读写历史（get_conversation + update_conversation），
        不碰底层数据库文件，也不动别的插件的库。
        """
        manager = getattr(self.context, "conversation_manager", None)
        if manager is None:
            logger.debug("[refusal_guard] 拿不到 conversation_manager，跳过历史处理")
            return
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not umo:
            return
        try:
            cid = await manager.get_curr_conversation_id(umo)
            if not cid:
                return
            conv = await manager.get_conversation(umo, cid)
            history = list(getattr(conv, "history", None) or [])
            if not history:
                return

            changed = False
            for i in range(len(history) - 1, -1, -1):
                item = history[i]
                if not isinstance(item, dict) or item.get("role") != "user":
                    continue
                if not self._contains(item, user_text):
                    continue
                if action == "delete":
                    history.pop(i)
                else:
                    history[i] = self._masked_item(item, mask)
                changed = True
                break

            if not changed:
                return
            await manager.update_conversation(umo, cid, history=history)
            logger.info(
                "[refusal_guard] 已%s会话历史里的 1 条消息",
                "删除" if action == "delete" else "掩码",
            )
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[refusal_guard] 会话历史处理失败: {e}")

    @staticmethod
    def _masked_item(item: dict, mask: str) -> dict:
        """把一条消息的正文换成占位符，结构保持不变。"""
        out = dict(item)
        content = item.get("content")
        if isinstance(content, str):
            out["content"] = mask
        elif isinstance(content, list):
            out["content"] = [
                {**part, "text": mask}
                if isinstance(part, dict) and part.get("text")
                else part
                for part in content
            ] or [{"type": "text", "text": mask}]
        else:
            out["content"] = mask
        return out

    @staticmethod
    def _contains(item: dict, needle: str) -> bool:
        """这条消息里有没有 needle。content 可能是块数组，也可能是纯字符串。"""
        content = item.get("content")
        if isinstance(content, str):
            return needle in content
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and needle in str(part.get("text", "")):
                    return True
            return False
        return False
