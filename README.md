# 拒答守卫

![logo](logo.png)

群里有人发敏感词，DeepSeek 那边会拒绝生成，流里带回 `unsupported stop reason refusal`，AstrBot 把这条错误原样报出去，群里看到的是

```
⚠️ agent 处理出错：DeepSeek Messages stream: unsupported stop reason refusal
```

更麻烦的是那条消息已经在对话上下文里，后面几轮都会一起送上去，于是一直炸

这个插件干两件事：把词在进上下文之前剥掉，剥不掉（词表没收录）就在拒答之后把那条消息掩掉

## 两条路

**事前剥离，主力** 本地词表命中，就把词换成占位符再放行，记忆、历史、prompt 拿到的都是掩码版本，模型根本收不到原词，也就没得拒

```
原文     @BOT 五个字的词
进模型   @BOT ＊＊＊＊＊
```

实测过一次：模型看到星号，回「你发的什么啊，全是星号看不清」，正常对话，没有报错

**事后兜底** 词表没收录的词照样会触发拒答，这时候把报错换成一句人话，同时处理那条消息，默认是掩掉不是删掉，把正文换成 `[已过滤]`，轮次保留，下轮上下文结构不会断

## 掩掉还是删掉

`refusal_action` 三个值

| 值 | 行为 |
| --- | --- |
| `mask`（默认） | 正文换成 `[已过滤]`，条目留在库里 |
| `delete` | 整条删掉 |
| `off` | 只换文案，不动数据 |

掩掉的好处是下一轮模型还能看到「这里有一条被过滤的消息」，不会因为少一轮而困惑，代价是库里会留着 `[已过滤]` 这种占位行，那是预期，不是数据烂了

## 配置

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | true | 总开关 |
| `blocked_enabled` | true | 是否用本地词表拦 |
| `blocked_words_file` | 插件数据目录下 blocked.txt | 一行一个词 |
| `mask_enabled` | true | 命中后剥离还是整条拦下 |
| `mask_char` | ＊ | 占位符，按词长重复 |
| `blocked_reply` | 这个我接不上，换个话题吧 | 关掉剥离时回什么 |
| `patterns` | 两条 | 哪些报错算拒答 |
| `replacement` | 这条我接不上，换个说法吧 | 报错文案换成什么 |
| `refusal_action` | mask | 见上表 |
| `refusal_mask` | [已过滤] | mask 模式的占位文本 |
| `purge_conversation` | true | 处理会话记录 |
| `purge_platform_history` | true | 处理消息历史表 |
| `purge_diary` | true | 处理记忆类插件的短期缓冲（自动发现，没装就跳过） |
| `window_minutes` | 10 | 只动这个时间窗内的消息 |

词表按 mtime 缓存，改完不用重启，英文词按词边界匹配，`cat` 不会误伤 `concatenate`，中文按包含匹配

## 几个实现上的坑

**历史表里中文是转义的** `platform_message_history.content` 用 `ensure_ascii=True` 落库，中文全是 `\uXXXX`，拿原文去比永远不命中，得先 `json.loads` 再 `dumps(ensure_ascii=False)`，这条最初写错，中文消息一条都删不掉，还不报错

**引用消息的原文不在 `text` 里** `Reply.text` 是废弃字段，恒为空串，真正的引用原文在 `Reply.message_str` 和 `Reply.chain`，AstrBot 会把它拼进 prompt，所以命中判定和剥离都得递归进去

**记忆库会截断** 多数记忆插件写库时把正文截到 500 字，匹配时要拿 `user_text[:500]` 一起比，否则长消息永远对不上

**时间是 UTC** 库里 `created_at` 是 `datetime('now')` 的 UTC 格式，和本地时间直接比会差 8 小时，窗口判错

## 边界

这一轮该失败还是会失败，插件管不了模型的判断，只保证内容不留在上下文里

记忆类插件的长期记忆不做处理（那张表各插件结构不同），要清得单独写

词表只覆盖已知词，新词加到 `blocked.txt` 就行

## 安装

丢进 `data/plugins/`，重启 AstrBot，词表文件放在 `data/plugin_data/astrbot_plugin_refusal_guard/blocked.txt`，一行一个
