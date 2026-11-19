# DNS 值班解析系统（serve-stale 演练）

平台值班场景：内部服务的权威 DNS 失联时，解析器继续为已确认的地址提供解析，
但记录被删除（NXDOMAIN）后绝不把旧地址交给调用方。

## 组成

| 服务 | 模块 | 端口 | 说明 |
|---|---|---|---|
| `auth` | `app.auth_server` | UDP 5354 | 本地权威端，行为可由网页实时切换 |
| `resolver` | `app.resolver` | UDP 5353 | 缓存/serve-stale UDP 解析器 |
| `web` | `app.web` | HTTP 8000 | FastAPI 操作网页 |

三者通过共享卷上的 SQLite（WAL 模式）协作：`control` 表存权威端行为，
`cache` 表存解析器缓存（**绝对时间戳**），`query_log`/`auth_log` 表供网页展示。

启动时三进程各自先完成 SQLite 初始化再开始服务：初始化用共享卷上的锁文件
串行化、失败自动重试，并校验四张表与默认配置齐全——空数据卷上并发启动不会再
因 `database is locked` 退出；初始化被中断后，用同一个卷重启会自动补齐缺失的
表和默认配置。初始化不触碰已有数据：沿用已有卷时设置、日志、缓存全部保留，
缓存到期时间照旧（绝对 epoch，重启不重新计时）。

## 运行

```bash
docker compose up --build
# 网页:  http://localhost:8000
# 查询:  dig @127.0.0.1 -p 5353 service.example A
```

三个服务无启动依赖，可独立拉起：权威端停着时 `docker compose up resolver`
也能单独启动解析器，照常按缓存期限应答；解析器不可用时网页照常打开，
查询区提示「解析器未就绪」，恢复后同一页即可发起真实 UDP 查询。

无 Docker 的本地运行（等价三进程）：

```bash
pip install -r requirements.txt
DB_PATH=/tmp/dns/app.db AUTH_PORT=15354 python -m app.auth_server &
DB_PATH=/tmp/dns/app.db RESOLVER_PORT=15353 AUTH_PORT=15354 python -m app.resolver &
DB_PATH=/tmp/dns/app.db RESOLVER_PORT=15353 WEB_PORT=8000 python -m app.web &
```

自测（自动拉起三进程，跑全部关键交错，约 2 分钟）：

```bash
python tests/selftest.py
```

## 语义（默认值，可用环境变量调整）

- 成功答复 TTL = **5 秒**（`FRESH_TTL`），缓存命中时 TTL 倒数。
- 过期后重新回源；上游超时（`UPSTREAM_TIMEOUT`=2s）时旧 A 最多沿用 **20 秒**
  （`STALE_WINDOW`），应答 TTL 为剩余可用时长；超过即 **SERVFAIL**。
- **NXDOMAIN 只作 5 秒新鲜缓存，绝不作过期备用**：过期+上游超时 → SERVFAIL。
- 解析器确认 NXDOMAIN 时**立即持久清除旧 A**：此后任何答复都不再含旧 A。
- 每次回源用**独立 socket + 随机事务 ID + 问题匹配**，超时后迟到的旧答复
  无人接收、也不会被错配给后续查询，因此无法复活旧记录。
- 缓存期限以绝对 epoch 存于 SQLite，**重启不延长旧 A 的有效期**
  （窗口继续倒数，不会重新计时）。

网页可切换权威端行为：`a`（可改 IP）/ `nxdomain` / `delay`（延迟应答，默认 3s，
大于上游超时，用于演练迟到应答）/ `timeout`（不应答，模拟权威端失联）。
网页"发起查询"经解析器发真实 DNS 查询，展示实际答复（rcode、应答、TTL，
**包括 SERVFAIL**）与来源（`upstream` / `cache-fresh` / `cache-stale` / `none`，
由解析器在 additional 段 TXT `_src.<域名>` 中带回），并展示双方日志。

解析器另响应就绪探针 `_ready.<域名>`：立即应答、**不读缓存、不写查询日志**。
网页据此实时显示解析器是否就绪；点击「查询 A 记录」时若解析器还不能接收
UDP 请求，页面直接提示未就绪，不会空等超时。

固定域名默认 `service.example`（`FIXED_DOMAIN` 可改）。解析器只服务该域名，
其余名称 REFUSED，非 A 查询返回 NODATA。

## 文件

```
app/common.py       配置 + SQLite 状态面
app/auth_server.py  可控权威端（dnslib 编解码，线程并发）
app/resolver.py     缓存/serve-stale 解析器
app/web.py          FastAPI 操作网页
tests/selftest.py   端到端自测（A–J 十组场景）
Dockerfile / docker-compose.yml / requirements.txt
```
