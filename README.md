# Grok Scheduler

NewAPI 风格的号池调度面板：

1. 注册测活成功的号先导入本地库存  
2. 对接 grok2api 管理端自动补号  
3. 可设置号池低于阈值时自动推送  

## 本地运行

```bash
cd scheduler
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8088
```

首次访问会进入 **Setup 向导**（创建管理员 + 配置 grok2api），无需预置密码。

## Docker

```bash
docker compose up -d --build
```

访问 `http://IP:8088`

## 设置

在「系统设置」填写：

- grok2api Base URL，例如 `http://127.0.0.1:8000`
- 管理端用户名密码
- 补号目标：`build`（需 access/refresh token）或 `web`（SSO）
- 阈值、每次补号数、检查间隔

## 仓库

- 注册机：https://github.com/weige0831/grokreg
- 本调度前端：https://github.com/weige0831/grok-scheduler
