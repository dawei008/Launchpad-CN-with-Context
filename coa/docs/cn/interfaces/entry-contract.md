# 接口：统一入口的地址约定

身份源和入口服务共同遵守的地址约定。

## 地址

| 项 | 值 | 说明 |
|---|---|---|
| 入口主机 | 一个弹性 IP（`<ENTRY_IP>`） | 没有域名。弹性 IP 在负载均衡重建后不变，issuer 因此稳定。由地址栈（`platform/addresses`）分配，交给第一阶段部署 |
| 端口 | `8443` | 唯一对公网开放的自建端口；可由配置改，默认 8443 |
| 协议 | HTTPS，自签证书 | 证书的 SAN 必须包含该弹性 IP |
| 来源（origin） | `https://<ENTRY_IP>:8443` | 浏览器看到的唯一自建来源 |

负载均衡为单可用区的网络型负载均衡，绑定这一个弹性 IP。这是验证环境的取舍：入口是单点。

## 路径分发

| 路径前缀 | 去向 |
|---|---|
| `/` | 静态 SPA |
| `/api/` | 私有 API Gateway（经 VPC 端点） |
| `/idp/realms/platform/`、`/idp/resources/` | 自建身份源（Keycloak）。**只转发这两个前缀**；`/idp/` 下的其他路径（含管理控制台 `/idp/admin/`）一律返回 404，不得到达身份源 |
| `/agentcore/serve/`、`/agentcore/mcp/` | 以 SigV4 调用对应 runtime |

## 身份源

- issuer：`https://<ENTRY_IP>:8443/idp`（无尾斜杠；身份源自身若需要子路径，如 realm，完整 issuer 见 `interfaces/idp.md`，但必须以该前缀开头）。
- 发现文档：`{issuer}/.well-known/openid-configuration`。
- 回调地址：`https://<ENTRY_IP>:8443/authenticate/`；登出后返回 `https://<ENTRY_IP>:8443/`；本地 MCP 客户端回调 `http://localhost:9876/oauth/callback`。

## 自签证书与 CA

- 第一阶段部署生成一个自签 CA 和入口证书，CA 证书（公开部分）放入 SSM 参数 `/{prefix}/{env}/entry/ca-certificate`，私钥放入 Secrets Manager。
- 服务端校验方用同一种方式读取并信任该 CA（实现位于 `libs/common/src/coa_common/auth/`）。
- 使用者侧：浏览器首次访问接受告警；外部 MCP 客户端导入 CA 证书。

## 浏览器仍会跨域访问的端点

- S3 预签名地址（AWS 自有的 443 端点，上传与下载）。相关桶的 CORS 必须允许上面的来源（带端口）。
- 中国区下浏览器不直连 AgentCore。

## 入口与后端的部署先后

入口在第一阶段部署，而它要转发到的 API Gateway 与两个 runtime 在第二阶段才存在。约定：

- 入口服务**不**在部署时绑定后端地址，而是在运行时从 SSM 参数读取（定期刷新）：
  - `/{prefix}/{env}/entry/api-invoke-url`：私有 API Gateway 的调用地址（经 `execute-api` 的 VPC 接口端点）。
  - `/{prefix}/{env}/entry/serve-runtime-arn`、`/{prefix}/{env}/entry/mcp-runtime-arn`：两个 runtime 的 ARN。
- 参数不存在时，对应路径前缀返回 503 和一句明确的说明；`/` 与 `/idp/` 不受影响，因此第一阶段结束即可完成身份源初始化。
- 第二阶段的栈负责写入上述参数。入口服务的任务角色只需读取这三个参数、调用这两个 runtime、访问该 VPC 端点。
- API Gateway 在中国区为私有类型；`execute-api` 的 VPC 接口端点由网络栈创建。

## 身份源的两个地址

- **对外**（浏览器、外部 MCP 客户端）：issuer `https://<ENTRY_IP>:8443/idp/realms/platform`，经入口转发。令牌里的 `iss` 等于该值。
- **VPC 内的服务端校验方**（API 授权器、MCP 服务器、serve runtime、入口服务）：通过 `oidcSettings.jwksUri` 指向身份源在 VPC 内的地址取 JWKS（服务发现名加内部端口，具体值见 `interfaces/idp.md`），不绕行公网入口。`iss` 仍按上面的对外 issuer 做字符串比对。这样校验方不依赖入口可用，也不需要信任自签 CA；CA 信任的实现保留，作为需要走对外地址时的备选。
- 入口到身份源之间为 VPC 内明文 HTTP，安全组只放行入口服务与初始化函数。这是验证环境的取舍。
