# urnet — URnetwork 美国家宽自动抽奖机（gate 同款骨架）

和 gate 仓一个形制：GitHub Actions 定时跑 → 脚本抽/测/筛 → 结果提交回仓库 → Pages 发布。
区别只有一个：gate 的节点清单可以公开，**URnetwork 的代理地址是凭证**（谁拿到谁就能
烧这个账号每天 30 GiB），所以公开文件里只有出口信息和战绩，完整代理地址只进
Actions 的 artifact（要登录 GitHub 才能下载）。

## 机器怎么跑

每 6 小时一轮（也可以在 Actions 页手动 Run workflow）：

1. 先复测上轮留下的合格节点：活着且干净 → 沿用，刷新战绩；
2. 不合格 → 释放它（免费层同时只能有 1 个活跃代理，槽位必须腾出来）；
3. 抽新节点（钉美国、unique-exit），**抽到立刻测**：出口 IP、国家、ISP/ASN、
   ip-api 的 proxy/hosting 标注、1 MB 测速；
4. 过尺的留下（每轮最多抽 3 次），不过的当场释放；
5. data.json / urnet.txt / state.json 提交回仓库。

尺子 v1（硬踢）：出口不是美国；proxy 和 hosting 双标（11 月那只假家宽就是双标）；
测速 < 1 Mbps；代理连不通。单标的留用但在 data.json 里记 soft_flags，
攒几轮真实数据后再收紧——和 gate v1 一样的养法。

红线：脚本永远不会付费。遇到 `upgrade_required`（要 Pro 才能继续）直接停机报告，
x402 付款头永远不发。

## 部署（一次性，三步在你手里）

1. **建仓 + 放脚本**：Muse 建 `xxttao310/urnet` 并推入 `urnet_draw.py`
   （若 Muse 的 GitHub App 建仓被拒，手动建一个空的公开仓即可，其余不变）。
2. **加 Secret**：仓库 Settings → Secrets and variables → Actions → New repository
   secret，名字 `URN_JWT`，值 = `urnetwork-gmail.env` 里那串 JWT（你自己粘贴，
   不经过聊天）。注意：这串 JWT 是 11 月的，若已失效，第一轮会报 401——
   到时重新走一次验证码登录换新 JWT 再更新 Secret。
3. **贴 workflow**：`.github/workflows/urnet.yml`（内容在 goal 文件夹的 urnet.yml）
   ——GitHub App 推不了 workflow 文件，和 gate 那次一样，网页编辑器粘贴提交。
   然后 Settings → Pages → Source 选 main 分支根目录。

## 怎么用抽到的节点

- 看战绩/出口信息：https://xxttao310.github.io/urnet/data.json
- 拿代理地址：仓库 Actions 页 → 最近一轮 urnet-draw → Artifacts 里的
  `urnet-keep`（urnet-full.txt，登录后下载）。免费层给的是 HTTPS 代理地址；
  若账号的 pro_features_enforced 还是 false（11 月测过是 false），SOCKS 地址
  也会一并出现在文件里。
