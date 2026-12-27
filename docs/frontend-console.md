# Agent Console 前端工作台

项目提供一个独立的轻量前端工作台，用于私有部署演示和真实 API 联调。它不改变 Agent 后端的鉴权、执行和评测边界。

## 能力

- 使用服务令牌登录，令牌只保存在当前浏览器的 `sessionStorage`
- 多轮调用 `/api/v1/plans`，自动携带 `run_id`、`expected_version` 和新的 `Idempotency-Key`
- 展示 `WAITING_INPUT`、`PARTIAL`、`SUCCEEDED` 和 `FAILED` 状态
- 展示任务节点、调用次数、重试、复用、耗时和错误
- 展示政策引用原文
- durable active 模式下展示 durable run 状态和事件
- 保留 Swagger 入口，方便底层接口排障

当前版本使用服务令牌作为私有试点凭据。生产环境接入企业账号时，建议在 API 前增加 OIDC 或企业 SSO，并将短期会话令牌交给前端。前端不保存长期密码，也不实现预订或支付等外部承诺。

## 部署

Compose 会启动 `web` 服务并通过 Nginx 反向代理访问 `api`。前端监听宿主机 `127.0.0.1:8080`，API 仍监听 `127.0.0.1:8000`。

```bash
sudo bash scripts/deploy.sh up
```

服务器上访问：

```text
http://127.0.0.1:8080
```

远程电脑可以使用 SSH 隧道：

```bash
ssh -N -L 8080:127.0.0.1:8080 admin@your-server
```

然后在本地浏览器打开 `http://127.0.0.1:8080`。令牌可以从部署容器环境读取：

```bash
sudo docker inspect travel-agent-api-1 \
  --format '{{range .Config.Env}}{{println .}}{{end}}' \
  | sed -n 's/^TRAVEL_TOKEN=//p'
```

## 设计边界

前端是 API-first 后端的交互层。任务事实、版本、证据、权限和 durable 状态都以服务端记录为准。页面不会把模型输出直接写入记忆，也不会在没有确认的情况下执行预订、支付或取消。
