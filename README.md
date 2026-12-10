# Google Colab MCP 本地自动鉴权桥接 (`google-colab-mcp`)

将 Google 官方托管的 Colab 远程 MCP 端点（`https://colaboratory.googleapis.com/mcp`）通过本地 `stdio` 桥接给任意桌面 MCP 客户端（如 Antigravity、Claude Desktop、Cursor 等）使用，支持本地 OAuth2 自动刷新、GCP 配额项目头（`x-goog-user-project`）自动注入与可选本地 HTTP 代理转发。

## 1. 安装与首次登录（需 Python 3.12+）

```powershell
uv venv --python 3.12 .venv
uv pip install --python .venv/Scripts/python.exe -r requirements.txt
Copy-Item config.example.json config.json
```

如需通过本地代理访问 Google 服务，先在 `config.json` 中填写 `"proxy_url"`（如 `"http://127.0.0.1:7890"`，直连环境留空即可），然后运行一键浏览器授权：

```powershell
.venv\Scripts\python.exe local_login.py
```

- 授权成功后，OAuth2 刷新凭据会自动保存在本地 `credentials/token.json`（已被 `.gitignore` 忽略）。
- 若你的账号下有多个 GCP 项目，可通过以下命令指定已启用 `colaboratory.googleapis.com` 的配额项目：

```powershell
.venv\Scripts\python.exe auth_setup.py set-project <YOUR_GCP_PROJECT_ID>
```

## 2. 端到端连通性验证

```powershell
.venv\Scripts\python.exe auth_setup.py test
```

验证通过后会列出远程端点暴露的 10 个 Colab MCP 工具（`create_runtime`、`delete_runtime`、`get_runtime`、`list_runtimes`、`list_runtime_specs`、`create_session`、`delete_session`、`list_sessions`、`execute_code`、`get_subscription`）及当前账号的 Colab 订阅档位。

## 3. MCP 客户端配置示例

```json
{
  "mcpServers": {
    "google-colab-mcp": {
      "command": "/path/to/google-colab-mcp/.venv/Scripts/python.exe",
      "args": ["/path/to/google-colab-mcp/server.py"]
    }
  }
}
```

支持的环境变量覆盖（可选）：
- `COLAB_MCP_CONFIG`：自定义 `config.json` 路径
- `COLAB_MCP_TOKEN`：自定义 `token.json` 路径
- `COLAB_MCP_PROXY` / `HTTPS_PROXY`：覆盖代理地址
- `COLAB_QUOTA_PROJECT`：覆盖 GCP 配额项目 ID

## 4. 开源许可

MIT License
