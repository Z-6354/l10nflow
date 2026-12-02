# 单节点部署（nginx + systemd）

目标拓扑：本机 nginx 终止 TLS，反代到 `127.0.0.1:8000`；API、runner、controller、scheduler 由 systemd 托管；状态、制品和工作区放在 `/var/lib/l10nflow`。域名 `l10nflow.example.com` 当前与 `t3.example.com` 指向同一公网地址 `203.0.113.10`。

> 本文件是可执行步骤，不代表已经部署或验收。执行前确认 DNS 已生效、端口 80/443 未被其他站点占用。

## 1. DNS 与证书

```bash
# 期望解析到 203.0.113.10
dig +short l10nflow.example.com

sudo mkdir -p /var/www/letsencrypt
sudo certbot certonly --webroot -w /var/www/letsencrypt -d l10nflow.example.com
```

如果 80 端口尚未有 `/.well-known/acme-challenge/` 的站点配置，先临时启用 `deploy/nginx/l10nflow.example.com.conf` 的 HTTP server 段再签发。

## 2. 安装目录与账号

本机以 `ubuntu` 服务账号运行；若改用专用账号，需要保证它能访问 uv、Python 与 Node 工具链。

```bash
sudo install -d -o ubuntu -g ubuntu -m 0750 /srv/l10nflow
sudo install -d -o ubuntu -g ubuntu -m 0700 /var/lib/l10nflow /var/lib/l10nflow/state /var/lib/l10nflow/projects /var/lib/l10nflow/artifacts /var/lib/l10nflow/deploy
sudo install -d -o ubuntu -g ubuntu -m 0700 /etc/l10nflow /etc/l10nflow/secrets

# 先在源工作树安装前端依赖并构建；下面的 rsync 会带上 web/dist。
corepack pnpm --dir web install --frozen-lockfile
corepack pnpm --dir web build

# 再同步代码（排除本地状态和依赖目录）。
# --chown 让目标文件属于服务账号，避免源目录的 ubuntu:ubuntu 权限被保留。
sudo rsync -a --delete --chown=ubuntu:ubuntu \
  --exclude .git --exclude state --exclude .venv --exclude web/node_modules \
  /home/ubuntu/.t3/projects/l10nflow/ /srv/l10nflow/
sudo chown -R ubuntu:ubuntu /srv/l10nflow
```

Python 依赖在部署目录安装（服务账号无需 pnpm store）：

```bash
sudo -u ubuntu bash -lc 'cd /srv/l10nflow && /home/ubuntu/.local/bin/uv sync --frozen'
```

## 3. 环境文件与密钥

```bash
sudo cp /srv/l10nflow/deploy/l10nflow.env.example /etc/l10nflow/l10nflow.env
sudo chown root:ubuntu /etc/l10nflow/l10nflow.env
sudo chmod 0640 /etc/l10nflow/l10nflow.env
# 按需填写 GitHub App、metrics token 等；不要提交真实值。
```

生成主密钥与发行签名密钥（必须使用同一份环境文件，路径才会落在 `/etc/l10nflow/secrets`）：

```bash
sudo -u ubuntu bash -lc 'set -a; . /etc/l10nflow/l10nflow.env; set +a; /srv/l10nflow/.venv/bin/l10nflow init-secrets'
sudo -u ubuntu bash -lc 'set -a; . /etc/l10nflow/l10nflow.env; set +a; /srv/l10nflow/.venv/bin/l10nflow init-signing-key'
sudo -u ubuntu bash -lc 'set -a; . /etc/l10nflow/l10nflow.env; set +a; /srv/l10nflow/.venv/bin/l10nflow init-db'
```

`init-secrets` 和 `init-signing-key` 都会拒绝覆盖已有文件。主密钥与状态库必须分开备份。

## 4. nginx

```bash
sudo cp /srv/l10nflow/deploy/nginx/l10nflow.example.com.conf /etc/nginx/sites-available/l10nflow.example.com
sudo ln -sf /etc/nginx/sites-available/l10nflow.example.com /etc/nginx/sites-enabled/l10nflow.example.com
sudo nginx -t && sudo systemctl reload nginx
```

配置要点：

- `http2 on` 需要 nginx ≥ 1.25.1（本机为 1.28.3）。若目标机是 1.24，把 `listen 443 ssl;` + `http2 on;` 改为 `listen 443 ssl http2;`。
- `X-Forwarded-For` 由 nginx 覆盖为 `$remote_addr`，不追加客户端自带值；应用只信任 `127.0.0.1/::1`，并校验整条链。
- `proxy_buffering off` 让大文件下载流式通过。
- `client_max_body_size 2g` 与制品单件上限一致。

## 5. systemd

```bash
sudo cp /srv/l10nflow/deploy/systemd/l10nflow-*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now l10nflow-api l10nflow-runner l10nflow-controller l10nflow-scheduler
sudo systemctl status l10nflow-api --no-pager
```

首次初始化管理员：

```bash
sudo systemctl stop l10nflow-api
sudo -u ubuntu bash -lc 'set -a; . /etc/l10nflow/l10nflow.env; set +a; /srv/l10nflow/.venv/bin/l10nflow serve --bootstrap'
# 从本终端读取一次性初始化证明，打开 https://l10nflow.example.com/admin 完成初始化
# 初始化成功后 Ctrl-C，再 sudo systemctl start l10nflow-api
```

## 6. GitHub 出口：us1

本机经 Tailscale 可达 `us1`（`198.51.100.10`），其上 `sing-box` 的 SOCKS5 入口为 `198.51.100.10:18080`，远端 DNS，出站地址为 `203.0.113.20`。已实测：

```bash
curl -sS --proxy socks5h://198.51.100.10:18080 https://api.ipify.org
# 203.0.113.20
```

在管理端“网络出口”创建 profile：

- 协议：`socks5h`
- 主机：`198.51.100.10`
- 端口：`18080`
- 用途：GitHub（模型调用可按同一出口另建 profile）
- 认证：当前入口无认证；如以后加认证，凭据在界面独立录入并加密

然后在“配置 → 网络”把 `github` 路由设为 `proxy_required` 并选中该 profile，再执行一次探测。应用不会读取 `HTTP_PROXY`，也不会在代理失败后静默直连。

## 7. 提取桥接

仓库内置 T3 Code 提取器：

```text
/srv/l10nflow/adapters/extractor/extractor.v1.mjs
```

它读取 `apps/web`、`apps/desktop`、`apps/mobile` 下 `src/i18n/translations/en.json` 的哈希键目录，输出 `extractor.v1` 单元；不读取中文补丁仓库反推英文。`L10NFLOW_EXTRACTOR_BRIDGE` 已在环境示例中指向该文件。

运行“提取 → 翻译 → 写回”还需要：

1. 一个已绑定并完成历史导入的源码仓库；
2. 已启用的翻译资源池（真实供应商 endpoint 与 Key）；
3. `l10nflow runner` 进程（systemd 已托管）。

## 8. 发行保留

`L10NFLOW_RELEASE_RETENTION_COUNT` 默认是 `3`，对每个项目的每个平台分别生效。也可在全局或项目 `schedule` 配置修订中设置 `release_retention_count`。项目配置优先，其次是全局 `schedule`，然后是环境变量。`0` 表示不限保留数。Web 健康检查通过后会按相同上限清理解压目录。

超限且不受保护的发行会转为 `ARCHIVED`，相应制品及历史渠道清单随之回收。客户端可以在签名清单到期前继续下载清单引用的制品。当前渠道、未过期的历史签名清单及其引用的制品、当前或进行中的部署、在途构建和有效下载租约均受保护。Runner 定期执行归档和本地 Blob 清理，也可以运行 `l10nflow artifacts --prune --apply`。R2 对象保留由对象存储策略管理。

配置并验证共享公开构建仓后，Runner 会等待同一次共享本地化运行中项目所选平台的制品全部正式发布，再创建 GitHub Release。Release Tag 位于 `<slug>/v-l10nflow-…`，指向这些制品对应的孤儿快照提交。Runner 在公开前核验草稿的 Tag 和所有附件，并在公开后再次回读核验，随后删除同项目更早的托管 Release 和 Tag。

## 9. Windows 自动发行

公开项目的默认云端构建目标是站点级的单个公开 GitHub 仓库。设置 `L10NFLOW_SHARED_BUILD_REPOSITORY`、`L10NFLOW_SHARED_BUILD_REPOSITORY_ID` 和 `L10NFLOW_SHARED_BUILD_INSTALLATION_ID` 后，每个项目使用 `projects/<slug>` 分支存放无上游历史的构建快照。GitHub App 安装需要覆盖共享仓，并提供内容、工作流、Actions 和仓库管理权限。共享仓须支持 GitHub Rulesets，以锁定可执行的工作流引用。

已完成历史导入的旧公开项目可在管理台的项目详情选择 GitHub 连接，点击「绑定共享构建仓库」。绑定保留原源码仓库。未登记共享构建分支的既有项目沿用原构建仓及其可见性。

项目完成 GitHub 授权和建仓后，在「运行调度」启用自动发现并选择翻译资源池。Windows 项目会为新稳定发行锁定上游提交，增量翻译，再用 GitHub Actions 的 Windows runner 打包。共享仓中的构建快照及 Actions 记录可公开访问。

客户项目页需先由管理员启用。站内发布默认为自动，手动模式在管理员确认后开放客户页下载。公开构建仓中的 Actions 安装包制品在构建完成后即可由已登录 GitHub 的用户下载。客户页的未签名 Windows 安装包供手动安装。

当前稳定版缺少必要语言目录时，提取会阻断该发行。Windows runner 启动失败或超时后，平台会重新触发一次。对于 GitHub 是否接收请求无法确认的情况，平台会继续查询原请求对应的运行。遇到 `BUILD_INVALID` 时，先核对锁定的 GitHub Actions 运行及第一个失败步骤。若安装包在构建阶段失败，元数据检查和上传会被跳过。

Windows 构建检查点固定候选生成策略。策略修复会在新一轮本地化构建中生成新候选，重新运行旧 Actions 作业仍会使用旧候选。调度器按上游发行、提交和平台去重，已登记的失败发行不会自动重新排队。

### Web 与 Linux 自动发行

已登记共享构建分支的公开 Web 与 Linux 项目也使用同一公开仓及各自的 `projects/<slug>` 分支。新调度的云端运行会在 Git 写回后进入对应的 Actions 构建、回收和客户页发布。之前已结束的本地化运行保留原有步骤。Linux 使用 Ubuntu 24.04 的 `libsecret-1-dev`、`pkg-config` 和 ImageMagick，产出 x64 AppImage。

为经过审核的 Web 项目配置 `L10NFLOW_WEB_AUTODEPLOY_PROJECT_ID`，并预建 `$L10NFLOW_DEPLOY_ROOT/<项目 UUID>` 和其 `versions` 目录。runner 用户须能写入部署目录，nginx 用户须能遍历部署父目录并读取新版本文件。

API 与 runner 的 `ProtectSystem=strict` 均要求部署根目录同时位于各自 systemd 的 `ReadWritePaths` 中。随附的 unit 已覆盖默认根目录 `/var/lib/l10nflow/deploy` 和可选的 `/var/www/t3-l10nflow`。使用其他根目录时，先创建该目录，再通过 `sudo systemctl edit l10nflow-api` 与 `sudo systemctl edit l10nflow-runner` 添加 drop-in，将以下示例路径替换为环境文件中 `L10NFLOW_DEPLOY_ROOT` 的实际绝对路径。

```ini
[Service]
ReadWritePaths=/srv/www/l10nflow
```

更新 unit 或 drop-in 后，执行 `sudo systemctl daemon-reload` 和 `sudo systemctl restart l10nflow-api l10nflow-runner`。用 `systemctl show l10nflow-api l10nflow-runner -p ProtectSystem -p ReadWritePaths` 核对生效配置。若根目录只在文件系统权限层面可写，API（手动部署与启动恢复）或 runner（`WEB_DEPLOY`）仍可能因 systemd 将该路径挂载为只读而失败。

nginx 的 `/l10nflow-nightly/` 路由指向该项目的 `current/`，保留该入口下的 SPA 回退。管理端手动批准后，runner 会从 `WEB_DEPLOY` 继续。部署目标缺失时会保留检查点并显示配置阻断，配置后继续。Web 模板使用该固定路由前缀，适用于受支持的 T3 Code Web 源码树。

### 构建位置与 Android 预览

在项目「运行调度」中设置构建位置。默认云端，Windows 使用 GitHub Actions，Android 使用私有 Kaggle Notebook。每次运行在排队时固定构建位置。Android 预览从公开 T3 Code 的锁定提交构建，使用测试签名。预览包通过管理端运行详情下载。

在 runner 的环境文件或 `/etc/l10nflow/kaggle.env` 配置 `L10NFLOW_KAGGLE_OWNER`、`L10NFLOW_KAGGLE_EXECUTABLE` 和 `L10NFLOW_KAGGLE_TOKEN_FILE`。Token 文件权限设为 `0600`，由 runner 用户持有。APK 采用八路并行下载，每片 5 MiB，收集后校验完整文件 SHA-256。可在同一环境文件设置 `L10NFLOW_KAGGLE_DOWNLOAD_PROXY=socks5h://198.51.100.10:18080` 使用 us1 下载 APK；Token 仍仅用于直连 Kaggle API 和 CLI。

选择本地时，由部署方配置对应平台的可执行文件绝对路径。命令接收 `request.json` 路径和输出目录两个参数，输出 `app-release.apk` 或 `installer.exe` 及 `receipt.json`。回执包含 `run_id`、`source_sha`、`catalog_digest`、`size` 和 `sha256`，Windows 回执另包含安装包 `version`。

## 10. 验证

```bash
curl -fsS https://l10nflow.example.com/health/ready
curl -fsS -o /dev/null -w '%{http_code}\n' https://l10nflow.example.com/admin
sudo journalctl -u l10nflow-api -n 50 --no-pager
sudo systemctl status l10nflow-runner l10nflow-controller l10nflow-scheduler --no-pager
```

公开下载与更新 feed 的绝对 URL 由 `L10NFLOW_PUBLIC_BASE_URL` 生成；修改后需重新发布渠道清单。
