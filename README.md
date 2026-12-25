# AnkiSync

把当前 Anki 账户备份到本机，按需通过 SSH 推送到 GitHub 私有仓库。在另一台电脑获取副本时，无需转换成 Markdown，也无需安装 AnkiConnect 或 AnkiOps。

[下载 AnkiSync v0.1.0](https://github.com/Randonee1/AnkiSync/releases/download/v0.1.0/AnkiSync-0.1.0.ankiaddon) · [下载校验工具](https://github.com/Randonee1/AnkiSync/releases/download/v0.1.0/ankisync-check.pyz) · [版本说明](https://github.com/Randonee1/AnkiSync/releases/tag/v0.1.0)

> **此公开仓库只发布插件。** 请另建私有仓库存放个人备份，切勿把学习数据库提交到本项目。

## 快速开始

1. 在 Anki 桌面端打开 **工具 → 插件 → 从文件安装**，选择下载的 `AnkiSync-0.1.0.ankiaddon`，退出并重新打开 Anki。需要 Git 和 Anki 25.02.7 或更高版本。已在 macOS 的 Anki 25.02.7 上验证。
2. 打开要备份的账户，保存正在编辑的卡片，等 AnkiWeb 和媒体同步结束。
3. 进入 **工具 → AnkiSync · 备份与历史…**，点 **创建本地备份**。仓库地址可以留空。没有变化时会沿用已有版本。
4. 选中历史版本，点 **导出所选版本…**，在 Anki 数据目录外选择上级文件夹。AnkiSync 会创建一个带版本号的新目录，校验后打开。这里可以直接检查数据库和媒体。

本地记录按账户路径隔离。Mac 默认保存在 `~/Library/Application Support/AnkiSync/<账户路径标识>/history.git`。这是 Git 裸仓库，使用面板导出可直接阅读的文件。面板列出最近 100 次提交，较早版本仍留在 Git 历史。重命名账户或更换数据目录会使用新的存储位置。

## 首次推送到 GitHub

- 为每个账户建立一个独立的**空私有仓库**，例如 `anki-data`。不要预先添加 README、许可证或 .gitignore。插件使用 `main` 分支。
- 确认 `ssh -T git@github.com` 可以使用正确身份登录，已核实 SSH 主机密钥，密钥在 SSH Agent 或 macOS 钥匙串中可用。插件不收集密码和 Token。
- 填入 `用户名/仓库名`、GitHub 网页地址或 SSH 地址，点 **备份并推送**。三个格式都通过 SSH 传输。请在确认框核对账户与仓库。
- AnkiSync 会先保存本地快照，再通过 GitHub 匿名 API 检查可见性。公开可读的仓库会被拦截。匿名查询返回 404 后才继续用 SSH 访问，这也可能表示仓库不存在。网络、权限或限流错误不会删除已保存的本地版本。
- **下载副本…** 通过 SSH 读取远端 main 最新版本，写入新目录。下载不会更新本地备份历史或覆盖当前账户。远端 main 有本地历史之外的提交时，推送会停止。请保留双方副本，核对后选择要继续维护的数据源。v0.1 不合并数据库，也不强制推送。

**隐私提示**　v0.1 手动推送当前账户的整个本地备份历史。SSH 加密传输，仓库内的数据库、媒体和清单没有额外加密。可读仓库的人可以看到笔记、复习记录、文件名和插件清单，也可能从旧版本找回已删除内容。确认私有性和成员权限后再推送。保持原有 AnkiWeb 学习同步即可。

## 四项备份内容

```text
manifest.json
addons/installed.json
profiles/<profile>/collection.anki2
profiles/<profile>/collection.media/
```

| 项目 | 包含的信息 |
| --- | --- |
| 学习数据库 | 使用 SQLite 在线备份接口生成独立快照，保留已提交的卡片、笔记、牌组、模板、复习历史和调度状态。源库以只读模式打开 |
| 媒体目录 | 当前账户的图片、音频、字体、样式等文件，包括以下划线开头的资源。Git 复用未变化的文件对象 |
| 插件清单 | 当前 Anki 安装中的插件 ID、名称、版本、更新时间与启用状态。作者未提供版本号时为 null。不会上传插件源码、配置或用户文件 |
| 备份清单 | 格式及软件版本、系统、账户名、时间、统计数字，以及数据库、插件清单与每个媒体文件的 SHA-256 校验值 |

排除 `prefs21.db`、媒体索引、WAL 和 SHM 旁文件、旧备份、日志、回收站及 Finder 元数据。媒体目录出现符号链接、特殊文件、跨平台路径冲突或备份期间被修改时会停止，保留上一次有效版本。空媒体目录在导出和生成开发副本时自动创建。校验值可发现缺失或误改，无法证明数据来源，仅读取自己信任的仓库。

## 在 Linux 服务器上创建开发副本

需要 Git、Python 3.9+（包含标准库 sqlite3），以及目标私有仓库的读取权限。Linux 端不需要图形界面。将下载的 `ankisync-check.pyz` 放入服务器的用户主目录。例如在下载目录运行以下命令，将 `USER@HOST` 替换为服务器的登录地址。

```sh
scp ankisync-check.pyz USER@HOST:~/
```

在服务器上将 `OWNER` 换成仓库所有者。开发副本目标目录必须尚未存在。

```sh
umask 077
git clone --branch main git@github.com:OWNER/anki-data.git ~/anki-data
python3 ~/ankisync-check.pyz ~/anki-data --copy-to ~/anki-dev/data
```

工具会先校验备份，再把数据库和媒体复制到 `~/anki-dev/data/`。插件可以通过 Anki 的 Python API 打开 `~/anki-dev/data/collection.anki2`。请让测试环境与正式 AnkiWeb 账户保持隔离。开发时直接操作副本，保留干净的 Git 工作区。

需要更新时，先拉取最新快照，选择一个新的开发目录。已有副本不会被覆盖。

```sh
git -C ~/anki-data pull --ff-only
python3 ~/ankisync-check.pyz ~/anki-data --copy-to ~/anki-dev/data-next
```

省略 `--copy-to` 时只校验和输出统计。**导出所选版本** 生成的目录同样适用。若 GitHub 不可用，也可以通过 SSH 传输整个导出目录。

## 构建与测试

在项目根目录使用 Python 3.9+ 和 Git 运行，无需安装第三方依赖。构建产物会写入 `dist/`。

```sh
python3 -m unittest discover -s tests -v
python3 build.py
```

构建脚本只打包白名单文件。单元测试使用临时 SQLite 数据库和本地 Git 仓库。安装包已在独立的 Anki 25.02.7 测试账户中完成安装、创建快照、向本地模拟远端推送、下载、导出历史版本以及重新打开开发副本的验证。未对真实 GitHub 私有仓库、Linux 主机或 Windows 客户端进行端到端测试。
