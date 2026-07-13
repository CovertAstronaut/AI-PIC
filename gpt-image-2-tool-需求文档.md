# gpt-image-2 API 中转工具 · 需求文档（v2）

---

## 定位

**30 秒完成一次生图**。单文件 HTML，双击即用，零安装。

---

## 核心逻辑

**单页面，无需切换模式。** 行为由是否上传参考图自动判定：

- 无参考图 → `/v1/images/generations`（文生图）
- 有参考图 → `/v1/images/edits`（图生图），Mask 上传区条件显示

---

## 7 个核心控件

| # | 控件 | 交互方式 | 说明 |
|---|---|---|---|
| 1 | **API 配置** | 齿轮图标，折叠面板 | API 地址 + Key，存 localStorage |
| 2 | **Model** | 可编辑下拉 | 预设常用模型，也可手输 |
| 3 | **Prompt** | 大文本框 | 32000 字符 + 计数 + 清空 + 粘贴按钮 |
| 4 | **参考图上传** | 拖拽区域 | 拖拽 / 点击 / URL，PNG JPG WEBP。有图时自动切图生图模式 |
| 5 | **Mask 上传** | 条件显示（仅有参考图时） | 手动上传含 alpha 通道的 mask |
| 6 | **Size** | Radio 按钮组 | Auto / 1:1(1024) / 横版 / 竖版 / 2K / 4K横版 / 4K竖版 |
| 7 | **Output Format** | Radio + 联动 | PNG / JPEG / WEBP；JPEG/WEBP 时显示 Compression 滑块 |

### 附加控件

| 控件 | 说明 |
|---|---|
| **n（数量）** | Stepper [-][+]，1-10 |
| **Quality** | Radio：Auto / High / Medium / Low |
| **Moderation** | 下拉：Auto / Low |

---

## 按钮

| 按钮 | 说明 |
|---|---|
| **Generate** | 主按钮，自动根据是否有参考图选择端点 |
| **重新生成** | 相同参数再来一次 |
| **下载** | 生成完成后出现 |

---

## 结果 & 反馈

- 图片网格展示，点击全屏预览
- 生成中显示进度动画 + 耗时

---

## API Request Preview

- 折叠面板，默认收起
- 展开显示当前完整 JSON body

---

## 历史存储

- File System Access API 选本地文件夹
- 图片和历史索引直接写入该目录
- 可随时换文件夹，资源管理器直接管理
- 不做搜索/分类/收藏

---

## 排除项

Prompt Library、收藏、项目管理、Queue、Cost、Seed、Style Library、多轮对话、API Preset、文生图/图生图 Tab 切换

---

## 技术

单文件 HTML · 纯前端 fetch · Chrome/Edge
