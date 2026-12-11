# Maple_Prompts

Maple Code 的提示词库。这里的每条提示词都带名称、场景和说明，可以在 Maple Code 的「设置 → 对话与上下文 → 提示词」里浏览、下载并设为系统提示词。

所有提示词以 [CC0 1.0](LICENSE) 协议公开，可以自由使用、修改和再分发。Skill 在姊妹仓库 [Maple_Skills](https://github.com/FengQiuFQ/Maple_Skills)，两个库用同一套脚本和审核规则。

## 目录

```
prompts/
  official/            维护者整理的官方提示词
  <GitHub 登录名小写>/   每位作者自己的目录
    <slug>.md
index.json             自动生成的索引，Maple Code 从这里读取列表
library.json           库的种类与审核规则
scripts/library.py     校验、生成索引和自动审核用的脚本（与 Maple_Skills 共用）
```

## 投稿与维护

有三种方式，审核规则相同：

| 方式 | 适合 | 怎么做 |
| --- | --- | --- |
| Maple Code 里投稿 | 大多数人 | 在提示词页面连接 GitHub 账号，填写后提交。应用会自动 fork 本仓库、提交文件并发起合并请求，审核状态显示在「我的提示词」里。 |
| 合并请求 | 熟悉 Git | 在 `prompts/<你的登录名小写>/` 下新增 `<slug>.md`，发起合并请求。 |
| Issue 表单 | 不想用 Git | 用「投稿提示词」模板新建 Issue，维护者审核后自动收录。 |

- **新增**的提示词由维护者审核，通过后合并。
- 作者**修改或删除**自己目录下已收录的提示词，校验通过后自动合并，几分钟后索引更新。
- 校验没通过时，机器人会在合并请求里逐条列出原因，修改后再推送即可，Maple Code 里也会显示这些原因。
- 维护者在 Maple Code 里连接 GitHub 账号后，可以直接在「待审核」里查看投稿内容，通过并合并、退回修改或关闭。

文件格式、场景和长度限制见 [CONTRIBUTING.md](CONTRIBUTING.md)。

维护者可在 `prompts/anonymous/` 收录匿名条目，应用内作者显示为“匿名”。`library.json` 的 `pinned` 列表按条目 ID 指定置顶顺序，其余条目保持原有排序。

## 索引格式

`index.json` 由 `build-index` 工作流在主分支变化后生成：

```json
{
  "schema": 1,
  "kind": "prompts",
  "generated_at": "2026-12-10T08:00:00+00:00",
  "commit": "生成索引时的提交",
  "repository": "FengQiuFQ/Maple_Prompts",
  "scenarios": ["general", "coding", "..."],
  "count": 10,
  "items": [
    {
      "id": "official/general-assistant",
      "author": "official",
      "slug": "general-assistant",
      "name": "通用助手",
      "scenario": "general",
      "description": "……",
      "tags": ["日常", "问答"],
      "language": "zh-CN",
      "path": "prompts/official/general-assistant.md",
      "chars": 356,
      "sha256": "正文 UTF-8 编码后的 SHA-256",
      "updated_at": "2026-12-10T08:00:00+00:00"
    }
  ]
}
```

正文从 `https://raw.githubusercontent.com/<repository>/<commit>/<path>` 下载，固定在生成索引时的提交上。正文是头信息结束的 `---` 之后的内容，统一换行为 `\n` 并去掉首尾空白，`sha256` 按这段文字计算。官方提示词排在前面，其余按更新时间从新到旧。

## 本地校验

只需要 Python 3.10 以上，不依赖第三方包：

```sh
python3 scripts/library.py check            # 校验全部提示词
python3 scripts/library.py build            # 生成 index.json（需要在 Git 仓库里运行）
```
