# 更新日志

## [0.1.1] - 2026-12-01

### 变更
- 会话历史只通过 `ConversationManager`（`get_conversation` / `update_conversation`）读写，
  不再自己连 `data_v4.db` 改 `conversations.content`
- 移除对 `platform_message_history` 的直接删改
- 移除对其它插件记忆库（`short_term`）的直接改写
- `blocked_words_file` 默认值改为空，回退到插件数据目录下的 `blocked.txt`

### 原因
- 插件市场审核指出直接操作底层数据库与其它插件数据不合规
