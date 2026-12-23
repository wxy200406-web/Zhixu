# 知序 · Zhixu

面向高中数学的本地学习助手。用自己的模型提问，把练习、批改、错题和学习计划留在自己的 Windows 电脑上。

[界面预览](#界面预览) · [系统架构](#系统架构) · [使用与备份](WINDOWS.md) · [版本记录](https://github.com/wxy200406-web/Zhixu/releases) · [反馈问题](https://github.com/wxy200406-web/Zhixu/issues)

> 源码已公开，Windows x64 便携版尚未发布。现在可以[从源码运行](#从源码运行)。以下安装步骤适用于取得便携包的测试用户。

## 界面预览

**数学答疑** · 为什么把 x 换成 x − 2，抛物线反而向右移动？拖动滑块，观察顶点的位置如何变化。

![知序的数学答疑界面，展示顶点从原点移到 (2, 0) 的讲解、抛物线对比图和滑块](docs/images/chat.png)

**我的练习** · 按知识点筛选题目，加入专项练习，再从清单中逐题作答。

![知序的练习清单，显示三道待作答的函数题、题库搜索和知识点筛选](docs/images/practice.png)

两张截图均来自 Windows 便携版的独立演示环境。答疑文字由本地模拟服务提供，练习使用内置示例题。

## 第一次使用

1. 将 ZIP 完整解压到自己可写的目录，双击 `Start.cmd`。保持控制台打开，浏览器会进入知序。
2. 在「模型设置」选择供应商，核对服务地址，填写模型名称和自己的 API Key，点击「连接并保存」。也可跳过连接，先试用本地题库。
3. 试着问「为什么根号在分母里时，被开方数必须大于零？」或在「我的练习」中作答。支持图片的模型还可以接收题目照片。
4. 退出时在「模型设置」点「关闭知序」。升级前先[备份学习数据](WINDOWS.md)，把新版本解压到新目录再启动。当前需手动升级。

## 能做什么

| 场景 | 使用方式 |
| --- | --- |
| 数学答疑 | 查看分步讲解和公式，支持流式回复、粘贴截图和单张图片 |
| 练习与复习 | 从本地题库做题、提交答案、查看批改和错题 |
| 学习计划 | 根据已有学习记录查看诊断、制定计划和安排任务 |
| 长期记忆与主动提醒 | 两项默认关闭，可在「模型设置 → 学习设置」分别开启 |

当前仅内置 **6 个知识点、18 道合成示例题**，覆盖范围有限。模型可能出错，请核对关键步骤。图片需要兼容 OpenAI Chat Completions 图片输入的模型，连接测试只检查文字回复。

## 系统架构

![知序 Windows 架构图，区分本机界面、后端、工具、后台任务、数据存储和模型服务](docs/images/architecture.svg)

Windows 便携版由 [desktop.py](desktop.py) 在同一进程启动 FastAPI 和 Worker。图中展示两条主要路径。

- **提问**经过 [Runtime](education/core/runtime.py) 路由。每轮只向模型提供相关工具的定义，后端检查权限和参数后执行。在线模型会收到问题、必要上下文和你提交的照片。
- **直接交卷**由[教育服务](education/business/services.py)处理。学习记录和后台任务保存在本地 SQLite，Worker 领取任务。启用长期记忆后，后台提取也可能调用所选模型。

## 数据与费用

- 知序无需注册。便携版监听本机回环地址，学习记录保存在 `%LOCALAPPDATA%\Zhixu`，数据库为明文。密钥采用当前 Windows 用户的 DPAPI 保护。请勿分享数据目录、启动地址或密钥。
- 在线模型会收到必要的对话、学习上下文和主动发送的图片，测试、答疑和后台记忆提取都可能收费。请核对接收方并遮挡照片中的个人信息。
- 反馈问题时请提供版本、复现步骤和脱敏后的报错。不要上传学生记录、完整日志或 .env 文件。

## 从源码运行

在 Windows x64 上使用 Python 3.13。仓库已包含构建好的前端。PowerShell 中执行以下命令。

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-test.lock
.venv\Scripts\python.exe -B -m pytest -q tests
.venv\Scripts\python.exe -B -X utf8 desktop.py
```

如需修改前端，在 frontend 目录用 Node.js 22.12+ 运行 `npm ci` 和 `npm run build`。回到根目录，使用独立、干净的 Python 环境构建 Windows 包。

```powershell
.venv\Scripts\python.exe scripts/build_windows.py releases/Zhixu-Windows-x64.zip
```

[API](education/api/) · [Agent 与工具](education/core/) · [教育业务](education/business/) · [记忆](education/memory/) · [题库与契约](education/resources/) · [前端](frontend/src/)

## 许可

知序项目代码采用 [Apache-2.0](LICENSE)。第三方组件沿用各自许可，详见 [NOTICE](NOTICE)。
