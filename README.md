# 番茄小说个人阅读站

[English](README_EN.md)

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.8%2B-blue?logo=python" alt="Python Version" />
  <img src="https://img.shields.io/badge/Stdlib-Only-green" alt="No third-party dependencies" />
  <img src="https://img.shields.io/badge/License-MIT-orange" alt="License" />
</p>

一个自托管的番茄小说网页阅读器：用自己的番茄账号扫码登录，在浏览器里读小说、看段评、同步阅读进度。界面仿起点中文网（Qidian）风格。

> **在线试用**：[https://read.aurorlab.com/](https://read.aurorlab.com/) — 打开就能用，不用部署、不用注册。点右上角“登录”扫自己的番茄号，即可同步自己的书架与阅读进度、发段评；不登录也能搜书、看书详情、读章节、看评论。

---

## 功能

- **搜索 / 书详情 / 目录 / 章节正文**：走番茄官方 App 内容接口（AES 解密），正文完整。
- **段评（本章说）**：按段落查看评论，支持发段评、发回复、点赞。
- **书评 / 评分**：书详情页展示书评与评分。
- **书架**：本地书架 + 账号书架（扫码登录后同步官方书架）。
- **双向进度同步**：网页和手机 App 之间同步阅读进度（精确到段落）。
- **阅读器**：起点风格界面，支持换主题 / 字体 / 字号 / 栏宽 / 行距，章节翻页与滚动翻页，键盘翻章，段评气泡。
- **登录**：未登录也能逛站（搜索、看书详情、读章节、看评论都行）；点右上角“登录”扫码后，可同步自己的账号书架与阅读进度、发段评。

## 快速开始

```bash
# 需要 Python 3.8+，无第三方依赖（只用标准库）
python3 app.py
# 默认监听 127.0.0.1:8091，用浏览器打开 http://127.0.0.1:8091/
```

首次运行会自动注册设备身份（保存到 `device.json`），然后在页面上扫码登录。登录态保存在 `session.json`（仅本机，600 权限），请勿分享。

生产部署建议放在反向代理（Caddy / Nginx）后面，并加一层认证（如 Authelia），不要直接暴露到公网。

环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `FQ_PORT` | `8091` | 监听端口 |
| `FQ_HOST` | `127.0.0.1` | 监听地址 |
| `FQ_BASE_DIR` | 代码所在目录 | 数据目录（登录态、书架等 JSON 文件的存放位置） |
| `FQ_MULTI_USER` | （空，即单用户） | 设为 `1` 开启多用户公开托管：每位访客按浏览器 cookie 区分，各自扫码登自己的番茄号，书架与进度存在 `users/<uid>/` 下互不干扰；不开启时就是单用户个人站 |

## 公开托管（多用户）

想让别人打开你的网址就能用、不用自己部署：设 `FQ_MULTI_USER=1` 再启动（建议同时设 `FQ_BASE_DIR` 把数据放到单独目录，并用另一个端口，如 `FQ_PORT=8092`），反向代理后不要再套单用户认证——每位访客第一次打开会拿到一个浏览器 cookie，点右上角“登录”扫自己的番茄号即可。各用户的数据互相隔离，退出只清自己的登录态。

## 文件说明

| 文件 | 说明 |
| --- | --- |
| `app.py` | Web 服务（标准库 `http.server`，多线程），提供页面与 `/api/*` 接口 |
| `fanqie.py` | 后端接口层：搜索、书详情、目录、章节、段评、书架、进度同步 |
| `fq_sign_reference.py` | 签名与设备注册（移植自公开项目 fanqie.koplugin） |
| `fq_content_reference.py` | App 正文接口（按公开项目 hesan1232/fanqie.koplugin 的协议实现） |
| `font_decrypt_reference.py` | SSR 页正文字体解密（参考 fanqie-novel-vscode 的 font.ts） |
| `static/` | 前端页面与样式（`index.html` 书架、`book.html` 书详情、`read.html` 阅读器） |

运行时生成的文件（已加入 `.gitignore`，不要提交）：`device.json`、`fq_device.json`、`session.json`、`shelf.json`、`opened.json`、`v1key.json`、`diag.log`、`avatar-cache/`、`cover-cache/`。

## 免责声明

- 本项目仅供个人学习与自用，请勿批量抓取，不要把 `session.json`、`device.json` 等登录态与设备身份分享给他人或提交到仓库。
- 内容来自番茄小说官方接口，需使用你自己的番茄账号登录后阅读；请遵守番茄小说的用户协议与版权规定。
- 接口为逆向实现，番茄随时可能调整，届时需要同步更新。

## License

MIT
