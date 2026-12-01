# 用 GitHub 当云服务器 · 通用提示词

> 用途：需要「定时 / 常驻自动跑」但不想买服务器时，直接把下面这段丢给 AI，
> 它会按这套已经踩过坑的架构帮你搭起来。本项目就是按它跑的（`vote-auto` 仓库）。

---

## 复制下面整段

```text
帮我用 GitHub Actions 当云服务器，把一个本地自动化脚本改成 7×24 云端运行，
带一个能在手机浏览器上看状态的网页面板。要求你一次性把下面这些坑都处理掉，
不要等我踩了再改。

【目标】
1. 脚本本体（Python）放仓库主分支，云端用 Actions 定时跑。
2. 运行结果（累计次数、明细、最近日志、错误）回写到独立的 data 分支。
3. 一个纯静态 HTML 面板放 docs/，用 GitHub Pages 托管，手机可直接看。
4. 敏感配置（网址、密钥、口令）一律走 Repository Secrets，绝不写进代码。

【架构约定，按这个来】
- 主分支（main）：代码 + config.json + docs/index.html + .github/workflows/xxx.yml
- data 分支：只放 state.json（结构化结果）和 log.txt（最近日志），由 workflow 每轮强制推送覆盖
- 面板读取方式：fetch raw.githubusercontent.com/<owner>/<repo>/data/state.json?t=<时间戳>
  必须带时间戳参数绕过 CDN 缓存，且每次刷新要重新请求，不能缓存住
- 面板每 8~10 秒自动轮询一次，同时在页面上显示“最后更新时间”
- 配置集中在 config.json（目标值、每批跑几轮、间隔秒数），改完提交即生效，不用改代码

【必须处理的坑】
1. 免费额度：私有仓库 Actions 只有 2000 分钟/月，且免费账户不能给私有仓库开 Pages。
   所以要么仓库公开（Actions 无限 + Pages 可用），要么降频。方案里要明确写清楚取舍。
   公开仓库时，敏感值必须放 Secrets，代码里用环境变量读取（如 VOTE_URL: ${{ secrets.VOTE_URL }}）。
2. 定时精度：cron 最小粒度 5 分钟，GitHub 会延迟甚至跳过，不要假设准点。
   加 concurrency 组防止上一批没跑完又起一批（cancel-in-progress: false）。
3. 无状态：每次都是全新虚拟机，profile/缓存/临时文件全部不复存在。
   需要跨轮累计的数据只能靠 data 分支或 artifact，不能指望本地文件。
4. 海外 runner 访问国内站点会时快时慢（实测同一份代码有时 4 秒进页面，有时 45 秒还没渲染）。
   所有网络等待都要“短超时 + 重试 + 诊断快照”，失败时打印 URL、readyState、已渲染区域、
   页面可见文字前 140 字，这样一眼能分清是网络没通、被地理围栏拦、还是选择器变了。
5. 子进程清理：Linux 下 `pkill -9 -f <profile路径>` 会连自己一起杀掉，
   因为脚本自身的命令行里也带这个路径（--profile-dir 参数）。
   必须用更精确的模式，比如 `pkill -9 -f "--user-data-dir=<路径>"`，只匹配浏览器进程。
6. 单轮超时要给足：启动 + 页面加载重试 + 实际工作 + 收尾，预留 3~4 分钟；
   workflow 的 timeout-minutes 和内部的运行预算（RUN_BUDGET_SEC）要同步放大，
   否则预算保护会提前掐断。
7. 判定成败以“真实产出”为准，不要只看进程退出码：
   收尾阶段清理进程可能让退出码非 0，但事情其实已经做成了。
8. 达到目标值要能自停：脚本读到目标就退出，workflow 再用 GitHub API 把定时任务
   置为 disabled（PUT /repos/{owner}/{repo}/actions/workflows/xxx.yml/disable），
   避免空转烧额度。

【交付物】
1. 可以直接推送的仓库结构（含 .gitignore，排除日志、状态、临时文件、本地调试产物）
2. 完整可用的 workflow YAML，带中文注释说明每个坑对应哪一行
3. 静态面板 index.html：单文件、无外部依赖、深色主题、大字号、
   四个指标卡（累计次数 / 本次结果 / 进度 / 最近更新）+ 明细条 + 日志区，
   带错误横幅（读不到数据、数据超 30 分钟未更新都要提示）
4. 一份部署文档：建仓库 → 配 Secrets → 手动跑一次验证 → 开 Pages → 拿地址，
   每步写清楚在哪个页面点什么

【验收标准】
- 手动触发一次，日志里能看到成功记录，data 分支出现 state.json
- 打开 Pages 地址，面板显示真实数据，8 秒后自动更新
- 关掉本地电脑，定时任务仍按时跑，面板数据继续更新
- 达到目标值后，Actions 页显示该 workflow 已停用
```

---

## 本项目实际落地的参数（可对照参考）

| 项 | 值 | 说明 |
|---|---|---|
| 仓库 | `ryb114514-sketch/vote-auto` | 公开（Pages 需要） |
| 面板地址 | https://ryb114514-sketch.github.io/vote-auto/ | Pages，源 = `main` 分支 `/docs` |
| 数据分支 | `data` | `state.json` + `log.txt` |
| 定时 | `*/5 * * * *` | 每 5 分钟一批，每批 4 轮 |
| Secrets | `VOTE_URL` / `VOTE_URL_TMPL` | 投票页地址，代码里不出现分享码 |
| 配置 | `config.json` | `target_votes` / `rounds` / `wait_min` / `wait_max` |
| 自停 | 达标后调用 Actions API disable | 不空转 |

## 一次运行的耗时构成（实测）

```
装 Chromium + 环境检查   约 45 秒
每轮：启动 Chrome        3~5 秒
      页面加载           4 秒（顺利时）／最长 90 秒（重试后）
      3 票投票           4~8 秒
      等待间隔           15~45 秒
      收尾清理           2 秒
合计（4 轮）             约 4~6 分钟
```

## 什么情况不适合用 GitHub 当云服务器

- 需要**秒级**定时（最小 5 分钟，还会延迟）
- 需要**长期驻留内存**（无法保持进程、无法持有长连接）
- 目标站点**限制海外 IP**（runner 全在海外，会直接被拦，无法绕过）
- 需要**大存储**（仓库 1GB 软限制，单文件 100MB）
